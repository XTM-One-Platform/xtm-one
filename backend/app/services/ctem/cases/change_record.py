# SPDX-License-Identifier: Apache-2.0

"""Recording an applied change, a treatment plan or a risk on a case."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services import ctem_case_status as case_status
from app.services import ctem_cases as rules
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: How an applied change was carried out (#2061): the ``kind`` of an ``applied_change`` event.
APPLIED_CHANGE_KINDS: tuple[str, ...] = ("ioc_prevention", "detection_rule", "configuration", "control_restored")


def record_applied_change(
    db: AsyncSession,
    case: CtemCase,
    change: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    gated: bool = False,
) -> CtemCase:
    """Write a change applied through a bound integration under ``ctem.production_change`` (#2061).

    *change* is ``{integration, kind, pushed, ids, rollback}``: the integration that
    carried it, one of :data:`APPLIED_CHANGE_KINDS`, what was pushed (the indicators
    with their prevention action, scope and expiry; the rule; the setting), the ids
    the integration returned and how to revert it. The ids are required (#2843): a
    change drafted but never pushed has none, and is a proposal the coordinator
    outputs as ``proposed_change``, never written here. One ``applied_change`` event:
    ``from`` the integration, ``to`` the kind, ``reason`` what was pushed,
    ``evidence`` ``{ids, rollback}`` as JSON. The rollback is required: a change
    nobody can revert is refused. An open case moves to ``remediating``, unless it
    waits on an open gate (*gated*, #5115: the event is written, the case stays). The
    gate itself is written by :func:`record_gate`. The caller commits.
    #6043: the ATT&CK techniques it covers (``technique``, else the ids written in ``pushed``) and its
    ``asset`` scope join the evidence, so a detection gap of the same technique is recognised as covered.
    """
    import json

    from app.services.ctem.cases.case_facts import techniques_in
    from app.services.ctem.cases.detection_platform import detection_platform

    if not isinstance(change, dict):
        raise rules.CaseRuleError("applied_change must be an object with integration, kind, pushed and rollback")
    integration = str(change.get("integration") or "").strip()[:300]
    kind = str(change.get("kind") or "").strip()
    pushed = str(change.get("pushed") or "").strip()[:4000]
    rollback = str(change.get("rollback") or "").strip()[:2000]
    if kind not in APPLIED_CHANGE_KINDS:
        raise rules.CaseRuleError(f"applied_change.kind must be one of {', '.join(APPLIED_CHANGE_KINDS)}")
    if not integration or not pushed or not rollback:
        raise rules.CaseRuleError("applied_change needs the integration, what was pushed and the rollback")
    raw_ids = change.get("ids") or []
    if not isinstance(raw_ids, list):
        raise rules.CaseRuleError("applied_change.ids must be the list of ids the integration returned")
    ids = [str(i).strip()[:200] for i in raw_ids if str(i).strip()][:200]
    if not ids:
        raise rules.CaseRuleError(
            "an applied change needs the ids the integration returned; a change not pushed is a proposal"
        )
    at = now or datetime.now(UTC)
    detail: dict[str, Any] = {"ids": ids, "rollback": rollback}
    # #6381: one key per platform, whatever words the run wrote it in; the text stays the event's ``from``.
    platform = detection_platform(integration)
    if platform:
        detail["platform"] = platform
    techniques = techniques_in(change.get("technique")) or techniques_in(pushed)
    if techniques:
        detail["techniques"] = techniques
    asset = str(change.get("asset") or "").strip()[:120]
    if asset:
        detail["asset"] = asset
    # #6381: the ids this change replaced on its platform (removed there): no longer deployed coverage.
    raw_replaces = change.get("replaces") or []
    if not isinstance(raw_replaces, list):
        raise rules.CaseRuleError("applied_change.replaces must be the list of rule ids this change replaced")
    replaces = [str(i).strip()[:200] for i in raw_replaces if str(i).strip() and str(i).strip() not in ids][:200]
    if replaces:
        detail["replaces"] = replaces
    # #6475: the answered decision whose run applied it, so no second run applies that answer.
    from app.services.work_item_run import current_run_item

    decision = current_run_item()
    if decision:
        detail["decision_item_id"] = decision
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "applied_change",
            at,
            from_value=integration,
            to_value=kind,
            reason=pushed,
            evidence=json.dumps(detail),
        )
    )
    moved = case_status.after_applied_change(case, at, actor=actor, evidence=f"{kind} via {integration}", gated=gated)
    if moved is not None:
        db.add(moved)
    return case


#: An OpenCRQ treatment plan page: ``https://host/<tenant>/treatment-plans/<uuid>`` (CTEM-18-UI, #1068).
_PLAN_URL = re.compile(r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/treatment-plans/([0-9a-fA-F-]{36})$")


def record_treatment_plan(
    db: AsyncSession,
    case: CtemCase,
    plan: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
    gated: bool = False,
) -> CtemCase:
    """Attach the OpenCRQ treatment plan a remediation decision created to the case (CTEM-18-UI, #1068).

    *plan* is ``{id, name, url}`` as ``create_opencrq_treatment_plan`` answered it:
    the id a UUID, the url the plan's OpenCRQ page for that id. One
    ``treatment_plan`` event: ``to`` the plan id, ``reason`` the name,
    ``evidence`` the url; the view serves the name and the url only to a viewer
    who reads OpenCRQ. *previous* is the plan already attached (the newest
    event): the same plan again writes nothing. A new plan moves an open case to
    ``remediating`` (#1503), unless it waits on an open gate (*gated*, #5115). The caller commits.
    """
    if not isinstance(plan, dict):
        raise rules.CaseRuleError("treatment_plan must be an object with id, name and url")
    plan_id = str(plan.get("id") or "").strip().lower()
    try:
        uuid.UUID(plan_id)
    except ValueError:
        raise rules.CaseRuleError("treatment_plan.id must be the OpenCRQ plan UUID") from None
    url = str(plan.get("url") or "").strip()
    match = _PLAN_URL.match(url) if url else None
    if url and (match is None or match.group(1).lower() != plan_id):
        raise rules.CaseRuleError("treatment_plan.url must be the OpenCRQ page of that plan (its treatment-plans page)")
    name = str(plan.get("name") or "").strip()[:300]
    if (
        previous
        and previous.get("id") == plan_id
        and previous.get("name") == (name or None)
        and previous.get("url") == (url or None)
    ):
        return case
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "treatment_plan",
            now or datetime.now(UTC),
            from_value=(previous or {}).get("id"),
            to_value=plan_id,
            reason=name or None,
            evidence=url or None,
        )
    )
    moved = case_status.after_remediation_plan(
        case, now or datetime.now(UTC), actor=actor, evidence=url or plan_id, gated=gated
    )
    if moved is not None:
        db.add(moved)
    return case


#: The stages a case's risk figures are recorded at (#3068): priced (before any treatment), planned (the
#: treatment plan's simulated move), repriced (the scenario re-priced after the passing re-test).
RISK_STAGES: tuple[str, ...] = ("priced", "planned", "repriced")


_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


def _amount(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise rules.CaseRuleError(f"risk.{name} must be a number of at least 0")
    return float(value)


def record_risk(
    db: AsyncSession,
    case: CtemCase,
    risk: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Record the case's expected loss as risk quantification read it (#3068).

    *risk* is ``{stage, scenario_id, currency, expected_loss_before, expected_loss_after, sources,
    scenario_url, plan_id}``: the figures in the currency they were read in (ISO 4217, never a
    relabel), each figure given naming its source (the scenario run, the what-if or the plan) in
    ``sources``, as a remediation option's figures (#2935). One ``risk`` event: ``to`` the stage,
    ``from`` the scenario id, ``evidence`` the record as JSON. The view serves it, with the loss
    avoided, only to a viewer who reads the risk product. The caller commits.
    """
    if not isinstance(risk, dict):
        raise rules.CaseRuleError("risk must be an object with stage, scenario_id, currency and the figures")
    stage = str(risk.get("stage") or "").strip()
    if stage not in RISK_STAGES:
        raise rules.CaseRuleError(f"risk.stage must be one of {', '.join(RISK_STAGES)}")
    scenario = str(risk.get("scenario_id") or "").strip()[:200]
    if not scenario:
        raise rules.CaseRuleError("risk.scenario_id must name the risk scenario the figures were read from")
    currency = str(risk.get("currency") or "").strip().upper()
    if not _CURRENCY_CODE.match(currency):
        raise rules.CaseRuleError("risk.currency must be the ISO 4217 code the figures were read in (e.g. USD)")
    before = _amount(risk.get("expected_loss_before"), "expected_loss_before")
    after = _amount(risk.get("expected_loss_after"), "expected_loss_after")
    if before is None and after is None:
        raise rules.CaseRuleError("risk needs expected_loss_before or expected_loss_after")
    raw_sources = risk.get("sources")
    sources: dict[str, Any] = raw_sources if isinstance(raw_sources, dict) else {}
    for name, value in (("expected_loss_before", before), ("expected_loss_after", after)):
        if value is not None and not str(sources.get(name) or "").strip():
            raise rules.CaseRuleError(
                f"risk.{name} has no source: name the scenario run, what-if or plan it was read from in risk.sources"
            )
    record = {
        "stage": stage,
        "scenario_id": scenario,
        "scenario_url": str(risk.get("scenario_url") or "").strip()[:500] or None,
        "plan_id": str(risk.get("plan_id") or "").strip()[:200] or None,
        "currency": currency,
        "expected_loss_before": before,
        "expected_loss_after": after,
        "sources": {
            k: str(v)[:300] for k, v in sources.items() if k in ("expected_loss_before", "expected_loss_after") and v
        },
    }
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "risk",
            now or datetime.now(UTC),
            from_value=scenario,
            to_value=stage,
            evidence=json.dumps(record, sort_keys=True),
        )
    )
    return case
