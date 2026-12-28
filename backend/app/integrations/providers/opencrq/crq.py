"""OpenCRQ cyber risk quantification (CRQ) tools.

* ``run_opencrq_crq_simulation``     - enqueue a Monte Carlo simulation.
* ``get_opencrq_crq_run``            - latest run or run detail with scores.
* ``list_opencrq_crq_run_history``   - past simulation runs of a scenario.
* ``get_opencrq_crq_run_changes``    - what moved a scenario's figures between two runs.
* ``get_opencrq_crq_what_if``        - control upgrade what-if results.
* ``get_opencrq_tef_input``          - threat event frequency input.
* ``update_opencrq_tef_input``       - set threat event frequency.
* ``list_opencrq_loss_drivers``      - loss driver taxonomy.
* ``get_opencrq_loss_driver``        - loss driver detail.
* ``update_opencrq_loss_estimates``  - upsert per-driver loss estimates.
* ``get_opencrq_crq_settings``       - CRQ engine settings.
* ``update_opencrq_crq_settings``    - tune CRQ engine settings.
* ``get_opencrq_financial_profile``  - a risk scope's financial questionnaire.
* ``update_opencrq_financial_profile`` - answer or clear questions of it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time
from typing import Any, NamedTuple

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import (
    NO_COVERED_TECHNIQUE_HINT,
    OFFSET_PROP,
    TENANT_PROP,
    _client,
    _fmt_amount,
    _fmt_rate,
    _fmt_run_time,
    _fmt_usd,
    _grc_link,
    _no_covered_technique,
    _one_line,
    _organization_scope,
    _page,
    _quarantined,
    _resolve_tenant,
    _trpc,
)

logger = logging.getLogger(__name__)

_SOURCE = "integration:opencrq"

#: OpenCRQ's bounds on the CRQ engine settings (``crqIndicatorSettings``).
_MAX_ITERATIONS = 2000
_DECLARED_CRITICALITIES = ("low", "medium", "high", "very_high")
_UNKNOWN_EXPOSURE_COUNTS_AS = ("internal", "internet_facing")
_TEF_MODES = ("manual", "auto")
#: Rows of a what-if page: the default and the most a call may ask for.
_WHAT_IF_PAGE = 25
_WHAT_IF_PAGE_MAX = 100
#: Runs of a run history page: the default and the most a call may ask for.
_RUN_HISTORY_PAGE = 20
_RUN_HISTORY_PAGE_MAX = 100

_ESTIMATE_ACTIONS = ["set", "clear", "revert"]

#: The run-to-run change explanation (aleChangeExplain): its categories and group kinds, as
#: OpenCRQ's module declares them (module/src/modules/ale-change-explain/types.ts).
_CHANGE_CATEGORIES = (
    "run-results",
    "technique-coverage",
    "model",
    "controls",
    "findings-critical",
    "findings-high",
    "findings-other",
    "assets-critical",
    "assets-high",
    "assets-other",
    "attack-frequency",
)
_CHANGE_GROUP_KINDS = (
    "appeared",
    "left",
    "no-longer-reported",
    "band-moved",
    "first-measured",
    "posture-moved",
)
#: Rows of a change group page: the default and the most getRunChangeGroup serves.
_CHANGE_GROUP_PAGE = 25
_CHANGE_GROUP_PAGE_MAX = 100
_CHANGE_DIRECTIONS = {"up": "raises loss", "down": "lowers loss", "none": "model only"}
#: The category of the figures the engine computed. Every other category is an input of the run,
#: a model setting included: OpenCRQ gives both a ``balance`` moment, so the moment does not tell.
_COMPUTED_CATEGORY = "run-results"
#: The sentence OpenCRQ sets on the ALE when the changes it lists do not explain its move.
_UNATTRIBUTED_SENTENCE = "unattributed-change"


def _parse_moment(value: str, *, end_of_day: bool = False) -> datetime | None:
    """An ISO 8601 date or date-time as an aware UTC moment; None when it does not parse.

    A bare date stands for the start of that day, or its last instant when *end_of_day*
    (so ``until=2026-12-01`` keeps the runs of that day). A time without an offset is UTC.
    """
    text = value.strip()
    try:
        if len(text) == 10:
            day = datetime.fromisoformat(text).date()
            return datetime.combine(day, time.max if end_of_day else time.min, tzinfo=UTC)
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _window_bound(value: str, name: str) -> tuple[datetime | None, str | None]:
    """``(moment, None)`` for a ``since`` / ``until`` argument, ``(None, None)`` when unset, or an error."""
    if not value or not value.strip():
        return None, None
    moment = _parse_moment(value, end_of_day=name == "until")
    if moment is None:
        return None, f"{name} must be an ISO 8601 date or date-time (2026-12-01 or 2026-12-01T06:10:00Z)."
    return moment, None


def _in_window(run: dict, start: datetime | None, end: datetime | None) -> bool:
    """Whether *run* was created inside ``[start, end]``; an undated run is outside any window."""
    created = run.get("createdAt")
    moment = _parse_moment(created) if isinstance(created, str) else None
    if moment is None:
        return False
    return (start is None or moment >= start) and (end is None or moment <= end)


class _ProfileQuestion(NamedTuple):
    section: str
    name: str
    key: str
    kind: str
    label: str
    #: OpenCRQ's band values when this tool was written, shown to the model as a hint
    #: only: OpenCRQ refuses a value it does not accept and names the ones it does.
    values: tuple[str, ...] = ()


#: The financial profile questionnaire (``financialProfileAnswersSchema`` in OpenCRQ's
#: ``module/src/modules/financial-profiles/validation.ts``), in its order.
_PROFILE_QUESTIONS: tuple[_ProfileQuestion, ...] = (
    _ProfileQuestion("Header", "loaded_daily_labour_cost", "loadedDailyLabourCost", "usd", "Loaded daily labour cost"),
    _ProfileQuestion("Revenue and margin", "annual_revenue", "annualRevenue", "usd", "Annual revenue"),
    _ProfileQuestion("Revenue and margin", "gross_margin_pct", "grossMarginPct", "pct", "Gross margin"),
    _ProfileQuestion(
        "Revenue and margin",
        "operating_days_band",
        "operatingDaysBand",
        "band",
        "Operating days per year",
        ("about_250", "about_300", "continuous_365"),
    ),
    _ProfileQuestion("Revenue and margin", "seasonal_peak_pct", "seasonalPeakPct", "pct", "Seasonal peak uplift"),
    _ProfileQuestion(
        "Digital dependency",
        "it_dependent_revenue_pct",
        "itDependentRevenuePct",
        "pct",
        "Revenue that stops while systems are down",
    ),
    _ProfileQuestion(
        "Digital dependency",
        "time_to_revenue_impact_band",
        "timeToRevenueImpactBand",
        "band",
        "Delay before an outage costs money",
        ("under_6h", "6_12h", "12_24h", "24_48h", "over_48h"),
    ),
    _ProfileQuestion(
        "Digital dependency",
        "full_restore_band",
        "fullRestoreBand",
        "band",
        "Time to full restore, backups intact",
        ("under_1d", "1_3d", "3_7d", "1_2w", "over_2w", "unknown"),
    ),
    _ProfileQuestion(
        "Digital dependency",
        "revenue_recapture_band",
        "revenueRecaptureBand",
        "band",
        "Revenue recaptured after an outage",
        ("mostly_lost", "partly_deferred", "mostly_deferred"),
    ),
    _ProfileQuestion(
        "Digital dependency",
        "restore_test_recency",
        "restoreTestRecency",
        "band",
        "Last restore test",
        ("within_12m", "over_12m", "never"),
    ),
    _ProfileQuestion(
        "Data held",
        "records_held_gate",
        "recordsHeldGate",
        "bool",
        "Holds personal data beyond its own employees",
    ),
    _ProfileQuestion(
        "Data held",
        "individuals_band",
        "individualsBand",
        "band",
        "Individuals whose personal data is held",
        ("under_100k", "100k_500k", "500k_1m", "1m_5m", "over_5m"),
    ),
    _ProfileQuestion(
        "Data held",
        "card_transactions_band",
        "cardTransactionsBand",
        "band",
        "Card transactions per year",
        ("none", "under_500k", "500k_5m", "over_5m"),
    ),
    _ProfileQuestion(
        "Data held",
        "sensitive_records_band",
        "sensitiveRecordsBand",
        "band",
        "Sensitive records (health, biometric, financial identifiers)",
        ("none", "under_100k", "100k_1m", "over_1m"),
    ),
    _ProfileQuestion(
        "Data held",
        "largest_repository_band",
        "largestRepositoryBand",
        "band",
        "Individuals held in the largest single system",
        ("under_100k", "100k_500k", "500k_1m", "1m_5m", "over_5m"),
    ),
    _ProfileQuestion(
        "Regulatory",
        "regulatory_regime",
        "regulatoryRegime",
        "band",
        "Strictest regulatory regime that applies",
        ("none", "nis2_essential", "nis2_important", "dora", "other_sectoral"),
    ),
    _ProfileQuestion(
        "Customers and contracts",
        "customer_count_band",
        "customerCountBand",
        "band",
        "Customer count",
        ("under_1k", "1k_10k", "10k_100k", "100k_1m", "over_1m"),
    ),
    _ProfileQuestion("Customers and contracts", "b2c_revenue_pct", "b2cRevenuePct", "pct", "B2C share of revenue"),
    _ProfileQuestion(
        "Customers and contracts",
        "recurring_revenue_pct",
        "recurringRevenuePct",
        "pct",
        "Recurring share of revenue",
    ),
    _ProfileQuestion(
        "Customers and contracts",
        "contracted_revenue_band",
        "contractedRevenueBand",
        "band",
        "Share of revenue under SLA or breach-liability clauses",
        ("none", "under_25", "25_75", "over_75"),
    ),
    _ProfileQuestion(
        "Customers and contracts",
        "contractual_liability_cap_band",
        "contractualLiabilityCapBand",
        "band",
        "Contractual liability cap, as a share of that revenue",
        ("under_25", "25_100", "100_200", "over_200", "no_cap"),
    ),
    _ProfileQuestion(
        "Funds and IP",
        "payment_flow_daily_value_band",
        "paymentFlowDailyValueBand",
        "band",
        "Daily value of outbound electronic payments, in USD",
        ("under_100k", "100k_500k", "500k_1m", "1m_5m", "over_5m"),
    ),
    _ProfileQuestion(
        "Funds and IP",
        "out_of_band_verification_gate",
        "outOfBandVerificationGate",
        "bool",
        "Out-of-band verification above an approval ceiling",
    ),
    _ProfileQuestion("Funds and IP", "out_of_band_threshold", "outOfBandThreshold", "usd", "Approval ceiling"),
    _ProfileQuestion(
        "Funds and IP",
        "rd_ip_value_band",
        "rdIpValueBand",
        "band",
        "R&D and IP value, as a share of revenue",
        ("none", "under_2", "2_8", "over_8"),
    ),
    _ProfileQuestion(
        "Extortion",
        "ransom_payment_posture",
        "ransomPaymentPosture",
        "bool",
        "Would pay a ransom",
    ),
    _ProfileQuestion("Extortion", "ransom_payment_ceiling", "ransomPaymentCeiling", "usd", "Ransom payment ceiling"),
    _ProfileQuestion(
        "Loss history",
        "worst_outage_band",
        "worstOutageBand",
        "band",
        "Worst outage, past three years",
        ("none", "under_1d", "1_3d", "3_7d", "1_2w", "over_2w"),
    ),
    _ProfileQuestion(
        "Loss history",
        "costliest_incident_band",
        "costliestIncidentBand",
        "band",
        "Costliest incident, past three years",
        ("none", "under_25k", "25k_100k", "100k_500k", "500k_2m", "over_2m"),
    ),
)

_PROFILE_QUESTION_BY_NAME = {q.name: q for q in _PROFILE_QUESTIONS}

_PROFILE_ANSWER_TYPES = {"usd": "number", "pct": "number", "bool": "boolean", "band": "string"}


def _fmt_profile_answer(question: _ProfileQuestion, value: object) -> str:
    if value is None:
        return "not answered"
    if question.kind == "usd":
        return _fmt_usd(value)
    if question.kind == "pct":
        return f"{value:g}%"
    if question.kind == "bool":
        return "yes" if value else "no"
    return _one_line(value, 60)


def _fmt_financial_profile(profile: dict, scope: str, link: str) -> str:
    lines = [f"Financial profile of {_one_line(scope, 200)}:"]
    if profile.get("updatedAt"):
        lines.append(f"  Updated: {str(profile['updatedAt'])[:10]}")
    if link:
        lines.append(link)
    section = ""
    for question in _PROFILE_QUESTIONS:
        if question.section != section:
            section = question.section
            lines.append(f"{section}:")
        answer = _fmt_profile_answer(question, profile.get(question.key))
        lines.append(f"  {question.label} ({question.name}): {answer}")
    return "\n".join(lines)


def _fmt_crq_settings(settings: dict) -> str:
    """The CRQ engine settings, one labelled line per setting OpenCRQ returns.

    ``crq-indicator-settings-router.ts`` (``CrqIndicatorSettingsSchema``); a
    key an older OpenCRQ does not return gets no line.
    """
    lines = ["CRQ engine settings:"]
    if "iterations" in settings:
        iterations = settings["iterations"]
        lines.append("  Simulation iterations: " + (f"{iterations:,}" if isinstance(iterations, int) else "not set"))
    weights = [
        f"{label} {_fmt_rate(settings[key])}"
        for key, label in (
            ("exposureWeightInternetFacing", "internet-facing"),
            ("exposureWeightInternal", "internal"),
            ("exposureWeightUnknown", "unknown"),
        )
        if key in settings
    ]
    if weights:
        lines.append(f"  Exposure weights: {', '.join(weights)}")
    if "susceptibilityGamma" in settings:
        lines.append(
            f"  Susceptibility gamma: {_fmt_rate(settings['susceptibilityGamma'])} "
            "(how stacked control capabilities combine on a technique: 1 counts "
            "each fully, 0 only the strongest)"
        )
    if "measuredValidityDays" in settings:
        days = settings["measuredValidityDays"]
        lines.append(
            "  A test result counts as a measurement for: "
            + (f"{days} days" if days is not None else "no limit (window off)")
        )
    if "unknownCriticalityCountsAs" in settings:
        lines.append(f"  Unknown criticality counts as: {settings['unknownCriticalityCountsAs']}")
    if "unknownExposureCountsAs" in settings:
        lines.append(f"  Unknown exposure counts as: {settings['unknownExposureCountsAs']}")
    return "\n".join(lines)


def _band(mean: float | None, p10: float | None, p90: float | None, fmt) -> str:
    """A mean framed by its P10 / P90, or ``not computed`` when the run carries none."""
    if mean is None:
        return "not computed"
    if p10 is None or p90 is None:
        return fmt(mean)
    return f"mean {fmt(mean)} (P10 {fmt(p10)} / P90 {fmt(p90)})"


def _fmt_run(run: dict) -> str:
    lines = [f"[CRQRun] id: {run.get('id', 'N/A')}"]
    if run.get("createdAt"):
        lines.append(f"  Created: {run['createdAt']}")
    if run.get("iterations") is not None:
        lines.append(f"  Iterations: {run['iterations']}")
    if run.get("vulnerabilityP50") is not None:
        lines.append(
            f"  Vulnerability: P5 {_fmt_rate(run.get('vulnerabilityP5'))} / "
            f"P50 {_fmt_rate(run['vulnerabilityP50'])} / "
            f"P95 {_fmt_rate(run.get('vulnerabilityP95'))}"
            + (f", mean {_fmt_rate(run['vulnerabilityMean'])}" if run.get("vulnerabilityMean") is not None else "")
        )
    lines.append(
        "  LEF (loss event frequency): " + _band(run.get("lefMean"), run.get("lefP10"), run.get("lefP90"), _fmt_rate)
    )
    lines.append(
        "  ALE (annualized loss expectancy): "
        + _band(run.get("aleMean"), run.get("aleP10"), run.get("aleP90"), _fmt_amount)
    )
    if run.get("magnitudeMean") is not None:
        lines.append(
            "  Loss of one successful attack: "
            + _band(
                run["magnitudeMean"],
                run.get("magnitudeP10"),
                run.get("magnitudeP90"),
                _fmt_amount,
            )
        )
    if run.get("tefLikely") is not None:
        lines.append(f"  TEF: min {run.get('tefMin')} / likely {run.get('tefLikely')} / max {run.get('tefMax')}")
    outcomes = [
        f"{label} {run[key]:.0%}"
        for key, label in (
            ("outcomeBlocked", "blocked"),
            ("outcomeEvicted", "evicted"),
            ("outcomeImpactDetected", "impact noticed"),
            ("outcomeImpactUndetected", "impact unnoticed"),
        )
        if run.get(key) is not None
    ]
    if outcomes:
        lines.append(f"  Attack outcomes: {', '.join(outcomes)}")
    if run.get("techniqueCount") is not None:
        lines.append(f"  Techniques: {run.get('coveredTechniqueCount', 0)} covered of {run['techniqueCount']}")
        if _no_covered_technique(run):
            lines.append(f"  Coverage: {NO_COVERED_TECHNIQUE_HINT}")
    return "\n".join(lines)


def _default_compared_runs(runs: list[dict[str, Any]], first_run_id: str, second_run_id: str) -> tuple[str, str, str]:
    """The two runs to compare when one or both were not given, or why there are none.

    The second run defaults to the latest run, the first to the run just before the second.
    """
    ordered = sorted((r for r in runs if r.get("id")), key=lambda r: str(r.get("createdAt") or ""), reverse=True)
    ids = [str(r["id"]) for r in ordered]
    if not second_run_id:
        if not ids:
            return "", "", "No CRQ runs recorded for this risk scenario: nothing to compare."
        second_run_id = ids[0]
        if second_run_id == first_run_id:
            return (
                "",
                "",
                (
                    f"first_run_id {first_run_id} is the latest run: pass a later second_run_id "
                    "or an earlier first_run_id."
                ),
            )
    if not first_run_id:
        if second_run_id not in ids:
            return (
                "",
                "",
                (
                    f"Run {second_run_id} is not a run of this risk scenario "
                    "(list them with list_opencrq_crq_run_history)."
                ),
            )
        index = ids.index(second_run_id)
        if index + 1 >= len(ids):
            return (
                "",
                "",
                (f"Run {second_run_id} is the first run of this risk scenario: no earlier run to compare it with."),
            )
        first_run_id = ids[index + 1]
    return first_run_id, second_run_id, ""


def _fmt_change_value(value: Any, fmt: str) -> str:
    """One side of a change, in the format OpenCRQ names for it."""
    if value is None:
        return "none"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if fmt == "share":
            return f"{value:.1%}"
        if fmt == "currency":
            return _fmt_usd(value)
        if fmt == "count":
            return f"{value:,.0f}"
        return _fmt_rate(value)
    return _one_line(value, 120)


def _is_computed_figure(event: dict[str, Any]) -> bool:
    return event.get("category") == _COMPUTED_CATEGORY


def _is_unattributed(event: dict[str, Any]) -> bool:
    return (event.get("sentence") or {}).get("key") == _UNATTRIBUTED_SENTENCE


def _fmt_change_moment(event: dict[str, Any], *, inputs_listed: bool) -> str:
    """When a change happened; a ``balance`` is a difference between the two runs with no time of its own."""
    moment = event.get("moment") or {}
    kind = moment.get("kind")
    if kind == "recorded":
        return f"recorded at {moment.get('at')}"
    if kind == "run":
        return f"at run {moment.get('runId')}"
    if kind == "balance":
        if not _is_computed_figure(event):
            return "changed between the two runs"
        return "computed by the engine" + (", a consequence of the changes listed" if inputs_listed else "")
    return "moment not stated"


def _fmt_change_item(given: dict[str, Any] | None) -> str:
    item = given or {}
    label = _one_line(item.get("label"), 160)
    key = _one_line(item.get("key"), 160)
    name = f"{label} ({key})" if label and key and label != key else label or key or "unnamed"
    return f"{_one_line(item.get('kind'), 40, 'item')} {name}"


def _fmt_change_event(event: dict[str, Any], *, inputs_listed: bool) -> str:
    direction = _CHANGE_DIRECTIONS.get(str(event.get("direction")), "direction not stated")
    line = (
        f"- [{_one_line(event.get('category'), 40, 'uncategorised')}] {direction}: "
        f"{_fmt_change_item(event.get('item'))}"
    )
    values = event.get("values")
    if values:
        fmt = str(values.get("format") or "")
        line += f": {_fmt_change_value(values.get('before'), fmt)} -> {_fmt_change_value(values.get('after'), fmt)}"
    line += f" ({_fmt_change_moment(event, inputs_listed=inputs_listed)})"
    if _is_unattributed(event):
        line += "; not attributed: no recorded input, model or estate change explains this move"
    group = event.get("group")
    if group:
        bands = ", ".join(
            f"{b.get('from') or 'no band'} -> {b.get('to') or 'no band'}: {b.get('count')}"
            for b in group.get("bands") or []
        )
        line += (
            f"\n    group {group.get('kind')}: {group.get('up', 0)} raise loss, "
            f"{group.get('down', 0)} lower it, from {group.get('from')} to {group.get('to')}"
            + (f"; bands {bands}" if bands else "")
        )
    return line


def _fmt_run_changes(changes: dict[str, Any]) -> str:
    """What OpenCRQ says moved a scenario's figures between two runs (aleChangeExplain.getRunChanges)."""
    before, after = changes.get("before") or {}, changes.get("after") or {}
    window = changes.get("runs") or []
    header = [
        "CRQ run changes",
        f"  First run: {before.get('id')} (created {before.get('createdAt')}, inputs read {before.get('readAt')})",
        f"  Second run: {after.get('id')} (created {after.get('createdAt')}, inputs read {after.get('readAt')})",
    ]
    if len(window) > 2:
        header.append(f"  Runs in the window, both included: {len(window)}")
    events = changes.get("events") or []
    if not events:
        header.append("  OpenCRQ lists no difference between these two runs.")
        return "\n".join(header)
    inputs_listed = not all(_is_computed_figure(e) for e in events)
    if any(_is_unattributed(e) for e in events):
        header.append(
            "  OpenCRQ could not attribute the ALE move: no recorded input, model or estate change explains it. "
            + (
                "The changes listed below do not account for it."
                if inputs_listed
                else "It lists no such change between these runs."
            )
        )
    elif not inputs_listed:
        header.append(
            "  OpenCRQ lists no input, model or estate change between these runs, only figures the engine "
            "computed, and flags no unattributed ALE move (it flags one above 0.1% when both runs have an ALE)."
        )
    groups = [e for e in events if e.get("group")]
    notes = []
    if groups:
        notes.append(
            "A group counts its CVEs or assets: page one with group_category and group_kind "
            "(group_from when several share them; offset, limit)."
        )
    return _quarantined(
        "\n".join(header) + f"\nEvents ({len(events)}; direction on the loss side):",
        "\n".join(_fmt_change_event(e, inputs_listed=inputs_listed) for e in events),
        "CRQ run changes (item labels)",
        *notes,
    )


