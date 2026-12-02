# SPDX-License-Identifier: Apache-2.0

"""Demo copies of CTEM cases (#3475): staged for a walkthrough, outside the loop.

An administrator clones a case (:func:`clone_case`, the ``clone_ctem_case`` tool
and ``POST /ctem-cases/{id}/clone``) into a new case flagged ``demo``. The clone
holds a copy of the members (the same ``source:external_id`` references: the
source issues and signals are not touched), the state, owner, SLA, evidence and
the whole history of the source, whatever its state (a resolved case included),
followed by one ``note`` naming the source. The source case is never changed.

A demo case is outside the loop:

- the loop passes, the SLA sweep, the stall sweep, the ticket sync, the owner
  routing, the acceptance expiry and the recompute skip it (``CtemCase.demo``
  in their reads, :data:`NOT_DEMO`);
- no ``ctem_case.*`` platform event is raised for it
  (``ctem_case_loop.publish_pending`` drops them, :func:`drop_demo_events`), and
  a run started on one is skipped (``ctem_case_run_start.case_start``);
- it is in no count and not in the Cases list or board unless the
  ``include_demo`` filter is on;
- a gate card may be filed on it; its answer is recorded on the case history
  as a ``gate`` event and the item ends ``done``: nothing is dispatched
  (:func:`record_demo_answer`, called by ``work_item.answer_work_item``);
- deleting it cascades its rows and cancels its own items and timers, but never
  sends a signal back to the gate and never turns off the source's threat
  package coverage: those belong to the source case (``ctem_case_delete``).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue

#: The read clause every loop pass adds: a demo case is never worked.
NOT_DEMO = CtemCase.demo.is_(False)
#: The case columns a clone copies from its source (ids, timestamps and the flag are its own).
COPIED_COLUMNS: tuple[str, ...] = (
    "organization_id",
    "vertical",
    "title",
    "remediation_kind",
    "product_label",
    "fixed_version",
    "fixed_versions",
    "keys",
    "pinned_issues",
    "state",
    "state_since",
    "owner_user_id",
    "owner_group_id",
    "due_at",
    "accepted_reason",
    "accepted_until",
    "trigger_path",
    "risk_scenario_ids",
    "severity",
    "sla_due_at",
    "sla_breached_at",
    "tickets",
    "validations",
    "validation_plan",
    "resolution_kind",
    "exploitation",
    "attack_path",
)
#: The note a clone ends its history with.
COPIED_NOTE = "Demo copy of case {source} (#3475): {events} event(s) copied from it; outside the loop."
#: The result of a gate item answered on a demo case.
DEMO_ANSWER_RESULT = "Answer recorded on demo case {case_id} (#3475): nothing runs on a demo case."
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


#: Why a clone is refused while a signal purge runs (#3475).
PURGE_BUSY = "a signal purge is running: clone the case once it has finished"


class CloneBusyError(RuntimeError):
    """A signal purge runs: a clone now could copy module objects the purge is about to remove."""


async def _refuse_during_purge() -> None:
    """Raise :class:`CloneBusyError` while a signal purge job runs on any pod.

    The purge keeps the module objects a committed demo case records
    (``ctem_signal_purge.demo_held_artifact_ids``); a clone committed while it
    runs could miss that read, so none is made then.
    """
    from app.services import ctem_signal_purge as purge

    if await purge.job_running():
        raise CloneBusyError(PURGE_BUSY)


def _copy(value: Any) -> Any:
    """A list or dict column copied, never shared with the source row."""
    if isinstance(value, list):
        return [dict(v) if isinstance(v, dict) else v for v in value]
    if isinstance(value, dict):
        return dict(value)
    return value


async def clone_case(
    db: AsyncSession, source: CtemCase, *, actor: str, title: str | None = None, now: datetime | None = None
) -> CtemCase:
    """A demo copy of *source* with its members and history; the caller commits.

    The members are copied as references (same source and external id, same
    open flag), the history as new rows of the clone in their original order
    and times, then one ``note`` naming the source. *source* is not written.
    Raises :class:`CloneBusyError` while a signal purge runs, checked before the
    copy and again after its flush, right before the caller's commit.
    """
    await _refuse_during_purge()
    now = now or datetime.now(UTC)
    clone = CtemCase(id=uuid.uuid4(), demo=True, created_at=now, updated_at=now)
    for column in COPIED_COLUMNS:
        setattr(clone, column, _copy(getattr(source, column)))
    if title and title.strip():
        clone.title = title.strip()[:300]
    db.add(clone)
    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == source.id))).scalars().all()
    for member in members:
        db.add(CtemCaseIssue(case_id=clone.id, source=member.source, external_id=member.external_id, open=member.open))
    events = (
        (
            await db.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == source.id).order_by(CtemCaseEvent.at.asc())
            )
        )
        .scalars()
        .all()
    )
    for row in events:
        db.add(
            CtemCaseEvent(
                case_id=clone.id,
                at=row.at,
                actor=row.actor,
                kind=row.kind,
                issue=row.issue,
                from_value=row.from_value,
                to_value=row.to_value,
                reason=row.reason,
                evidence=row.evidence,
            )
        )
    latest = max((row.at for row in events if row.at is not None), default=now)
    db.add(
        CtemCaseEvent(
            case_id=clone.id,
            at=max(now, latest + timedelta(microseconds=1)),
            actor=actor[:64],
            kind="note",
            reason=COPIED_NOTE.format(source=source.id, events=len(events)),
        )
    )
    await db.flush()
    await _refuse_during_purge()
    return clone


def case_ids_in(text: object) -> list[uuid.UUID]:
    """The case UUIDs a correlation key names, in order (pure)."""
    if not isinstance(text, str):
        return []
    return [uuid.UUID(found) for found in dict.fromkeys(_UUID.findall(text))]


async def demo_ids(db: AsyncSession, case_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of *case_ids* are demo cases, in one read."""
    if not case_ids:
        return set()
    rows = await db.execute(select(CtemCase.id).where(CtemCase.id.in_(case_ids), CtemCase.demo.is_(True)))
    return set(rows.scalars().all())


