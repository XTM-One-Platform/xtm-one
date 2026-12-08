# SPDX-License-Identifier: Apache-2.0

"""An attack-surface drift on a host the inventory declares by then opens no case, and closes its case (#4026).

A ``surface_drift`` ``new_host`` signal says a host answers on the attack surface while
the inventory does not declare it. The inventory moves after the pass that raised it
(an OpenAEV or Intune sync writes the record, a person types it, an owner is set), so
the drift may no longer hold when it is decided or while its case is open. Rules only,
read on the hydrated profile (the asset records, #1543) with the pass's own matcher
(:func:`app.services.ctem_attack_surface.declared_match`):

- :func:`drop_if_declared`, at decision time (the opening of the case,
  :func:`app.services.ctem_case_loop.open_from_signal`): a drift signal whose host is
  declared opens no case; it is discarded with the reason code ``declared_since`` and the
  record that matched (name, source, owner) in its decision;
- :func:`close_declared_drift_cases`, from the scheduled case sweep: an open case whose
  every open member is a drift signal on a host declared since is resolved
  ``not_relevant`` (never ``not_exposed``: a declared host is not proof it is not
  exposed) with the evidence ``host declared since``, its open decisions cancelled; a
  case with any other open member keeps its state; a case whose gate waits for a person
  at the owning fleet's autonomy level gets the close proposed in its history once, the
  person decides (the rule of ``ctem_case_asset_retire``, #3802).

The caller commits and publishes the pending events.

The sweep step is bounded (#4084): with a *deadline* it stops before the next inventory read
or case past it, and it locks each case with ``SKIP LOCKED``, so a case row another writer
(or a cancelled sweep whose transaction the server has not ended yet) still holds is left to
the next sweep instead of blocking the step past the pass budget.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The trigger path and detail of the drift this module reads.
DRIFT_PATH = "surface_drift"
NEW_HOST = "new_host"
#: The reason code of a drift signal discarded at decision time, and the evidence of a case it closes.
REASON_CODE = "declared_since"
DECLARED_SINCE = "host declared since"
#: How a case closed on a declared host resolves: the drift no longer applies, nothing proves the host safe.
RESOLUTION = "not_relevant"
#: Most drift signals one sweep reads.
PASS_BATCH = 2000


def is_new_host_drift(signal: Any) -> bool:
    """Whether *signal* is an attack-surface ``new_host`` drift (path 7)."""
    from app.services.ctem_attack_surface import SOURCE

    key = getattr(signal, "dedupe_key", "") or ""
    return (
        getattr(signal, "trigger_path", "") == DRIFT_PATH
        and key.startswith(f"{DRIFT_PATH}:{SOURCE}:")
        and key.endswith(f":{NEW_HOST}")
    )


def _ip_of(signal: Any) -> str:
    ips = (getattr(signal, "evidence", None) or {}).get("ips") or []
    return str(ips[0]) if ips else ""


def declared_record(declared: Any, signal: Any) -> dict[str, str] | None:
    """The declared asset *signal*'s host is, as evidence (name, source, owner, matched on); ``None`` when none."""
    from app.services.ctem_attack_surface import declared_match

    asset, by = declared_match(declared, getattr(signal, "subject_ref", "") or "", _ip_of(signal))
    if asset is None:
        return None
    out = {
        "name": str(getattr(asset, "name", "") or "")[:200],
        "source": str(getattr(asset, "source", "") or "")[:80],
        "matched_on": by,
    }
    owner = str(getattr(asset, "owner", "") or "")
    if owner:
        out["owner"] = owner[:200]
    return out


def describe(record: dict[str, str]) -> str:
    """One line naming the record: ``record <name> (source <source>, owner <owner>)``."""
    parts = [f"source {record.get('source') or 'manual'}"]
    if record.get("owner"):
        parts.append(f"owner {record['owner']}")
    return f"record {record.get('name') or '?'} ({', '.join(parts)})"