def _pick_change_group(
    changes: dict[str, Any], category: str, kind: str, window_from: str
) -> tuple[dict[str, Any], str]:
    """The group of a comparison to page: OpenCRQ emits one group per window, so a category
    and kind can match several groups (several days, or both sides of an intermediate run)."""
    matches = [
        e["group"]
        for e in changes.get("events") or []
        if e.get("category") == category and (e.get("group") or {}).get("kind") == kind
    ]
    if window_from:
        matches = [g for g in matches if str(g.get("from")) == window_from]
    if len(matches) == 1:
        return matches[0], ""
    if not matches:
        within = f" from {window_from}" if window_from else ""
        return {}, (
            f"No {kind} group{within} in category {category} between these runs: "
            "call without group_category to see the groups the comparison holds."
        )
    windows = "\n".join(f"- group_from={g.get('from')} (to {g.get('to')})" for g in matches)
    return {}, (
        f"{len(matches)} {kind} groups in category {category} between these runs, one per window: "
        f"call again with group_from set to one of them.\n{windows}"
    )


def _fmt_change_group(category: str, kind: str, page: dict[str, Any], start: int) -> str:
    """One page of a change group (aleChangeExplain.getRunChangeGroup)."""
    rows = page.get("rows") or []
    total = page.get("total") or 0
    if not rows:
        return f"No row at offset {start} of the {kind} group in {category} ({total} in total)."
    lines = []
    for row in rows:
        direction = _CHANGE_DIRECTIONS.get(str(row.get("direction")), "direction not stated")
        line = f"- {direction}: {_fmt_change_item(row.get('item'))}"
        if row.get("from") or row.get("to"):
            line += f": band {row.get('from') or 'none'} -> {row.get('to') or 'none'}"
        if row.get("assets") is not None:
            line += f", {row['assets']} asset(s)"
        line += f" (at {row.get('at')})"
        lines.append(line)
    end = start + len(rows)
    more = f"Showing {start + 1}-{end} of {total}" + (
        f"; call again with offset={end} for the next ones." if end < total else "."
    )
    return _quarantined(
        f"Change group {kind} in {category}:",
        "\n".join(lines),
        "CRQ run change group (item labels)",
        more,
    )


