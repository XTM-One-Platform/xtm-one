# SPDX-License-Identifier: Apache-2.0

"""Evidence decay and blind spots as signals (CTEM-28, #1161): the evidence health pass.

An opt-in, scheduled pass reads from OpenCRQ, per risk scenario, the evidence
health of its in-scope supporting assets (``riskScenarios.getEvidenceHealth``)
and records each gap as a CTEM signal of the inside lens, recorded by
``system`` (``services/ctem_signals.record_signal``):

- path 9, control or evidence decay (``evidence_expired``): the newest
  evidence is older than ``evidence_health.max_age_days`` (``expired``), only a
  person attests the asset (``attested_only``), or a connector reports it but no
  observation was ever dated (``never_measured``);
- path 12, blind spot or coverage gap (``coverage_gap``): no source reports the
  asset (``no_source``), a machine's version is unknown (``version_unknown``),
  or a connector sync emptied (a run far below the previous one).

A gap never reads as safe: it fires on absence and on time, not only on a
fresh observation. The dedupe key holds the state and the date of the last
evidence, so two identical passes record nothing new and the same gap raises
again once evidence came back and decayed anew. The spine (scope gate, cases)
decides what each signal becomes. No model call, no gate. Design:
``dev-docs/ctem-evidence-health.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PROVIDER = "opencrq"
#: The two event kinds of the pass, by the trigger path each records on.
EVIDENCE_EXPIRED = "evidence_expired"
COVERAGE_GAP = "coverage_gap"
EVENT_PATHS: dict[str, str] = {EVIDENCE_EXPIRED: "control_decay", COVERAGE_GAP: "blind_spot"}
#: OpenCRQ evidence health state -> the event kind it raises; ``current`` raises nothing.
STATE_EVENTS: dict[str, str] = {
    "expired": EVIDENCE_EXPIRED,
    "attested_only": EVIDENCE_EXPIRED,
    "never_measured": EVIDENCE_EXPIRED,
    "no_source": COVERAGE_GAP,
    "version_unknown": COVERAGE_GAP,
}
#: Plain-language reason of each state, written on the signal.
STATE_REASONS: dict[str, str] = {
    "expired": "no evidence within the re-test delay",
    "attested_only": "attested by a person only, never measured by a connector",
    "never_measured": "reported by a connector but never measured",
    "no_source": "no source reports this asset",
    "version_unknown": "the version is unknown",
}
#: Risk scenarios one pass reads at most, and assets per scenario (OpenCRQ caps it at 500).
MAX_SCENARIOS = 50
ASSETS_PER_SCENARIO = 500
#: Recorded gaps (created or refreshed) the scheduled pass commits at once: a cut pass loses one batch at most.
COMMIT_BATCH = 25
#: #5587: the cases one pass may open at most; the new signals past it stay ``new`` for the paced recheck.
MAX_CASES_PER_PASS = 5
#: #5587: the gap states whose missing fact the merged XTM One inventory can hold, by the asset field it reads.
INVENTORY_FIELDS: dict[str, str] = {"version_unknown": "os_version"}


#: ``covered(name, field, OpenCRQ record ids)``: whether the merged inventory holds *field* of a gap's asset.
Cover = Callable[[str, str, Sequence[str]], bool]


class EvidenceReadError(RuntimeError):
    """OpenCRQ could not be read; the pass records nothing."""


@dataclass(frozen=True)
class Gap:
    """One gap the pass records as a signal."""

    event: str
    subject_ref: str
    subject_label: str
    state: str
    reason: str
    dedupe_key: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def trigger_path(self) -> str:
        return EVENT_PATHS[self.event]


class EvidenceReader(Protocol):
    async def scenarios(self) -> list[dict[str, Any]]: ...

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]: ...


def _asset_link(reader: Any, gap: Gap) -> dict[str, str]:
    """``{"link": <the asset's page in OpenCRQ>}`` when the reader can build it, else ``{}``.

    The case row pivots to it (#1357): an OpenCRQ supporting asset has no id route XTM One
    could build alone, its page lives under the tenant.
    """
    ids = gap.evidence.get("opencrq_asset_ids") or []
    build = getattr(reader, "asset_link", None)
    link = build(str(ids[0])) if ids and callable(build) else None
    return {"link": link} if isinstance(link, str) and link else {}


def _iso(value: Any) -> str:
    return str(value or "")[:40]


def _unmarked(row: dict[str, Any]) -> bool:
    """True only when OpenCRQ states the row carries no marking (``markingRefs: []``)."""
    refs = row.get("markingRefs")
    return isinstance(refs, list) and not refs


def gaps_of(scenario: dict[str, Any], health: dict[str, Any]) -> list[Gap]:
    """The gaps of one scenario's evidence health, in OpenCRQ order (a pure function).

    One gap per asset whose state is not ``current``, and one per connector sync
    that emptied. The dedupe key names the asset and its state with the date of
    its last evidence (else ``never``): an unchanged gap keeps its key.

    Fail closed on markings: the owner's credential reads marked rows, and every
    administrator reads the signals, so an asset or a scenario that carries an
    OpenCRQ marking, or whose markings the answer does not state, raises no gap
    naming it. The emptied-sync gaps name no asset and no scenario and are kept.
    """
    sid = str(scenario.get("id") or "")
    sname = str(scenario.get("name") or sid)[:200]
    out: list[Gap] = []
    assets = (health.get("assets") or []) if _unmarked(health) else []
    from app.services.xtm_one_authorship import OPENCRQ, is_xtm_one_authored, opencrq_sources_all_xtm_one

    for asset in assets:
        if not _unmarked(asset):
            continue
        # #4641: an asset only XTM One reports (its own push coming back) raises no gap.
        if is_xtm_one_authored(asset, OPENCRQ) or opencrq_sources_all_xtm_one(asset.get("sources")):
            continue
        state = str(asset.get("state") or "")
        event = STATE_EVENTS.get(state)
        asset_id = str(asset.get("supportingAssetId") or "")
        if event is None or not asset_id:
            continue
        name = str(asset.get("supportingAssetName") or asset.get("supportingAssetDerivedName") or asset_id)[:200]
        last = _iso(asset.get("lastEvidenceAt"))
        reason = STATE_REASONS[state]
        out.append(
            Gap(
                event=event,
                subject_ref=name,
                subject_label=f"{name}: {reason}",
                state=state,
                reason=reason,
                dedupe_key=f"{EVENT_PATHS[event]}:{PROVIDER}:asset:{asset_id}:{state}:{last or 'never'}",
                evidence={
                    "event": event,
                    "state": state,
                    "last_evidence_at": last or None,
                    "opencrq_asset_ids": [asset_id],
                    "risk_scenario_id": sid,
                    "risk_scenario": sname,
                    "impact": asset.get("impact"),
                    "sources": [
                        {"origin": s.get("origin"), "last_seen_at": _iso(s.get("lastSeenAt")) or None}
                        for s in (asset.get("sources") or [])[:10]
                        if isinstance(s, dict)
                    ],
                },
            )
        )
    for source in health.get("sources") or []:
        if not source.get("emptied"):
            continue
        kind = str(source.get("kind") or "")[:100]
        last = _iso(source.get("lastRunAt"))
        reason = (
            f"the {kind} sync emptied: {source.get('latestTotal')} rows after {source.get('previousTotal')}; "
            "its findings are not closed"
        )
        out.append(
            Gap(
                event=COVERAGE_GAP,
                subject_ref=f"{PROVIDER}:{kind}",
                subject_label=reason[:300],
                state="source_emptied",
                reason=reason,
                dedupe_key=f"blind_spot:{PROVIDER}:source:{kind}:{last or 'never'}",
                evidence={
                    "event": COVERAGE_GAP,
                    "state": "source_emptied",
                    "sync_kind": kind,
                    "last_run_at": last or None,
                    "latest_total": source.get("latestTotal"),
                    "previous_total": source.get("previousTotal"),
                },
            )
        )
    return out


async def inventory_cover(db: AsyncSession, organization_id: uuid.UUID) -> Cover:
    """#5587: ``covered(name, field, record_ids)``: whether the merged XTM One asset of a gap holds *field*.

    OpenCRQ reads one source record; the merged inventory holds the same machine from every
    source (an MDM, an EDR), so a version OpenCRQ's record lacks may be known. The asset that holds
    the OpenCRQ record (*record_ids*) is read first (#6497: a rename never loses it), then the name,
    matched as the inventory's identity lookup does (hostname, FQDN, name); a value of any
    source counts. A read failure answers ``False`` for every asset: the gap is kept.
    """
    from sqlalchemy import select

    from app.models.organization_asset import OrganizationAsset
    from app.services.inventory import asset_store

    try:
        index = await asset_store.identifier_index(db, organization_id)
        held: dict[str, set[uuid.UUID]] = {}
        for field_name in set(INVENTORY_FIELDS.values()):
            value = OrganizationAsset.fields[field_name]["value"].astext
            rows = await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id, value.is_not(None), value != ""
                )
            )
            held[field_name] = {row[0] for row in rows.all()}
    except Exception:
        logger.warning("CTEM evidence health: the inventory cover could not be read; gaps kept", exc_info=True)
        return lambda _name, _field, _record_ids: False

    by_record: dict[str, set[uuid.UUID]] = {}
    for asset in index.assets.values():
        for source, external_id in asset.refs:
            if source == PROVIDER:
                by_record.setdefault(external_id, set()).add(asset.id)

    def covered(name: str, field_name: str, record_ids: Sequence[str]) -> bool:
        ids = held.get(field_name) or set()
        if not ids:
            return False
        if any(by_record.get(record_id, set()) & ids for record_id in record_ids):
            return True
        if not str(name or "").strip():
            return False
        _kind, found = index.match(name)
        return any(a.id in ids for a in found)

    return covered


def _covered_gap(gap: Gap, covered: Cover | None) -> bool:
    """#5587: whether the merged inventory holds the fact *gap* says is missing."""
    field_name = INVENTORY_FIELDS.get(gap.state)
    if not covered or not field_name or gap.event != COVERAGE_GAP:
        return False
    return covered(gap.subject_ref, field_name, [str(i) for i in gap.evidence.get("opencrq_asset_ids") or ()])


def _clock() -> float:
    return time.monotonic()


def _past(deadline: float | None) -> bool:
    return deadline is not None and _clock() >= deadline


def _mark(dedupe_key: str) -> str:
    """A short, stable mark of a gap's dedupe key: what a cursor keeps of the gaps a cut run already handled."""
    return hashlib.sha256(dedupe_key.encode()).hexdigest()[:16]


def _resumed_from(
    resume: Any, organization_id: uuid.UUID, max_age_days: int, scenario_ids: list[str]
) -> dict[str, Any] | None:
    """#4056: the cursor *resume* as typed values, or ``None`` when absent, unreadable or for other inputs.

    A cursor is valid only for the same organization, re-test delay and list of scenarios:
    otherwise the gaps already handled were read on other inputs than the rest, so the pass
    starts again from the first scenario.
    """
    if not isinstance(resume, dict) or resume.get("organization_id") != str(organization_id):
        return None
    if resume.get("max_age_days") != max_age_days or resume.get("scenario_ids") != scenario_ids:
        return None
    try:
        return {
            "at": datetime.fromisoformat(str(resume["at"])),
            "scenario": int(resume["scenario"]),
            "offset": int(resume["offset"]),
            "seen": {str(m) for m in resume.get("seen") or ()},
            "measured": {str(m) for m in resume.get("measured") or ()},
            "unmeasured": {str(m) for m in resume.get("unmeasured") or ()},
            "covered": {str(m) for m in resume.get("covered") or ()},
            "version_read": {str(m) for m in resume.get("version_read") or ()},
            "version_missing": {str(m) for m in resume.get("version_missing") or ()},
            "counts": {str(k): int(v) for k, v in (resume.get("counts") or {}).items()},
            "by_state": {str(k): int(v) for k, v in (resume.get("by_state") or {}).items()},
            "resumed": int(resume.get("resumed", 0)),
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


async def run_pass(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    reader: EvidenceReader,
    max_age_days: int,
    now: datetime | None = None,
    checkpoint: Callable[[Any], Awaitable[None]] | None = None,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
    keep_cursor: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    covered: Cover | None = None,
) -> dict[str, Any]:
    """Read every scenario's evidence health and record each gap; the caller commits.

    #5587: a gap whose missing fact the merged XTM One inventory holds (*covered*, read from the
    inventory when not given) is not recorded, and its open member closes; a pass opens at most
    :data:`MAX_CASES_PER_PASS` cases, the new signals past it waiting for the paced recheck.

    Answers the counts, the case events to publish once committed, ``complete`` and,
    for a cut pass, the ``cursor`` to resume from. A gap or a source sync seen in
    several scenarios is recorded once.

    *checkpoint*, when given, is awaited with the case events of every
    :data:`COMMIT_BATCH` recorded gaps, created or refreshed (then cleared): the
    scheduled pass commits and publishes there, then *keep_cursor* is awaited with
    the position reached, so a pass cut past its budget keeps what it recorded.

    #4056: with *deadline* (``time.monotonic()``), the pass stops between two
    scenarios or two gaps once the deadline is past and answers ``complete: False``
    with its cursor (the scenario index, the gap offset in it, the gaps handled,
    the counts so far); *resume*, a cursor a cut pass kept, makes the next one go
    on from there with the same ``at`` and counts. Without a deadline the pass
    reads every scenario.
    """
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_signal_sources import excluded_sources, is_excluded

    scenarios = (await reader.scenarios())[:MAX_SCENARIOS]
    scenario_ids = [str(s.get("id") or "") for s in scenarios]
    started = _resumed_from(resume, organization_id, max_age_days, scenario_ids)
    at = started["at"] if started else (now or datetime.now(UTC))
    counts: dict[str, int] = started["counts"] if started else {"recorded": 0, "new": 0}
    counts["scenarios"] = len(scenarios)
    # The gaps by OpenCRQ state (never_measured, attested_only, expired, ...), new or already
    # recorded: what a read of the last outcome counts per bucket (#3042).
    by_state: dict[str, int] = started["by_state"] if started else {}
    seen: set[str] = started["seen"] if started else set()
    # #3202: the assets OpenCRQ read with a first measurement booked, and those still never measured.
    measured: set[str] = started["measured"] if started else set()
    unmeasured: set[str] = started["unmeasured"] if started else set()
    # #5587: the devices found covered by the inventory; kept in the cursor so a cut pass closes them on resume.
    covered_ids: set[str] = started["covered"] if started else set()
    # #6497: the assets OpenCRQ reads ``current`` (a machine's version is known) and those it reads without one.
    version_read: set[str] = started["version_read"] if started else set()
    version_missing: set[str] = started["version_missing"] if started else set()
    resumed = started["resumed"] + 1 if started else 0
    first_scenario, first_offset = (started["scenario"], started["offset"]) if started else (0, 0)

    def _cursor(index: int, offset: int) -> dict[str, Any]:
        return {
            "organization_id": str(organization_id),
            "at": at.isoformat(),
            "max_age_days": max_age_days,
            "scenario_ids": scenario_ids,
            "scenario": index,
            "offset": offset,
            "seen": sorted(seen),
            "measured": sorted(measured),
            "unmeasured": sorted(unmeasured),
            "covered": sorted(covered_ids),
            "version_read": sorted(version_read),
            "version_missing": sorted(version_missing),
            "counts": dict(counts),
            "by_state": dict(by_state),
            "resumed": resumed,
        }

    # A path an administrator took the pass off (#1445) records nothing from it.
    excluded = await excluded_sources(db, organization_id)
    if covered is None:
        covered = await inventory_cover(db, organization_id)
    opened = counts.get("cases_opened", 0)
    pending = ctem_case_loop.PendingEvents()
    batch = 0
    # The deadline is checked only once this call handled a gap or a whole scenario: every call moves the cursor.
    progressed = False
    for index in range(first_scenario, len(scenarios)):
        if not scenario_ids[index]:
            continue
        offset_from = first_offset if index == first_scenario else 0
        if progressed and offset_from == 0 and _past(deadline):
            return _cut(counts, by_state, pending, resumed, _cursor(index, 0))
        health = await reader.evidence_health(scenario_ids[index], max_age_days)
        seen_assets, never = measured_assets(health)
        measured |= seen_assets
        unmeasured |= never
        version_read |= _assets_in(health, "current")
        version_missing |= _assets_in(health, "version_unknown")
        gaps = gaps_of(scenarios[index], health)
        for offset in range(offset_from, len(gaps)):
            if progressed and _past(deadline):
                return _cut(counts, by_state, pending, resumed, _cursor(index, offset))
            progressed = True
            gap = gaps[offset]
            mark = _mark(gap.dedupe_key)
            if mark in seen:
                continue
            seen.add(mark)
            if is_excluded(excluded, gap.trigger_path, PROVIDER, "pass"):
                counts["excluded"] = counts.get("excluded", 0) + 1
                continue
            if _covered_gap(gap, covered):
                # #5587: another inventory source holds what OpenCRQ's record lacks: no blind spot.
                counts["covered"] = counts.get("covered", 0) + 1
                covered_ids.update(str(i) for i in gap.evidence.get("opencrq_asset_ids") or ())
                continue
            signal, created = await ctem_signals.record_signal(
                db,
                organization_id=organization_id,
                signal=ctem_signals.SignalInput(
                    trigger_path=gap.trigger_path,
                    source_provider=PROVIDER,
                    subject_kind="asset",
                    subject_ref=gap.subject_ref,
                    lens="inside",
                    subject_label=gap.subject_label,
                    observed_at=at,
                    evidence={
                        **gap.evidence,
                        "reason": gap.reason,
                        **_asset_link(reader, gap),
                        # #2436: the source that recorded it, counted apart on the signal sources view.
                        ctem_signals.SOURCE_KEY_EVIDENCE: f"{PROVIDER}:pass",
                    },
                    dedupe_key=gap.dedupe_key,
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
                now=at,
            )
            counts["recorded"] += 1
            by_state[gap.state] = by_state.get(gap.state, 0) + 1
            if created:
                counts["new"] += 1
                counts[gap.event] = counts.get(gap.event, 0) + 1
                if opened >= MAX_CASES_PER_PASS:
                    # #5587: past the pass's case budget the signal stays new; the paced recheck gates it.
                    counts["deferred"] = counts.get("deferred", 0) + 1
                    events = None
                else:
                    events = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
                if events:
                    opened += sum(1 for item in events.items if item[0] == ctem_case_loop.CASE_OPENED)
                    counts["cases_opened"] = opened
                    pending.items.extend(events.items)
                    pending.verticals |= events.verticals
                    pending.frames.extend(events.frames)
            # Hand the loop back between signals: a pass of hundreds of gaps never holds it in one go.
            await asyncio.sleep(0)
            # #4056: a batch counts every recorded gap, created or refreshed, so a cut pass keeps its progress.
            batch += 1
            if checkpoint is not None and batch >= COMMIT_BATCH:
                await checkpoint(pending)
                pending, batch = ctem_case_loop.PendingEvents(), 0
                if keep_cursor is not None:
                    await keep_cursor(_cursor(index, offset + 1))
        progressed = True
    # #3202: an asset measured for the first time leaves its first-measurement case; the last one resolves it.
    first = await ctem_case_loop.close_first_measured(
        db,
        organization_id=organization_id,
        measured_asset_ids=measured - unmeasured,
        provider=PROVIDER,
        events=pending,
        now=at,
    )
    if first:
        counts["first_measured"] = first
    # #5587: a device the inventory now covers leaves its coverage case; the last one resolves it.
    covered_closed = await ctem_case_loop.close_covered(
        db, organization_id=organization_id, covered_asset_ids=covered_ids, provider=PROVIDER, events=pending, now=at
    )
    if covered_closed:
        counts["covered_closed"] = covered_closed
    # #6497: a device whose version OpenCRQ now reads itself (XTM One's push, a connector) leaves the case too.
    read_closed = await ctem_case_loop.close_covered(
        db,
        organization_id=organization_id,
        covered_asset_ids=version_read - version_missing - covered_ids,
        provider=PROVIDER,
        reason=ctem_case_loop.VERSION_READ_BY_SOURCE,
        events=pending,
        now=at,
    )
    if read_closed:
        counts["version_read_closed"] = read_closed
    # #6497: one open member per device, and the title counts the devices, on the cases already open too.
    replaced = await ctem_case_loop.settle_coverage_members(
        db, organization_id=organization_id, provider=PROVIDER, events=pending, now=at
    )
    if replaced:
        counts["replaced"] = replaced
    return {"counts": counts, "by_state": by_state, "pending": pending, "complete": True, "resumed": resumed}


def _cut(
    counts: dict[str, int], by_state: dict[str, int], pending: Any, resumed: int, cursor: dict[str, Any]
) -> dict[str, Any]:
    """#4056: the answer of a pass stopped at its deadline: what it reached and where the next one goes on."""
    return {
        "counts": counts,
        "by_state": by_state,
        "pending": pending,
        "complete": False,
        "resumed": resumed,
        "cursor": cursor,
    }


def measured_assets(health: dict[str, Any]) -> tuple[set[str], set[str]]:
    """``(measured, never_measured)``: the supporting asset ids of one evidence health answer (pure, #3202).

    Measured: a state other than ``never_measured`` (OpenCRQ booked a measurement, current or
    not). Only ids are read, never a name, so a marked row closes a member without being named.
    """
    measured: set[str] = set()
    never: set[str] = set()
    for asset in health.get("assets") or ():
        if not isinstance(asset, dict):
            continue
        asset_id = str(asset.get("supportingAssetId") or "")
        state = str(asset.get("state") or "")
        if not asset_id or not state:
            continue
        (never if state == "never_measured" else measured).add(asset_id)
    return measured, never


def _assets_in(health: dict[str, Any], state: str) -> set[str]:
    """The supporting asset ids of one evidence health answer in *state* (pure); only ids are read, never a name."""
    return {
        str(asset["supportingAssetId"])
        for asset in health.get("assets") or ()
        if isinstance(asset, dict) and asset.get("state") == state and asset.get("supportingAssetId")
    }


# ── the OpenCRQ reader ──────────────────────────────────────────────────


class OpenCrqEvidenceReader:
    """The evidence health of each risk scenario, read through OpenCRQ's tRPC API."""

    def __init__(self, base_url: str, headers: dict[str, str], tenant: str):
        self._base_url = base_url
        self._headers = headers
        self._tenant = tenant

    @staticmethod
    def _answered(answer: tuple[Any, str | None]) -> Any:
        data, err = answer
        if err:
            raise EvidenceReadError(err.splitlines()[0][:300])
        return data

    async def scenarios(self) -> list[dict[str, Any]]:
        from app.integrations.providers.opencrq import risk_scenarios

        data = self._answered(await risk_scenarios.overview(self._base_url, self._headers, self._tenant))
        return [s for s in data or [] if isinstance(s, dict)]

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]:
        from app.integrations.providers.opencrq import risk_scenarios

        data = self._answered(
            await risk_scenarios.evidence_health(
                self._base_url,
                self._headers,
                self._tenant,
                scenario_id,
                max_age_days=max_age_days,
                limit=ASSETS_PER_SCENARIO,
            )
        )
        return data if isinstance(data, dict) else {}

    def asset_link(self, asset_id: str) -> str | None:
        """The supporting asset's overview page in OpenCRQ, or None when an id is not a plain path segment."""
        from app.integrations.providers.opencrq._common import _plain_segments

        if not self._base_url or not _plain_segments(self._tenant, asset_id):
            return None
        return f"{self._base_url.rstrip('/')}/{self._tenant}/assets/{asset_id}/overview"


async def reader_for(db: AsyncSession, profile: Any) -> OpenCrqEvidenceReader | str:
    """The reader of the declared OpenCRQ integration, or the reason there is none.

    The pass reads as ``evidence_health.run_as_user_id`` when an administrator
    picked one (#2739): that user's OpenCRQ connection, markings and rights,
    checked first by ``module_run_as.integration_refusal``; a user who cannot
    use the integration is the reason, never another user picked instead.
    Unset, the credential is the integration owner's, as before.
    """
    from app.integrations.providers.opencrq._common import _headers, _resolve_tenant
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    settings = getattr(profile, "evidence_health", None)
    integration_id = (getattr(settings, "integration", "") or "").strip()
    if not integration_id:
        return "no OpenCRQ integration is declared for the evidence health pass"
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return f"the evidence health integration {integration_id!r} is not an integration id"
    if integration is None:
        return "the declared evidence health integration no longer exists"
    if integration.provider != PROVIDER:
        return f"{integration.provider} is not an OpenCRQ integration"
    run_as = (getattr(settings, "run_as_user_id", None) or "").strip()
    if run_as:
        refusal = await run_as_refusal(db, settings, str(integration.id))
        if refusal:
            return refusal
        acting = run_as
    else:
        acting = str(integration.user_id) if integration.user_id else ""
    token = await _get_token(db, integration_id, PROVIDER, user_id=acting or None, integ=integration)
    base_url, sep, api_token = str(token or "").partition("||")
    base_url = base_url.strip().rstrip("/")
    if not sep or not base_url or not api_token.strip():
        return "no OpenCRQ credential could be resolved for the evidence health integration"
    headers = _headers(api_token.strip())
    tenant, err = await _resolve_tenant(base_url, headers, "")
    if err or not tenant:
        return f"OpenCRQ tenant not resolved: {err or 'no tenant'}"
    return OpenCrqEvidenceReader(base_url, headers, tenant)


# ── which integration the pass reads (#1344) ───────────────────────────

#: The states of the pass for one platform: it runs on an integration, an
#: OpenCRQ integration is connected but the pass is off or has none it can pick,
#: or no OpenCRQ integration is connected.
PASS_ON, PASS_OFF, PASS_NONE = "on", "off", "none"


def resolve_pass(settings: Any, connected: Any) -> tuple[str, str]:
    """``(state, integration id)`` of the pass for the connected OpenCRQ integration ids *connected*.

    One rule for the signal sources badge (``ctem_signal_sources.bound_sources``)
    and the tick (:func:`scheduled_pass`), so the badge never reads Connected
    when the pass would skip:

    - no OpenCRQ integration connected: ``none``;
    - turned off by an administrator (``enabled`` false with an integration
      declared): ``off``;
    - an integration declared: ``on`` when it is connected, else ``off``
      (never another one picked silently);
    - none declared and ``enabled`` unset (or the legacy stored default, false
      with none declared): ``on`` on the single connected integration, ``off``
      when several are connected and none is declared.
    """
    ids = sorted({str(i) for i in connected or () if i})
    if not ids:
        return PASS_NONE, ""
    declared = (getattr(settings, "integration", "") or "").strip()
    if getattr(settings, "enabled", None) is False and declared:
        return PASS_OFF, ""
    if declared:
        return (PASS_ON, declared) if declared in ids else (PASS_OFF, "")
    return (PASS_ON, ids[0]) if len(ids) == 1 else (PASS_OFF, "")


async def run_as_refusal(db: AsyncSession, settings: Any, integration_id: str) -> str | None:
    """Why the picked run-as user cannot read *integration_id*, or ``None`` (none picked, or it can; #2739)."""
    from app.services import module_run_as

    run_as = (getattr(settings, "run_as_user_id", None) or "").strip()
    if not run_as or not integration_id:
        return None
    return await module_run_as.integration_refusal(db, run_as, integration_id)


async def connected_integration_ids(db: AsyncSession) -> list[str]:
    """The ids of the connected OpenCRQ integrations of the platform (the pass is organization-wide)."""
    from sqlalchemy import select

    from app.models.integration import Integration

    rows = (
        await db.execute(
            select(Integration.id).where(Integration.provider == PROVIDER, Integration.status == "connected")
        )
    ).scalars()
    return [str(i) for i in rows]


# ── the schedule ────────────────────────────────────────────────────────


_CADENCE_SLOT_KEY = "ctem:evidence-health:pass"
#: The last pass's outcome, kept for the reads (``last_outcome``), as the inventory evaluation keeps its own.
_LAST_KEY = "ctem:evidence-health:last"
_LAST_SECONDS = 30 * 24 * 3600
#: #4056: where a pass cut by its deadline stops (scenario index, gap offset, gaps handled, counts so far).
_CURSOR_KEY = "ctem:evidence-health:cursor"
#: A cursor older than this is dropped (the pass starts again from the first scenario).
_CURSOR_SECONDS = 2 * 24 * 3600


async def _load_cursor() -> dict[str, Any] | None:
    """The cursor a pass cut by its deadline kept, or ``None``."""
    try:
        import json

        from app.core.redis import redis_client

        raw = await (await redis_client()).get(_CURSOR_KEY)
        value = json.loads(raw) if raw else None
    except Exception:  # no Redis or an unreadable cursor: the pass starts from the first scenario
        return None
    return value if isinstance(value, dict) else None


async def _save_cursor(cursor: dict[str, Any]) -> None:
    try:
        import json

        from app.core.redis import redis_client

        await (await redis_client()).set(_CURSOR_KEY, json.dumps(cursor), ex=_CURSOR_SECONDS)
    except Exception:
        logger.debug("CTEM evidence health cursor not kept: Redis unavailable")


async def _clear_cursor() -> None:
    try:
        from app.core.redis import redis_client

        await (await redis_client()).delete(_CURSOR_KEY)
    except Exception:
        logger.debug("CTEM evidence health cursor not cleared: Redis unavailable")


async def _keep(outcome: dict[str, Any]) -> None:
    try:
        import json

        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_LAST_KEY, json.dumps(outcome, default=str), ex=_LAST_SECONDS)
    except Exception:  # no Redis: the read says the pass has no kept outcome
        logger.debug("CTEM evidence health outcome not kept: Redis unavailable")


async def last_outcome() -> dict[str, Any] | None:
    """The last pass's outcome (``at``, ``recorded``, ``new``, ``by_state``, or ``skipped``), or ``None``."""
    try:
        import json

        from app.core.redis import redis_client

        raw = await (await redis_client()).get(_LAST_KEY)
        value = json.loads(raw) if raw else None
    except Exception:
        return None
    return value if isinstance(value, dict) else None


async def pass_due(cadence_hours: int) -> bool:
    """Take the pass slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_CADENCE_SLOT_KEY, "1", nx=True, ex=max(1, cadence_hours) * 3600))
    except Exception:  # no Redis: the pass runs; it is idempotent (signals dedupe on their key)
        return True


async def release_pass_slot() -> None:
    """Give the slot back after a pass that did not complete, so the next tick retries it."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(_CADENCE_SLOT_KEY)
    except Exception:  # no Redis: there is no slot to give back
        logger.debug("CTEM evidence health pass slot not released: Redis unavailable")


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The tick's pass on the primary organization; ``None`` when off (:func:`resolve_pass`).

    #4056: *deadline* (``time.monotonic()``) is the background pass budget: the pass stops there,
    keeps its cursor and gives the slot back, and the next tick goes on from the cursor.

    A declared integration is read as declared (:func:`reader_for` checks it);
    with none declared, the connected OpenCRQ integrations decide. The run's start, end,
    duration, settings and state are kept by ``ctem_pass_runs.track`` (#3059).
    """
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    row = await org_context.current_version(db, primary.id)
    profile = await org_context.settings_profile(db, row)
    settings = profile.evidence_health
    declared = (settings.integration or "").strip()
    if settings.enabled is False and declared:
        return None
    if not declared:
        state, picked = resolve_pass(settings, await connected_integration_ids(db))
        if state != PASS_ON:
            return None
        settings = settings.model_copy(update={"integration": picked})
        profile = profile.model_copy(update={"evidence_health": settings})
    if not await pass_due(settings.cadence_hours):
        return None
    from app.services import ctem_pass_runs

    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "evidence_health",
        ctem_pass_runs.evidence_health_settings(settings),
        _run_due_pass(db, primary.id, profile, settings, deadline=deadline),
    )


async def _run_due_pass(
    db: AsyncSession, organization_id: uuid.UUID, profile: Any, settings: Any, *, deadline: float | None = None
) -> dict[str, Any]:
    """The pass once its slot is taken: read, record, commit, keep the outcome (:func:`scheduled_pass`).

    #4056: the cadence slot stays taken only once the pass reached its last scenario. A pass stopped
    at its *deadline*, skipped, failed, or cancelled past its budget (``asyncio.CancelledError`` is a
    ``BaseException``) gives the slot back, so the next tick goes on from the kept cursor (every
    committed batch moves it) instead of redoing every gap or waiting a whole cadence. Without a
    deadline (the purge resync, ``run_ctem_pass``) the pass starts from the first scenario.
    """
    from app.services import ctem_case_loop

    completed = False
    try:
        reader = await reader_for(db, profile)
        if isinstance(reader, str):
            logger.info("CTEM evidence health pass skipped: %s", reader)
            await _keep({"at": datetime.now(UTC).isoformat(), "recorded": 0, "skipped": reader})
            return {"skipped": reader}

        async def _checkpoint(pending: Any) -> None:
            # A batch is committed and its case events raised at once (see run_pass).
            await db.commit()
            await ctem_case_loop.publish_pending(pending)

        resume = await _load_cursor() if deadline is not None else None
        try:
            result = await run_pass(
                db,
                organization_id=organization_id,
                reader=reader,
                max_age_days=settings.max_age_days,
                checkpoint=_checkpoint,
                deadline=deadline,
                resume=resume,
                keep_cursor=_save_cursor if deadline is not None else None,
            )
        except EvidenceReadError as exc:
            await db.rollback()
            logger.warning("CTEM evidence health pass: OpenCRQ read failed: %s", exc)
            await _keep({"at": datetime.now(UTC).isoformat(), "recorded": 0, "skipped": str(exc)})
            return {"skipped": str(exc)}
        await db.commit()
        completed = bool(result.get("complete", True))
    finally:
        # The slot is kept only by a pass that reached its end: a cut, skipped or failed
        # pass (the deadline, no credential yet, an OpenCRQ error) goes on next tick.
        if not completed:
            await release_pass_slot()
    await ctem_case_loop.publish_pending(result["pending"])
    counts: dict[str, Any] = result["counts"]
    kept = {
        "at": datetime.now(UTC).isoformat(),
        **counts,
        "by_state": result.get("by_state") or {},
        "complete": completed,
        "resumed": result.get("resumed", 0),
    }
    if not completed:
        # #4056: stopped at the deadline; the cursor stays for the next tick and the kept outcome says
        # what was reached so far (``complete: false``, the counts of the cut passes summed).
        await _save_cursor(result["cursor"])
        await _keep(kept)
        return {**counts, "complete": False, "resumed": kept["resumed"], "deferred": True}
    await _clear_cursor()
    await _keep(kept)
    return counts