async def demo_case_of_key(db: AsyncSession, correlation_key: object) -> CtemCase | None:
    """The demo case a CTEM gate item's key names, else ``None`` (a live case, another key)."""
    from app.services.ctem_gate_options import is_gate_key

    if not is_gate_key(correlation_key):
        return None
    ids = case_ids_in(correlation_key)
    found = await demo_ids(db, ids)
    for case_id in ids:
        if case_id in found:
            return await db.get(CtemCase, case_id)
    return None


def gate_of_key(correlation_key: str) -> str:
    """The gate a ``ctem:...:<case id>`` key stands for, as the history records it (pure)."""
    head = _UUID.split(correlation_key, maxsplit=1)[0].rstrip(":")
    return head[:300] or correlation_key[:300]


def record_demo_answer(
    db: AsyncSession, case: CtemCase, *, correlation_key: str, said: str, by: str, now: datetime
) -> None:
    """The answer of a gate item on a demo case, written on its history alone; the caller commits.

    One ``gate`` event (from the gate key, to ``answered``, reason who answered,
    evidence the option): the case status does not move and no step runs.
    """
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            at=now,
            actor=(by or "system")[:64],
            kind="gate",
            from_value=gate_of_key(correlation_key),
            to_value="answered",
            reason=(by or "").strip()[:300] or None,
            evidence=(said or "").strip()[:300] or None,
        )
    )


async def drop_demo_events(items: list[tuple[str, dict[str, Any], str]]) -> list[tuple[str, dict[str, Any], str]]:
    """The pending case events without those of a demo case (one read, its own session)."""
    wanted: list[uuid.UUID] = []
    for _name, data, _eid in items:
        raw = data.get("case_id") if data.get("object_type", "ctem_case") == "ctem_case" else None
        if not raw:
            continue
        try:
            wanted.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not wanted:
        return items
    from app.core.database import async_session

    async with async_session() as db:
        demo = await demo_ids(db, list(dict.fromkeys(wanted)))
    if not demo:
        return items
    dropped = {str(d) for d in demo}
    return [item for item in items if str(item[1].get("case_id")) not in dropped]


__all__ = [
    "COPIED_COLUMNS",
    "COPIED_NOTE",
    "DEMO_ANSWER_RESULT",
    "NOT_DEMO",
    "case_ids_in",
    "clone_case",
    "demo_case_of_key",
    "demo_ids",
    "drop_demo_events",
    "gate_of_key",
    "record_demo_answer",
]