#: The figure families OpenCRQ recomputes alone (crqIndicators.enqueueFamilyRecompute), with what each writes.
FIGURE_FAMILIES: dict[str, str] = {
    "levers": "control upgrade what-ifs",
    "techniques": "technique values",
    "cves": "CVE gains",
}

_LEVERS_RECOMPUTE = 'run_opencrq_crq_simulation(risk_scenario_id, family="levers")'


def _empty_what_if_reason(latest: dict[str, Any] | None, err: str | None) -> str:
    """Why a scenario has no control what-if, read off its latest run (*latest*, or the read's *err*).

    OpenCRQ writes control what-ifs only in a run whose ``profile`` carries ``levers``: a full
    simulation or a levers recompute. The automatic price passes compute the baseline alone, so a
    scenario can hold many runs and no what-if; a run that computed the levers and wrote no row found
    no control acting on the scenario's techniques, which running again does not change.
    """
    if err:
        return (
            "No control what-if results for this risk scenario, and its latest run could not be read "
            f"to say why ({err}). Control what-ifs are computed by {_LEVERS_RECOMPUTE}."
        )
    if not latest:
        return (
            "No control what-if results: this risk scenario has no CRQ run yet. Start a full "
            "simulation with run_opencrq_crq_simulation, then read this again."
        )
    run = f"{latest.get('createdAt', 'undated')} (id: {latest.get('id')})"
    profile = latest.get("profile")
    if isinstance(profile, list) and "levers" in profile:
        return (
            f"No control what-if results: the latest run, {run}, computed the control what-ifs and "
            "found no control acting on this scenario's techniques (no scored control capability "
            "on them). Running again changes nothing until a control capability is assessed on "
            "these techniques (list_opencrq_control_capabilities)."
        )
    computed = (
        f"computed {', '.join(profile)} only"
        if isinstance(profile, list) and profile
        else "computed the baseline only"
        if isinstance(profile, list)
        else "does not say which figures it computed"
    )
    return (
        "No control what-if results: none is stored for this risk scenario. "
        f"The latest run, {run}, {computed} (the automatic price runs compute the baseline, "
        f"never the control what-ifs). Compute them with {_LEVERS_RECOMPUTE}, wait for the job "
        "(get_opencrq_job), then read this again."
    )