async def declared_index(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """The declared-host index of *organization_id*, once per session (the scope gate's session cache)."""
    from app.services import organization_context as org_context
    from app.services.ctem_attack_surface import _declared
    from app.services.ctem_scope_gate_store import _session_cached

    async def load() -> Any:
        _row, profile = await org_context.current_profile(db, organization_id)
        return _declared(profile)

    return await _session_cached(db, ("drift-declared", organization_id), load)


async def drop_if_declared(db: AsyncSession, signal: CtemSignal, *, now: datetime | None = None) -> bool:
    """Discard a drift signal whose host is declared by the time it is decided; whether it was.

    Any other signal, or a host still undeclared, is left as it is. A failed inventory read
    leaves the signal to open its case (doubt moves forward). The caller commits.
    """
    if not is_new_host_drift(signal):
        return False
    try:
        declared = await declared_index(db, signal.organization_id)
    except Exception:
        logger.warning("CTEM drift signal %s: the inventory read failed, decided as raised", signal.id, exc_info=True)
        return False
    record = declared_record(declared, signal)
    if record is None:
        return False
    at = now or datetime.now(UTC)
    signal.state = "discarded"
    signal.decision = {
        **(signal.decision or {}),
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"{DECLARED_SINCE}: {signal.subject_ref} is {describe(record)}"[:300],
        "reason_code": REASON_CODE,
        "reason_params": record,
        "decided_at": at.isoformat(),
    }
    signal.updated_at = at
    return True


async def _skip_locked_case(db: AsyncSession, case_id: uuid.UUID) -> CtemCase | None:
    """The case row locked until the caller's commit, or ``None`` when another transaction holds it (#4084)."""
    return (
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.id == case_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


async def close_declared_drift_cases(
    db: AsyncSession, *, events: Any = None, now: datetime | None = None, deadline: float | None = None
) -> int:
    """Resolve the open cases whose every open member is a drift signal on a host declared since.

    Answers how many cases were resolved. The caller commits and publishes *events*
    (a ``ctem_case_loop.PendingEvents``). With *deadline* (a ``time.monotonic()`` value, #4084) the
    pass stops before the next inventory read or case past it; what it did not reach waits for the
    next sweep. A case row another transaction holds is skipped this time, never waited on.
    """
    from app.services import ctem_case_asset_retire as retire
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    signals = [
        s
        for s in (
            await db.execute(
                select(CtemSignal)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemSignal.trigger_path == DRIFT_PATH,
                    CtemSignal.dedupe_key.like(f"%:{NEW_HOST}"),
                )
                .limit(PASS_BATCH)
            )
        )
        .scalars()
        .all()
        if is_new_host_drift(s)
    ]
    if not signals:
        return 0
    declared_signal: dict[str, tuple[dict[str, str], str]] = {}
    for signal in signals:
        if _past(deadline):
            break
        try:
            declared = await declared_index(db, signal.organization_id)
        except Exception:
            logger.warning("CTEM drift close: the inventory of %s is unreadable", signal.organization_id, exc_info=True)
            continue
        record = declared_record(declared, signal)
        if record is not None:
            declared_signal[str(signal.id)] = (record, signal.subject_ref)
    case_ids = list(dict.fromkeys(s.case_id for s in signals if str(s.id) in declared_signal and s.case_id))
    resolved = 0
    skipped_locked = 0
    for case_id in case_ids:
        if _past(deadline):
            logger.info("CTEM drift close: the sweep reached its deadline; the cases left wait for the next sweep")
            break
        members = list(
            (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                )
            )
            .scalars()
            .all()
        )
        if not members or any(m.source != loop.SIGNAL_SOURCE or m.external_id not in declared_signal for m in members):
            continue
        case = await _skip_locked_case(db, case_id)
        if case is None:
            skipped_locked += 1
            continue
        if case.state not in OPEN_STATES:
            continue
        found = [declared_signal[m.external_id] for m in members]
        reason = "; ".join(dict.fromkeys(f"{host} is {describe(record)}" for record, host in found))
        reason = f"{DECLARED_SINCE}: {reason}"[:300]
        if await retire._gate_holds(db, case):
            # A gate that waits for a person is never bypassed: the close is proposed, the person decides.
            if await retire.propose_close(
                db, case, reason=reason, evidence=DECLARED_SINCE, resolution=RESOLUTION, now=now
            ):
                logger.info("CTEM case %s: close proposed to its gate (%s)", case.id, reason)
            continue
        for member, (record, host) in zip(members, found, strict=True):
            member.open = False
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=DECLARED_SINCE,
                    reason=f"{DECLARED_SINCE}: {host} is {describe(record)}"[:300],
                )
            )
        db.add(loop._transition(case, "resolved", now, reason=reason, evidence=DECLARED_SINCE))
        case.resolution_kind = RESOLUTION
        cancelled = await retire._cancel_decisions(
            db, case, evidence=DECLARED_SINCE, subject=", ".join(h for _, h in found), now=now
        )
        resolved += 1
        logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", case.id, reason, cancelled)
        if events is not None:
            events.add(
                loop.CASE_RESOLVED,
                loop.case_data(case),
                loop._event_id(loop.CASE_RESOLVED, case, f"declared:{now.isoformat()}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if skipped_locked:
        logger.info("CTEM drift close: %d case(s) held by another writer, left to the next sweep", skipped_locked)
    if resolved:
        await db.flush()
    return resolved


__all__ = [
    "DECLARED_SINCE",
    "REASON_CODE",
    "RESOLUTION",
    "close_declared_drift_cases",
    "declared_record",
    "drop_if_declared",
    "is_new_host_drift",
]
