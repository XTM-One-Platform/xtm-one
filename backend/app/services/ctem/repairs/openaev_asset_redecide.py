# SPDX-License-Identifier: Apache-2.0

"""Decide again the stored OpenAEV ``asset_created`` signals under the exposure rule (#4307).

Before #4307 every asset OpenAEV created became a ``surface_drift`` signal, labelled with
OpenAEV's line (``[asset] <name> created``), whatever the asset was: a CI workflow, a laptop an
agent enrolled, a container image. The listener now records drift only for an exposed,
network-reachable asset (:func:`app.integrations.providers.openaev.deliveries.asset_exposure`).

:func:`redecide` walks the stored ones (oldest id first, a page and a time budget, a cursor to
continue), reads each asset again in OpenAEV with the integration owner's credential
(:func:`app.services.ctem.cases.openaev_events.read_asset_facts`), and decides it with the same rule:

- exposed: the signal is relabelled from what was observed (host, addresses, source, date), its
  exposure facts added to the evidence, OpenAEV's line kept as ``openaev_message``;
- not exposed and holding no case: ``discarded`` with the reason code ``not_surface_drift`` and
  re-keyed (``:rescoped:<ts>``), so a later exposure of the same asset records a new signal;
- not exposed and holding a case: the evidence is flagged ``not_surface_drift``; the case is never
  closed here. The case re-scope (``POST /ctem-cases/rescope``, #4181) then decides it
  (``ctem_case_rescope._decide_drift_asset``), so a case another member holds stays open;
- an asset OpenAEV did not answer (unreachable, no credential, deleted since) holds as it is:
  never a decision on missing evidence.

``dry_run`` (the default) reads OpenAEV and writes nothing. The caller commits.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The reason code written on a withdrawn signal.
REASON_CODE = "not_surface_drift"
#: Signals one call reads at most, oldest id first; ``next_cursor`` continues.
PAGE = 200
#: The seconds one call spends before it answers what it counted and the next cursor.
DEADLINE_SECONDS = 60.0
#: Signal ids one answer lists per list, the rest counted.
ID_CAP = 200
#: Labels one answer shows, before and after.
SAMPLE = 20

Reader = Callable[[str, str], Awaitable[dict[str, Any] | None]]


async def _read(integration_id: str, asset_id: str) -> dict[str, Any] | None:
    from app.services.ctem.cases.openaev_events import read_asset_facts

    return await read_asset_facts(integration_id, asset_id)


def decide(signal: Any, facts: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None, str]:
    """``(outcome, exposure, label)`` of one stored signal and its asset read again (pure).

    *outcome* is ``unread``, ``exposed`` or ``not_surface``; *label* is the label to write
    (``""`` when the stored one stays).
    """
    from app.integrations.providers.openaev.deliveries import asset_drift_label, asset_exposure

    if not facts:
        return "unread", None, ""
    meta = {**facts, "resource_id": str(signal.source_external_id or "")}
    exposure = asset_exposure(meta)
    if exposure is None:
        return "not_surface", None, ""
    return "exposed", exposure, asset_drift_label(meta, exposure)


def _statement(organization_id: uuid.UUID, after: uuid.UUID | None, size: int, lock: bool) -> Any:
    statement = select(CtemSignal).where(
        CtemSignal.organization_id == organization_id,
        CtemSignal.source_provider == "openaev",
        CtemSignal.trigger_path == "surface_drift",
        CtemSignal.state != "discarded",
        CtemSignal.evidence["event"].astext == "asset_created",
    )
    if after is not None:
        statement = statement.where(CtemSignal.id > after)
    statement = statement.order_by(CtemSignal.id).limit(size)
    # A signal another transaction holds (a webhook sighting) is left for the next call.
    return statement.with_for_update(skip_locked=True) if lock else statement


def _evidence(signal: CtemSignal) -> dict[str, Any]:
    return dict(signal.evidence) if isinstance(signal.evidence, dict) else {}


def _relabel(signal: CtemSignal, exposure: dict[str, Any], label: str, facts: dict[str, Any] | None = None) -> None:
    """Relabel an exposed signal; the asset's identity keys of *facts* written too (#4371).

    The name, hostname, MACs and external reference (``asset_evidence``) let the declared-host
    sweep match the host on its own name before any shared address.
    """
    from app.integrations.providers.openaev.deliveries import asset_evidence
    from app.services.ctem.signals.signal_listeners import DISPLAY_LABEL

    evidence = _evidence(signal)
    if signal.subject_label and "openaev_message" not in evidence:
        evidence["openaev_message"] = str(signal.subject_label)[:300]
    evidence.update(asset_evidence(facts or {}))
    evidence.update(exposure)
    evidence["message"] = label
    evidence[DISPLAY_LABEL] = True
    signal.evidence = evidence
    signal.subject_label = label


def _flag(signal: CtemSignal, facts: dict[str, Any]) -> None:
    from app.services.ctem.cases.case_rescope import NOT_SURFACE_FLAG

    evidence = _evidence(signal)
    evidence[NOT_SURFACE_FLAG] = True
    category = str(facts.get("asset_category") or "")
    if category:
        evidence["asset_category"] = category.upper()
    signal.evidence = evidence


def _withdraw(signal: CtemSignal, facts: dict[str, Any], at: datetime) -> None:
    from app.services.ctem.cases.case_rescope import _rekeyed

    old = str(signal.dedupe_key)
    _flag(signal, facts)
    signal.evidence = {**_evidence(signal), "rescoped": REASON_CODE, "key": old}
    signal.dedupe_key = _rekeyed(old, at)
    signal.state = "discarded"
    category = str(facts.get("asset_category") or "unknown category").upper()
    signal.decision = {
        **(signal.decision if isinstance(signal.decision, dict) else {}),
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"OpenAEV created a {category} asset with no exposure fact: a new record, not drift (#4307)"[:300],
        "reason_code": REASON_CODE,
        "reason_params": {"asset_category": category},
        "decided_at": at.isoformat(),
    }
    signal.updated_at = at


async def redecide(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    dry_run: bool = True,
    cursor: str | None = None,
    limit: int | None = None,
    seconds: float | None = None,
    reader: Reader | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Decide the stored OpenAEV ``asset_created`` signals again; see the module rule.

    ``ValueError`` on a bad cursor.
    """
    from app.services.ctem.cases.case_rescope import _cursor
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    after = _cursor(cursor)
    size = max(1, min(int(limit or PAGE), PAGE))
    at = now or datetime.now(UTC)
    deadline = clock() + (DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    read_asset = reader or _read
    signals = list((await db.execute(_statement(organization_id, after, size + 1, not dry_run))).scalars())
    more = len(signals) > size
    signals = signals[:size]
    counts: Counter[str] = Counter()
    by_state: Counter[str] = Counter()
    withdrawing: list[str] = []
    flagged: list[str] = []
    cases: list[str] = []
    sample: list[dict[str, str]] = []
    read = 0
    for index, signal in enumerate(signals):
        if index and clock() >= deadline:
            break
        read += 1
        by_state[str(signal.state)] += 1
        integration_id = str(_evidence(signal).get(INTEGRATION_EVIDENCE) or "")
        asset_id = str(signal.source_external_id or "")
        facts: dict[str, Any] | None = None
        if integration_id and asset_id:
            try:
                facts = await read_asset(integration_id, asset_id)
            except Exception:
                logger.warning("OpenAEV asset %s not read for the #4307 repair", asset_id, exc_info=True)
        outcome, exposure, label = decide(signal, facts)
        if outcome == "unread":
            counts["kept_unread"] += 1
            continue
        if outcome == "exposed" and exposure is not None:
            counts["relabelled"] += 1
            if len(sample) < SAMPLE:
                sample.append({"id": str(signal.id), "from": str(signal.subject_label or ""), "to": label})
            if not dry_run:
                _relabel(signal, exposure, label, facts)
            continue
        if signal.case_id is not None:
            counts["case_members_flagged"] += 1
            flagged.append(str(signal.id))
            cases.append(str(signal.case_id))
            if not dry_run:
                _flag(signal, facts or {})
            continue
        counts["withdrawn"] += 1
        withdrawing.append(str(signal.id))
        if not dry_run:
            _withdraw(signal, facts or {}, at)
    if dry_run:
        await db.rollback()
    else:
        await db.flush()
    deferred = len(signals) - read
    next_cursor = str(signals[read - 1].id) if signals and (deferred or more) else None
    unique_cases = list(dict.fromkeys(cases))
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "signals_read": read,
        "by_state": dict(by_state),
        "relabelled": counts["relabelled"],
        "would_withdraw" if dry_run else "withdrawn": counts["withdrawn"],
        "case_members_flagged": counts["case_members_flagged"],
        "kept_unread": counts["kept_unread"],
        "signal_ids_withdrawing" if dry_run else "signal_ids_withdrawn": withdrawing[:ID_CAP],
        "signal_ids_flagged": flagged[:ID_CAP],
        "case_ids_to_rescope": unique_cases[:ID_CAP],
        "label_sample": sample,
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if unique_cases:
        out["next_step"] = (
            "POST /api/v1/ctem-cases/rescope with these case ids decides their cases again "
            "(dry run first); a case another member holds stays open."
        )
    return out