def _what_if_date(dates: Any, err: str | None) -> str:
    """When the control what-ifs were computed, from ``getFigureFamilyDates`` (*dates*, or the read's *err*).

    OpenCRQ dates them by the oldest run still supplying one of the rows, so a date before the current
    ALE does not say that every row is that old.
    """
    dates = dates if isinstance(dates, dict) else {}
    levers = dates.get("levers")
    levers = levers if isinstance(levers, dict) else {}
    computed = _fmt_run_time(levers.get("computedAt"))
    if err or not computed:
        why = _one_line(err, 300) if err else "OpenCRQ gave none"
        return (
            f"The date these what-ifs were computed could not be read ({why}): they may be older than the current ALE."
        )
    if not levers.get("olderThanHeadline"):
        return f"Computed on {computed}, with the current ALE."
    headline = _fmt_run_time(dates.get("headlineAt"))
    return (
        f"Computed on {computed}, before the current ALE{f' of {headline}' if headline else ''}: some or all "
        f"rows may be out of date. Recompute with {_LEVERS_RECOMPUTE}."
    )


def register(base_url: str, headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def run_opencrq_crq_simulation(risk_scenario_id: str = "", family: str = "", tenant_id: str = "") -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        if family and family not in FIGURE_FAMILIES:
            return f"family must be one of {', '.join(FIGURE_FAMILIES)} (or empty for a full simulation)."
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        if family:
            what = f"the {family} figures ({FIGURE_FAMILIES[family]})"
            result, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.enqueueFamilyRecompute",
                "enqueue CRQ family recompute",
                input={"riskScenarioId": risk_scenario_id, "family": family},
                mutation=True,
                tenant_id=tenant or "",
            )
        else:
            what = "a CRQ simulation"
            result, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.enqueueSimulation",
                "enqueue CRQ simulation",
                input={"riskScenarioId": risk_scenario_id},
                mutation=True,
                tenant_id=tenant or "",
            )
        if err:
            return err
        job_id = (result or {}).get("jobId")
        read = "get_opencrq_crq_what_if" if family == "levers" else "get_opencrq_crq_run"
        return (
            f"Enqueued {what} for risk scenario {risk_scenario_id}"
            + (f" (job id: {job_id})" if job_id else "")
            + f". Check its status with get_opencrq_job, then read results with {read}."
        )

    async def get_opencrq_crq_run(risk_scenario_id: str = "", run_id: str = "", tenant_id: str = "") -> str:
        if not risk_scenario_id and not run_id:
            return "Provide risk_scenario_id (latest run) or run_id (specific run)."
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        if run_id:
            run, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.getRunWithScores",
                "get CRQ run",
                input={"runId": run_id},
                tenant_id=tenant,
            )
            if err:
                return err
            if not run:
                return f"CRQ run {run_id} not found."
            out = _fmt_run(run)
            values = run.get("techniqueWhatIfResults") or []
            if values:
                out += (
                    f"\n  Technique values ({len(values)}; ALE drop when the "
                    "technique never succeeds, then when its detection is "
                    "fully covered):"
                )
                for v in values[:20]:
                    out += (
                        f"\n    - {_one_line(v.get('externalId'), 20)} {_one_line(v.get('name'), 120)}: "
                        f"prevent {_fmt_amount(v.get('preventValueMean'))} / "
                        f"detect {_fmt_amount(v.get('detectValueMean'))}"
                    )
                if len(values) > 20:
                    out += f"\n    ... and {len(values) - 20} more."
                return _quarantined("", out, "CRQ run (technique names)")
            return out
        run, err = await _trpc(
            base_url,
            headers,
            "crqIndicators.getLatestRun",
            "get latest CRQ run",
            input={"riskScenarioId": risk_scenario_id},
            tenant_id=tenant,
        )
        if err:
            return err
        if not run:
            return "No CRQ simulation run recorded for this risk scenario. Start one with run_opencrq_crq_simulation."
        return _fmt_run(run)

    async def list_opencrq_crq_run_history(
        risk_scenario_id: str = "",
        tenant_id: str = "",
        offset: int = 0,
        limit: int = _RUN_HISTORY_PAGE,
        since: str = "",
        until: str = "",
    ) -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        start, err = _window_bound(since, "since")
        if err:
            return err
        end, err = _window_bound(until, "until")
        if err:
            return err
        if start and end and start > end:
            return "since is after until: no run can match."
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        runs, err = await _trpc(
            base_url,
            headers,
            "crqIndicators.getRunHistory",
            "get CRQ run history",
            input={"riskScenarioId": risk_scenario_id},
            tenant_id=tenant,
        )
        if err:
            return err
        runs = runs or []
        if not runs:
            return "No CRQ runs recorded for this risk scenario."
        total = len(runs)
        if start or end:
            runs = [r for r in runs if _in_window(r, start, end)]
            if not runs:
                return f"No CRQ run of this risk scenario was created in the window ({total} in all)."
        size = min(max(int(limit or _RUN_HISTORY_PAGE), 1), _RUN_HISTORY_PAGE_MAX)
        first = max(int(offset or 0), 0)
        shown = runs[first : first + size]
        if not shown:
            return f"offset {first} is past the end: {len(runs)} matching, {total} in all."
        lines = [f"CRQ run history ({len(shown)} of {len(runs)}, {total} in all):"]
        for r in shown:
            lines.append(
                f"- {r.get('createdAt', 'undated')} (id: {r.get('id')}): "
                f"ALE mean {_fmt_amount(r.get('aleMean'))}, "
                f"LEF mean {_fmt_rate(r.get('lefMean'))}"
            )
        following = first + len(shown)
        if following < len(runs):
            lines.append(f"... {len(runs) - following} more: call again with offset={following} for the next ones.")
        return "\n".join(lines)

    async def get_opencrq_crq_run_changes(
        risk_scenario_id: str = "",
        first_run_id: str = "",
        second_run_id: str = "",
        time_zone: str = "",
        group_category: str = "",
        group_kind: str = "",
        group_from: str = "",
        offset: int = 0,
        limit: int = _CHANGE_GROUP_PAGE,
        tenant_id: str = "",
    ) -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        if bool(group_category) != bool(group_kind):
            return "group_category and group_kind go together: pass both to page one group, or neither."
        if group_from and not group_category:
            return "group_from selects among the groups of group_category and group_kind: pass them too."
        if group_category and group_category not in _CHANGE_CATEGORIES:
            return f"group_category must be one of {', '.join(_CHANGE_CATEGORIES)}."
        if group_kind and group_kind not in _CHANGE_GROUP_KINDS:
            return f"group_kind must be one of {', '.join(_CHANGE_GROUP_KINDS)}."
        zone = (time_zone or "UTC").strip()
        if not zone[:1].isalpha():
            return "time_zone must be an IANA zone name such as Europe/Paris (a bare offset is refused)."
        async with _client(headers, timeout=60) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            if not first_run_id or not second_run_id:
                runs, err = await _trpc(
                    base_url,
                    headers,
                    "crqIndicators.getRunHistory",
                    "get CRQ run history",
                    input={"riskScenarioId": risk_scenario_id},
                    tenant_id=tenant or "",
                    client=client,
                )
                if err:
                    return err
                first_run_id, second_run_id, why = _default_compared_runs(runs or [], first_run_id, second_run_id)
                if why:
                    return why
            changes, err = await _trpc(
                base_url,
                headers,
                "aleChangeExplain.getRunChanges",
                "get CRQ run changes",
                input={
                    "riskScenarioId": risk_scenario_id,
                    "firstRunId": first_run_id,
                    "secondRunId": second_run_id,
                    "timeZone": zone,
                },
                tenant_id=tenant or "",
                client=client,
            )
            if err:
                return err
            if not changes:
                return (
                    f"OpenCRQ compares no such runs: {first_run_id} and {second_run_id} are not both "
                    f"runs of risk scenario {risk_scenario_id} (list them with "
                    "list_opencrq_crq_run_history)."
                )
            if not group_category:
                return _fmt_run_changes(changes)
            group, why = _pick_change_group(changes, group_category, group_kind, group_from)
            if why:
                return why
            size = min(max(int(limit or _CHANGE_GROUP_PAGE), 1), _CHANGE_GROUP_PAGE_MAX)
            start = max(int(offset or 0), 0)
            page, err = await _trpc(
                base_url,
                headers,
                "aleChangeExplain.getRunChangeGroup",
                "get CRQ run change group",
                input={
                    "riskScenarioId": risk_scenario_id,
                    "firstRunId": first_run_id,
                    "secondRunId": second_run_id,
                    "category": group_category,
                    "kind": group_kind,
                    "from": group.get("from"),
                    "to": group.get("to"),
                    "search": "",
                    "sort": None,
                    "offset": start,
                    "limit": size,
                },
                tenant_id=tenant or "",
                client=client,
            )
        if err:
            return err
        if not page:
            return "OpenCRQ answered no page for this group."
        return _fmt_change_group(group_category, group_kind, page, start)

    async def get_opencrq_crq_what_if(
        risk_scenario_id: str = "",
        tenant_id: str = "",
        offset: int = 0,
        limit: int = _WHAT_IF_PAGE,
        control_id: str = "",
    ) -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            results, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.getWhatIfResults",
                "get CRQ what-if results",
                input={"riskScenarioId": risk_scenario_id},
                tenant_id=tenant,
                client=client,
            )
            if err:
                return err
            if not results:
                latest, latest_err = await _trpc(
                    base_url,
                    headers,
                    "crqIndicators.getLatestRun",
                    "get latest CRQ run",
                    input={"riskScenarioId": risk_scenario_id},
                    tenant_id=tenant or "",
                    client=client,
                )
                return _empty_what_if_reason(latest, latest_err)
            dates, dates_err = await _trpc(
                base_url,
                headers,
                "crqIndicators.getFigureFamilyDates",
                "get CRQ figure dates",
                input={"riskScenarioId": risk_scenario_id},
                tenant_id=tenant or "",
                client=client,
            )
            capabilities, names_err = await _trpc(
                base_url,
                headers,
                "controlCapabilities.getControlCapabilities",
                "list control capabilities",
                tenant_id=tenant,
                client=client,
            )
        # Without the names the rows still stand on their capability ids.
        known = [] if names_err else capabilities or []
        names = {c.get("id"): f"{_one_line(c.get('externalId'), 40)} {_one_line(c.get('name'), 200)}" for c in known}
        results = sorted(results, key=lambda r: r.get("aleReductionMean") or 0, reverse=True)
        total = len(results)
        if control_id:
            wanted = {control_id} | {c.get("id") for c in known if c.get("externalId") == control_id}
            results = [r for r in results if r.get("controlId") in wanted]
            if not results:
                return f"No what-if row for control {_one_line(control_id, 80)} among the {total} rows."
        size = min(max(int(limit or _WHAT_IF_PAGE), 1), _WHAT_IF_PAGE_MAX)
        shown, more = _page(results, max(int(offset or 0), 0), size)
        if not shown:
            return more
        lines = []
        for r in shown:
            moves = ", ".join(
                f"{axis} {r.get(f'current{axis.capitalize()}')} -> {r.get(f'upgraded{axis.capitalize()}')}"
                for axis in ("strength", "coverage")
            )
            control_id = r.get("controlId", "unknown")
            label = f"{names[control_id]} (id: {control_id})" if control_id in names else control_id
            lines.append(
                f"- control {label} "
                f"({r.get('dimension', 'unknown')} upgrade): {moves}: "
                f"ALE reduction mean {_fmt_amount(r.get('aleReductionMean'))} "
                f"(P10 {_fmt_amount(r.get('aleReductionP10'))} / "
                f"P90 {_fmt_amount(r.get('aleReductionP90'))})"
                + (f" [no gain: {_one_line(r['zeroReason'], 120)}]" if r.get("zeroReason") else "")
            )
        return _quarantined(
            f"Control upgrade what-if results ({total}, largest ALE reduction first):\n{_what_if_date(dates, dates_err)}",
            "\n".join(lines),
            "CRQ what-if results (control capability names)",
            more,
        )

    async def get_opencrq_tef_input(risk_scenario_id: str = "", tenant_id: str = "") -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        scenario = {"riskScenarioId": risk_scenario_id}
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            mode, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.getTefMode",
                "get TEF mode",
                input=scenario,
                tenant_id=tenant,
                client=client,
            )
            if err:
                return err
            procedure, action = (
                ("crqIndicators.getAutoTefEstimate", "get automatic TEF estimate")
                if mode == "auto"
                else ("crqIndicators.getTefInput", "get TEF input")
            )
            tef, err = await _trpc(
                base_url,
                headers,
                procedure,
                action,
                input=scenario,
                tenant_id=tenant,
                client=client,
            )
        if err:
            return err
        if not tef:
            return f"TEF of risk scenario {risk_scenario_id}: manual, with no value entered yet."
        triplet = (
            f"min {_fmt_rate(tef.get('min'))} / likely {_fmt_rate(tef.get('likely'))} / "
            f"max {_fmt_rate(tef.get('max'))} events per year"
        )
        if mode == "auto":
            fallback = tef.get("fallbackReason")
            return (
                f"TEF of risk scenario {risk_scenario_id}: automatic estimate, {triplet}"
                + (f" (fallback: {str(fallback).replace('_', ' ')})" if fallback else "")
                + f", computed {str(tef.get('createdAt', '?'))[:10]}. Setting values "
                "with update_opencrq_tef_input switches the scenario to manual."
            )
        return (
            f"TEF of risk scenario {risk_scenario_id}: manual, {triplet} "
            f"(updated {str(tef.get('updatedAt', '?'))[:10]})."
        )

    async def update_opencrq_tef_input(
        risk_scenario_id: str = "",
        min_value: float | None = None,
        likely_value: float | None = None,
        max_value: float | None = None,
        mode: str = "manual",
        tenant_id: str = "",
    ) -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        mode = (mode or "manual").strip().lower()
        if mode not in _TEF_MODES:
            return "mode must be manual or auto."
        values = (min_value, likely_value, max_value)
        if mode == "auto":
            if any(v is not None for v in values):
                return "Omit the values with mode=auto: the scenario then uses the automatic estimate."
        else:
            if any(v is None for v in values):
                return "min_value, likely_value and max_value are required with mode=manual."
            if min_value < 0 or likely_value <= 0 or max_value <= 0:
                return "min_value must be >= 0 and likely_value / max_value must be > 0."
            if not min_value <= likely_value <= max_value:
                return "Values must satisfy min_value <= likely_value <= max_value."
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            # Leaving auto copies the automatic estimate into the manual values,
            # so the switch goes first and the values land over it.
            _, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.setTefMode",
                "set TEF mode",
                input={"riskScenarioId": risk_scenario_id, "tefMode": mode},
                mutation=True,
                tenant_id=tenant,
                client=client,
            )
            if err:
                return err
            if mode == "auto":
                return f"Risk scenario {risk_scenario_id} uses the automatic TEF estimate again."
            _, err = await _trpc(
                base_url,
                headers,
                "crqIndicators.upsertTefInput",
                "update TEF input",
                input={
                    "riskScenarioId": risk_scenario_id,
                    "min": min_value,
                    "likely": likely_value,
                    "max": max_value,
                },
                mutation=True,
                tenant_id=tenant,
                client=client,
            )
        if err:
            return err
        return (
            f"Set the TEF of risk scenario {risk_scenario_id} by hand: min {min_value} / "
            f"likely {likely_value} / max {max_value}. The next CRQ run uses these values."
        )

    async def list_opencrq_loss_drivers(tenant_id: str = "") -> str:
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        drivers, err = await _trpc(
            base_url,
            headers,
            "lossDrivers.getLossDrivers",
            "list loss drivers",
            tenant_id=tenant,
        )
        if err:
            return err
        drivers = drivers or []
        if not drivers:
            return "No loss drivers found."
        lines = [
            f"- {_one_line(d.get('name'), 200, 'unnamed')} "
            f"({_one_line(d.get('lossCategoryName'), 120, 'uncategorized')}, "
            f"id: {d.get('id')})"
            for d in drivers[:40]
        ]
        return _quarantined(
            f"Loss drivers ({len(drivers)}):",
            "\n".join(lines),
            "loss drivers",
            f"... and {len(drivers) - 40} more." if len(drivers) > 40 else "",
        )

    async def get_opencrq_loss_driver(loss_driver_id: str = "", tenant_id: str = "") -> str:
        if not loss_driver_id:
            return "loss_driver_id is required."
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        driver, err = await _trpc(
            base_url,
            headers,
            "lossDrivers.getLossDriver",
            "get loss driver",
            input={"id": loss_driver_id},
            tenant_id=tenant,
        )
        if err:
            return err
        if not driver:
            return f"Loss driver {loss_driver_id} not found."
        lines = [f"[LossDriver] {_one_line(driver.get('name'), 200, 'unnamed')}"]
        lines.append(f"  ID: {driver.get('id', 'N/A')}")
        link = _grc_link(base_url, tenant, "loss_driver", driver.get("id"))
        if link:
            lines.append(link)
        for key, label in (
            ("lossCategoryName", "Category"),
            ("dwellSensitivity", "Dwell sensitivity"),
            ("scalingVariable", "Scales with"),
        ):
            if driver.get(key):
                lines.append(f"  {label}: {_one_line(driver[key], 120)}")
        if driver.get("description"):
            lines.append(f"  Description: {_one_line(driver['description'], 300)}")
        return _quarantined("", "\n".join(lines), "loss driver")

    async def update_opencrq_loss_estimates(
        risk_scenario_id: str = "",
        estimates: list[dict] | None = None,
        tenant_id: str = "",
    ) -> str:
        if not risk_scenario_id:
            return "risk_scenario_id is required."
        if not estimates:
            return "estimates is required - a list of objects with loss_driver_id and min/likely/max values."
        cleaned = []
        reverted: list[str] = []
        seen: set[str] = set()
        for e in estimates:
            if not isinstance(e, dict) or not e.get("loss_driver_id"):
                return "each estimate requires a loss_driver_id."
            driver_id = str(e["loss_driver_id"])
            if driver_id in seen:
                return "each loss_driver_id may appear only once."
            seen.add(driver_id)
            action = str(e.get("action") or "set").strip().lower()
            if action not in _ESTIMATE_ACTIONS:
                return "each estimate's action must be set, clear or revert."
            if action == "revert":
                reverted.append(driver_id)
                continue
            if action == "clear":
                cleaned.append({"lossDriverId": driver_id, "action": "clear"})
                continue
            values = {}
            for src, dst in (
                ("min_value", "minValue"),
                ("likely_value", "likelyValue"),
                ("max_value", "maxValue"),
            ):
                raw = e.get(src)
                if raw is None:
                    values[dst] = None
                    continue
                try:
                    values[dst] = float(raw)
                except (TypeError, ValueError):
                    return f"each estimate's {src} must be a number."
            known = [v for v in values.values() if v is not None]
            if any(v < 0 for v in known):
                return "estimate values must be >= 0."
            if known != sorted(known):
                return "each estimate must satisfy min_value <= likely_value <= max_value (among the provided values)."
            cleaned.append({"lossDriverId": driver_id, "action": "set", **values})
        # The write is guarded by a fingerprint of the rows read last: the
        # newest updatedAt and the row count (a deletion cannot lower the
        # newest date).
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            rows, err = await _trpc(
                base_url,
                headers,
                "scenarioLossEstimates.getScenarioLossEstimates",
                "list loss estimates",
                input={"riskScenarioId": risk_scenario_id},
                tenant_id=tenant,
                client=client,
            )
            if err:
                return err
            rows = rows or []
            stamps = [r["updatedAt"] for r in rows if r.get("updatedAt")]
            _, err = await _trpc(
                base_url,
                headers,
                "scenarioLossEstimates.upsertScenarioLossEstimates",
                "update loss estimates",
                input={
                    "riskScenarioId": risk_scenario_id,
                    "estimates": cleaned,
                    "updatedAt": max(stamps) if stamps else None,
                    "rowCount": len(rows),
                    **({"revertLossDriverIds": reverted} if reverted else {}),
                },
                mutation=True,
                tenant_id=tenant,
                client=client,
            )
        if getattr(err, "reason", None) == "STALE_WRITE":
            return (
                f"Error: the loss estimates of risk scenario {risk_scenario_id} "
                "changed since they were read, so nothing was saved. Read them "
                "again (get_opencrq_financial_summary) and, with the user's "
                "confirmation, retry."
            )
        if err:
            return err
        cleared = sum(1 for c in cleaned if c["action"] == "clear")
        return (
            f"Set {len(cleaned) - cleared}, cleared {cleared} and reverted "
            f"{len(reverted)} loss estimate(s) for risk scenario {risk_scenario_id}."
        )

    async def get_opencrq_crq_settings(tenant_id: str = "") -> str:
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        settings, err = await _trpc(
            base_url,
            headers,
            "crqIndicatorSettings.getCrqIndicatorSettings",
            "get CRQ settings",
            tenant_id=tenant,
        )
        if err:
            return err
        if not settings:
            return "No CRQ settings found for this tenant."
        return _fmt_crq_settings(settings)

    async def update_opencrq_crq_settings(
        iterations: int = 0,
        exposure_weight_internet_facing: float = 0,
        exposure_weight_internal: float = 0,
        susceptibility_gamma: float | None = None,
        measured_validity_days: int | None = None,
        unknown_criticality_counts_as: str = "",
        unknown_exposure_counts_as: str = "",
        tenant_id: str = "",
    ) -> str:
        payload: dict = {}
        if iterations:
            if not 1 <= iterations <= _MAX_ITERATIONS:
                return f"iterations must be between 1 and {_MAX_ITERATIONS}."
            payload["iterations"] = iterations
        for key, value in (
            ("exposureWeightInternetFacing", exposure_weight_internet_facing),
            ("exposureWeightInternal", exposure_weight_internal),
        ):
            if value:
                if value <= 0:
                    return "exposure weights must be positive numbers."
                payload[key] = value
        if susceptibility_gamma is not None:
            if not 0 <= susceptibility_gamma <= 1:
                return "susceptibility_gamma must be between 0 and 1."
            payload["susceptibilityGamma"] = susceptibility_gamma
        if measured_validity_days is not None:
            if measured_validity_days < 0:
                return "measured_validity_days must be >= 0 (0 turns the window off)."
            payload["measuredValidityDays"] = measured_validity_days or None
        if unknown_criticality_counts_as:
            if unknown_criticality_counts_as not in _DECLARED_CRITICALITIES:
                return "unknown_criticality_counts_as must be among: " + ", ".join(_DECLARED_CRITICALITIES) + "."
            payload["unknownCriticalityCountsAs"] = unknown_criticality_counts_as
        if unknown_exposure_counts_as:
            if unknown_exposure_counts_as not in _UNKNOWN_EXPOSURE_COUNTS_AS:
                return "unknown_exposure_counts_as must be internal or internet_facing."
            payload["unknownExposureCountsAs"] = unknown_exposure_counts_as
        if not payload:
            return "Provide at least one setting to update."
        tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
        if err:
            return err
        _, err = await _trpc(
            base_url,
            headers,
            "crqIndicatorSettings.updateCrqIndicatorSettings",
            "update CRQ settings",
            input=payload,
            mutation=True,
            tenant_id=tenant,
        )
        if err:
            return err
        return "Updated CRQ engine settings."

    async def get_opencrq_financial_profile(organization_id: str = "", tenant_id: str = "") -> str:
        if not organization_id:
            return "organization_id is required."
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            scope, err = await _organization_scope(base_url, headers, tenant, organization_id, client=client)
            if err:
                return err
            profile, err = await _trpc(
                base_url,
                headers,
                "financialProfiles.getFinancialProfile",
                "get financial profile",
                input={"organizationId": organization_id},
                tenant_id=tenant,
                client=client,
            )
        if err:
            return err
        if not profile:
            return f"The financial profile of {_one_line(scope, 200)} has not been filled in yet."
        return _quarantined(
            "",
            _fmt_financial_profile(profile, scope, _grc_link(base_url, tenant, "organization", organization_id)),
            "risk scope financial profile (scope name and answers)",
        )

    async def update_opencrq_financial_profile(
        organization_id: str = "",
        answers: dict | None = None,
        clear: list[str] | None = None,
        tenant_id: str = "",
    ) -> str:
        if not organization_id:
            return "organization_id is required."
        to_set = answers or {}
        if not isinstance(to_set, dict):
            return "answers must be an object mapping question names to their answers."
        to_clear = set(clear or [])
        if not to_set and not to_clear:
            return "Give at least one answer to set or one question to clear."
        unknown = sorted((to_set.keys() | to_clear) - _PROFILE_QUESTION_BY_NAME.keys())
        if unknown:
            return (
                f"Unknown financial profile question(s): {', '.join(unknown)}. The questions are: "
                + ", ".join(q.name for q in _PROFILE_QUESTIONS)
                + "."
            )
        both = sorted(to_set.keys() & to_clear)
        if both:
            return f"Both set and cleared: {', '.join(both)}. Give each question one change."
        # OpenCRQ replaces the whole questionnaire on save and requires every key, so
        # the questions this call does not name are sent back as they were read.
        async with _client(headers, timeout=30) as client:
            tenant, err = await _resolve_tenant(base_url, headers, tenant_id, client=client)
            if err:
                return err
            scope, err = await _organization_scope(base_url, headers, tenant, organization_id, client=client)
            if err:
                return err
            current, err = await _trpc(
                base_url,
                headers,
                "financialProfiles.getFinancialProfile",
                "get financial profile",
                input={"organizationId": organization_id},
                tenant_id=tenant,
                client=client,
            )
            if err:
                return err
            merged = {q.key: (current or {}).get(q.key) for q in _PROFILE_QUESTIONS}
            for name, value in to_set.items():
                merged[_PROFILE_QUESTION_BY_NAME[name].key] = value
            for name in to_clear:
                merged[_PROFILE_QUESTION_BY_NAME[name].key] = None
            _, err = await _trpc(
                base_url,
                headers,
                "financialProfiles.saveFinancialProfile",
                "save financial profile",
                input={
                    "organizationId": organization_id,
                    "answers": {
                        "loadedDailyLabourCost": merged["loadedDailyLabourCost"],
                        "annualRevenue": merged["annualRevenue"],
                        "grossMarginPct": merged["grossMarginPct"],
                        "operatingDaysBand": merged["operatingDaysBand"],
                        "seasonalPeakPct": merged["seasonalPeakPct"],
                        "itDependentRevenuePct": merged["itDependentRevenuePct"],
                        "timeToRevenueImpactBand": merged["timeToRevenueImpactBand"],
                        "fullRestoreBand": merged["fullRestoreBand"],
                        "revenueRecaptureBand": merged["revenueRecaptureBand"],
                        "restoreTestRecency": merged["restoreTestRecency"],
                        "recordsHeldGate": merged["recordsHeldGate"],
                        "individualsBand": merged["individualsBand"],
                        "cardTransactionsBand": merged["cardTransactionsBand"],
                        "sensitiveRecordsBand": merged["sensitiveRecordsBand"],
                        "largestRepositoryBand": merged["largestRepositoryBand"],
                        "regulatoryRegime": merged["regulatoryRegime"],
                        "customerCountBand": merged["customerCountBand"],
                        "b2cRevenuePct": merged["b2cRevenuePct"],
                        "recurringRevenuePct": merged["recurringRevenuePct"],
                        "contractedRevenueBand": merged["contractedRevenueBand"],
                        "contractualLiabilityCapBand": merged["contractualLiabilityCapBand"],
                        "paymentFlowDailyValueBand": merged["paymentFlowDailyValueBand"],
                        "outOfBandVerificationGate": merged["outOfBandVerificationGate"],
                        "outOfBandThreshold": merged["outOfBandThreshold"],
                        "rdIpValueBand": merged["rdIpValueBand"],
                        "ransomPaymentPosture": merged["ransomPaymentPosture"],
                        "ransomPaymentCeiling": merged["ransomPaymentCeiling"],
                        "worstOutageBand": merged["worstOutageBand"],
                        "costliestIncidentBand": merged["costliestIncidentBand"],
                    },
                },
                mutation=True,
                tenant_id=tenant,
                client=client,
            )
        if err:
            return err
        changes = []
        if to_set:
            changes.append(f"set {', '.join(sorted(to_set))}")
        if to_clear:
            changes.append(f"cleared {', '.join(sorted(to_clear))}")
        return (
            f"Saved the financial profile of {_one_line(scope, 200)}: {'; '.join(changes)}. OpenCRQ "
            "re-derives the loss estimates of its risk scenarios from it."
        )

    executor.register("run_opencrq_crq_simulation", run_opencrq_crq_simulation)
    executor.register("get_opencrq_crq_run", get_opencrq_crq_run)
    executor.register("list_opencrq_crq_run_history", list_opencrq_crq_run_history)
    executor.register("get_opencrq_crq_run_changes", get_opencrq_crq_run_changes)
    executor.register("get_opencrq_crq_what_if", get_opencrq_crq_what_if)
    executor.register("get_opencrq_tef_input", get_opencrq_tef_input)
    executor.register("update_opencrq_tef_input", update_opencrq_tef_input)
    executor.register("list_opencrq_loss_drivers", list_opencrq_loss_drivers)
    executor.register("get_opencrq_loss_driver", get_opencrq_loss_driver)
    executor.register("update_opencrq_loss_estimates", update_opencrq_loss_estimates)
    executor.register("get_opencrq_crq_settings", get_opencrq_crq_settings)
    executor.register("update_opencrq_crq_settings", update_opencrq_crq_settings)
    executor.register("get_opencrq_financial_profile", get_opencrq_financial_profile)
    executor.register("update_opencrq_financial_profile", update_opencrq_financial_profile)

    _scenario_prop = {
        "risk_scenario_id": {
            "type": "string",
            "description": "Risk scenario UUID.",
        }
    }
    _organization_prop = {
        "organization_id": {
            "type": "string",
            "description": ("Organization (risk scope) UUID (use list_opencrq_organizations to discover)."),
        }
    }

    return [
        ToolDefinition(
            name="run_opencrq_crq_simulation",
            effects=Effects.ADDS,
            description=(
                "Enqueue a cyber risk quantification (CRQ) Monte Carlo "
                "simulation for an OpenCRQ risk scenario, or with family one "
                "figure family alone (levers: the control upgrade what-ifs "
                "get_opencrq_crq_what_if reads). Returns the "
                "background job id (check its status with get_opencrq_job). "
                "Confirm with the user before starting a simulation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    "family": {
                        "type": "string",
                        "enum": list(FIGURE_FAMILIES),
                        "description": (
                            "Recompute this figure family alone instead of a full "
                            "simulation: levers (control upgrade what-ifs), "
                            "techniques (technique values) or cves (CVE gains)."
                        ),
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_crq_run",
            effects=Effects.READ,
            description=(
                "Get a CRQ simulation run of an OpenCRQ risk scenario: pass "
                "risk_scenario_id for the latest run, or run_id for a "
                "specific run including the value of each technique. Returns "
                "vulnerability, LEF, the loss of one successful attack and "
                "ALE (mean with P10 / P90)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    "run_id": {
                        "type": "string",
                        "description": "Specific CRQ run UUID (with scores).",
                    },
                    **TENANT_PROP,
                },
                # At least one selector so pre-dispatch jsonschema
                # validation rejects an empty call before the tool
                # executes (the runtime check stays as defense in depth).
                "anyOf": [
                    {"required": ["risk_scenario_id"]},
                    {"required": ["run_id"]},
                ],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_opencrq_crq_run_history",
            effects=Effects.READ,
            description=(
                "List the past CRQ simulation runs of an OpenCRQ risk "
                "scenario, newest first, with their headline ALE and LEF "
                "means; page with offset and limit, bound by time with since "
                "and until."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    **OFFSET_PROP,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _RUN_HISTORY_PAGE_MAX,
                        "default": _RUN_HISTORY_PAGE,
                        "description": "Runs shown per page.",
                    },
                    "since": {
                        "type": "string",
                        "description": "Only runs created at or after this ISO 8601 date or date-time.",
                    },
                    "until": {
                        "type": "string",
                        "description": "Only runs created at or before this ISO 8601 date or date-time.",
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_crq_run_changes",
            effects=Effects.READ,
            description=(
                "Explain what moved an OpenCRQ risk scenario's figures (vulnerability, TEF, "
                "loss, ALE) between two CRQ runs: each change event (threat weighting, model "
                "setting, control, technique coverage, findings, assets, TEF input) with its "
                "before and after values, and whether OpenCRQ could not attribute the ALE move to them. "
                "Defaults to the latest run against the one before it."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    "first_run_id": {
                        "type": "string",
                        "description": "Earlier run UUID; default: the run before the second.",
                    },
                    "second_run_id": {
                        "type": "string",
                        "description": "Later run UUID; default: the latest run.",
                    },
                    "time_zone": {
                        "type": "string",
                        "description": "IANA zone deciding the day a change falls on; default UTC.",
                    },
                    "group_category": {
                        "type": "string",
                        "enum": list(_CHANGE_CATEGORIES),
                        "description": "With group_kind: page the CVEs or assets of that group.",
                    },
                    "group_kind": {"type": "string", "enum": list(_CHANGE_GROUP_KINDS)},
                    "group_from": {"type": "string", "description": "Group window start, when several match."},
                    **OFFSET_PROP,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _CHANGE_GROUP_PAGE_MAX,
                        "default": _CHANGE_GROUP_PAGE,
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_crq_what_if",
            effects=Effects.READ,
            description=(
                "Get the control upgrade what-if results of an OpenCRQ risk "
                "scenario: how much upgrading each control's strength or "
                "coverage would reduce the ALE (useful for "
                "prioritizing remediation). Gives the date they were computed and "
                "says when they are older than the current ALE. An empty answer says why: no run "
                "computed them yet (compute them with run_opencrq_crq_simulation "
                "family levers) or no control acts on the scenario."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    **OFFSET_PROP,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _WHAT_IF_PAGE_MAX,
                        "default": _WHAT_IF_PAGE,
                        "description": "Rows shown per page.",
                    },
                    "control_id": {
                        "type": "string",
                        "description": "Only this control (capability id or external id), whatever its rank.",
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_tef_input",
            effects=Effects.READ,
            description=(
                "Get the threat event frequency (TEF) of an OpenCRQ risk "
                "scenario (min / likely / max events per year): the automatic "
                "estimate when the scenario is in auto mode, the default, or "
                "the values entered by hand when it is in manual mode."
            ),
            input_schema={
                "type": "object",
                "properties": {**_scenario_prop, **TENANT_PROP},
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="update_opencrq_tef_input",
            effects=Effects.CHANGES,
            description=(
                "Set the threat event frequency (TEF) of an OpenCRQ risk "
                "scenario by hand (min <= likely <= max, events per year), "
                "which switches it to manual mode so the next CRQ run uses "
                "these values, or put it back on the automatic estimate with "
                "mode=auto and no values. Confirm with the user before updating."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    "min_value": {"type": "number", "minimum": 0},
                    "likely_value": {"type": "number", "exclusiveMinimum": 0},
                    "max_value": {"type": "number", "exclusiveMinimum": 0},
                    "mode": {
                        "type": "string",
                        "enum": list(_TEF_MODES),
                        "default": "manual",
                        "description": (
                            "manual (default) to set the three values, auto to return to the automatic estimate."
                        ),
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_opencrq_loss_drivers",
            effects=Effects.READ,
            description=(
                "List the loss drivers of an OpenCRQ tenant (the financial "
                "impact taxonomy used by CRQ estimates) with their loss "
                "category."
            ),
            input_schema={"type": "object", "properties": {**TENANT_PROP}},
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_loss_driver",
            effects=Effects.READ,
            description=(
                "Get an OpenCRQ loss driver's detail including its loss "
                "category, dwell sensitivity and what it scales with."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "loss_driver_id": {
                        "type": "string",
                        "description": "Loss driver UUID.",
                    },
                    **TENANT_PROP,
                },
                "required": ["loss_driver_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="update_opencrq_loss_estimates",
            effects=Effects.CHANGES,
            description=(
                "Set or clear the per-loss-driver financial estimates of an "
                "OpenCRQ risk scenario. Each estimate has a loss_driver_id "
                "and min/likely/max dollar values (min <= likely <= max), or "
                "action=clear to delete that driver's estimate, or "
                "action=revert to give it back its figures derived from the "
                "financial profile; drivers not listed are left untouched. "
                "Confirm with the user before updating."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_scenario_prop,
                    "estimates": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "loss_driver_id": {"type": "string"},
                                "action": {
                                    "type": "string",
                                    "enum": _ESTIMATE_ACTIONS,
                                    "default": "set",
                                },
                                "min_value": {"type": "number", "minimum": 0},
                                "likely_value": {"type": "number", "minimum": 0},
                                "max_value": {"type": "number", "minimum": 0},
                            },
                            "required": ["loss_driver_id"],
                        },
                    },
                    **TENANT_PROP,
                },
                "required": ["risk_scenario_id", "estimates"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_crq_settings",
            effects=Effects.READ,
            description=(
                "Get the OpenCRQ CRQ engine settings: simulation iterations, "
                "exposure weights, how stacked control capabilities combine, "
                "how long a test result counts as a measurement, and how an "
                "asset of unknown criticality or exposure counts."
            ),
            input_schema={"type": "object", "properties": {**TENANT_PROP}},
            source=_SOURCE,
        ),
        ToolDefinition(
            name="update_opencrq_crq_settings",
            effects=Effects.CHANGES,
            description=(
                "Update the OpenCRQ CRQ engine settings: simulation "
                "iterations, exposure weights, how stacked control "
                "capabilities combine, how long a test result counts as a "
                "measurement, and how an asset of unknown criticality or "
                "exposure counts. Settings you omit stay as they are. They "
                "affect the whole tenant's simulations and finding scores - "
                "confirm with the user before changing them."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "iterations": {"type": "integer", "minimum": 1, "maximum": _MAX_ITERATIONS},
                    "exposure_weight_internet_facing": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                    },
                    "exposure_weight_internal": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                    },
                    "susceptibility_gamma": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": (
                            "How stacked control capabilities combine on a "
                            "technique: 1 counts each fully, 0 only the strongest."
                        ),
                    },
                    "measured_validity_days": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Days a test result keeps counting as a measurement in "
                            "the finding score; 0 turns the window off."
                        ),
                    },
                    "unknown_criticality_counts_as": {
                        "type": "string",
                        "enum": list(_DECLARED_CRITICALITIES),
                        "description": "Criticality the finding score gives an asset of unknown criticality.",
                    },
                    "unknown_exposure_counts_as": {
                        "type": "string",
                        "enum": list(_UNKNOWN_EXPOSURE_COUNTS_AS),
                        "description": "Exposure an asset of unknown exposure counts as.",
                    },
                    **TENANT_PROP,
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="get_opencrq_financial_profile",
            effects=Effects.READ,
            description=(
                "Get the financial profile of an OpenCRQ risk scope: its answers to "
                "the financial questionnaire (revenue and margin, digital dependency, "
                "data held, regulatory regime, customers and contracts, funds and IP, "
                "extortion, loss history) that OpenCRQ derives the loss estimates of "
                "its risk scenarios from. Each answer is shown with its question name."
            ),
            input_schema={
                "type": "object",
                "properties": {**_organization_prop, **TENANT_PROP},
                "required": ["organization_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="update_opencrq_financial_profile",
            effects=Effects.CHANGES,
            description=(
                "Answer or clear questions of an OpenCRQ risk scope's financial "
                "profile. Questions not named keep their current answer, except that "
                "answering no to records_held_gate, out_of_band_verification_gate or "
                "ransom_payment_posture clears individuals_band, out_of_band_threshold "
                "or ransom_payment_ceiling respectively. Saving makes "
                "OpenCRQ re-derive the loss estimates of every risk scenario of the "
                "scope, so confirm the changes with the user before updating. Read "
                "the profile first with get_opencrq_financial_profile."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **_organization_prop,
                    "answers": {
                        "type": "object",
                        "description": "The answers to set, by question name.",
                        "properties": {
                            q.name: {
                                "type": _PROFILE_ANSWER_TYPES[q.kind],
                                "description": q.label
                                + (f" (one of: {', '.join(q.values)})" if q.values else "")
                                + (" (USD)" if q.kind == "usd" else "")
                                + (" (0 to 100)" if q.kind == "pct" else ""),
                            }
                            for q in _PROFILE_QUESTIONS
                        },
                        "additionalProperties": False,
                    },
                    "clear": {
                        "type": "array",
                        "items": {"type": "string", "enum": [q.name for q in _PROFILE_QUESTIONS]},
                        "description": "Question names whose answer to remove.",
                    },
                    **TENANT_PROP,
                },
                "required": ["organization_id"],
            },
            source=_SOURCE,
        ),
    ]
