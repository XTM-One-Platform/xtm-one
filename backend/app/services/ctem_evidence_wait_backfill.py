# SPDX-License-Identifier: Apache-2.0

"""Move the CTEM cases parked on evidence requests at the upgrade (#3887): the data migration's rules.

``ctem_case_status.after_evidence_request`` moves a case at the write of an evidence request; the
case sweep (``evidence_waits.sweep_evidence_waits``) catches an answer written by another path,
200 cases per pass. A case parked before that rule existed would wait for the sweep and be
stamped at the sweep. :func:`backfill` moves every such case once, at the upgrade, with no cap:

- a case in ``new`` / ``analyzing`` with an open evidence request goes to ``waiting_decision``,
  reason :func:`ctem_case_status.evidence_wait_reason`, dated at its OLDEST open request, so the
  "Waits on <person> since" line, the overdue clock and the escalation show the real wait;
- a case parked in ``waiting_decision`` by an evidence wait whose requests are all answered goes
  back to ``analyzing``, dated at its last answer.

A case waiting on a gate, past scoping or closed is never read; demo cases are left out as in the
sweep. A second run moves nothing. Each move is one ``state`` event by ``system`` whose
``evidence`` is :data:`STAMP`, so :func:`undo` (the downgrade) reverts exactly these moves.

Everything here takes a SYNC connection (the migration's). Light table clauses, not the mapped
models: a later change of a model never changes what this migration read when it shipped.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.services import ctem_case_status as case_status
from app.services.ctem.cases.evidence_requests import open_evidence_requests

logger = logging.getLogger(__name__)

#: Cases read per keyset batch.
BATCH_SIZE = 200
#: The ``evidence`` of the state events this backfill writes; the downgrade reverts those alone.
STAMP = "migration c3887evwait1"
#: The actor of the moves, as the sweep writes them.
ACTOR = "system"

_cases = sa.table(
    "ctem_cases",
    sa.column("id"),
    sa.column("state"),
    sa.column("state_since"),
    sa.column("demo"),
    sa.column("accepted_reason"),
    sa.column("accepted_until"),
    sa.column("updated_at"),
)
_events = sa.table(
    "ctem_case_events",
    sa.column("id"),
    sa.column("case_id"),
    sa.column("at"),
    sa.column("actor"),
    sa.column("kind"),
    sa.column("from_value"),
    sa.column("to_value"),
    sa.column("reason"),
    sa.column("evidence"),
)


@dataclass(frozen=True)
class Move:
    """One move the backfill writes: the case, from, to, when, why."""

    case_id: Any
    from_state: str
    to_state: str
    at: datetime
    reason: str


def _utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _key(what: str) -> str:
    return " ".join(what.lower().split())


def open_since(events: Iterable[Any]) -> datetime | None:
    """When the oldest evidence request still open was asked (*events* in history order). Pure.

    The same pairing as ``evidence_requests.open_evidence_requests``: an ``answered`` request clears
    the open one naming the same thing; a request asked again keeps its first open time.
    """
    asked: dict[str, datetime | None] = {}
    for event in (e for e in events if getattr(e, "kind", None) == "evidence_request"):
        key = _key(str(getattr(event, "reason", "") or ""))
        if getattr(event, "to_value", None) == "answered":
            asked.pop(key, None)
        elif key and key not in asked:
            asked[key] = _utc(getattr(event, "at", None))
    times = [at for at in asked.values() if at is not None]
    return min(times) if times else None


def _last_answer(events: Iterable[Any]) -> datetime | None:
    times = [
        _utc(getattr(e, "at", None))
        for e in events
        if getattr(e, "kind", None) == "evidence_request" and getattr(e, "to_value", None) == "answered"
    ]
    present = [at for at in times if at is not None]
    return max(present) if present else None


def _parked_on_evidence(state: str, events: Iterable[Any]) -> bool:
    if state != "waiting_decision":
        return False
    moves = [
        e for e in events if getattr(e, "kind", None) == "state" and getattr(e, "to_value", None) == "waiting_decision"
    ]
    if not moves:
        return False
    newest = max(moves, key=lambda e: _utc(getattr(e, "at", None)) or datetime.min.replace(tzinfo=UTC))
    return str(getattr(newest, "reason", "") or "").startswith(case_status.EVIDENCE_WAIT_LEAD)


def plan(case_id: Any, state: str, events: list[Any], now: datetime) -> Move | None:
    """The move one case's history implies, ``None`` when none (the rule of the sweep). Pure.

    *events* are the case's ``evidence_request`` and ``state`` events, any order.
    """
    ordered = sorted(events, key=lambda e: _utc(getattr(e, "at", None)) or now)
    pending = open_evidence_requests(ordered)
    if pending and state in case_status.EVIDENCE_PARK_FROM:
        since = open_since(ordered) or now
        return Move(case_id, state, "waiting_decision", since, case_status.evidence_wait_reason(pending))
    if not pending and _parked_on_evidence(state, ordered):
        return Move(
            case_id,
            state,
            "analyzing",
            _last_answer(ordered) or now,
            "every evidence request answered: scoping resumes",
        )
    return None


def _batches(conn: Connection, batch_size: int) -> Iterator[list[Any]]:
    asked = sa.exists().where(_events.c.case_id == _cases.c.id, _events.c.kind == "evidence_request")
    last_id: Any = None
    while True:
        query = (
            sa.select(_cases.c.id, _cases.c.state)
            .where(
                _cases.c.state.in_((*case_status.EVIDENCE_PARK_FROM, "waiting_decision")),
                _cases.c.demo.is_(False),
                asked,
            )
            .order_by(_cases.c.id)
            .limit(batch_size)
        )
        if last_id is not None:
            query = query.where(_cases.c.id > last_id)
        rows = list(conn.execute(query))
        if not rows:
            return
        yield rows
        last_id = rows[-1].id


def _histories(conn: Connection, case_ids: list[Any]) -> dict[Any, list[Any]]:
    rows = conn.execute(
        sa.select(_events.c.case_id, _events.c.at, _events.c.kind, _events.c.to_value, _events.c.reason).where(
            _events.c.case_id.in_(case_ids), _events.c.kind.in_(("evidence_request", "state"))
        )
    )
    out: dict[Any, list[Any]] = {case_id: [] for case_id in case_ids}
    for row in rows:
        out[row.case_id].append(row)
    return out


def _write(conn: Connection, move: Move, now: datetime) -> None:
    conn.execute(
        sa.update(_cases)
        .where(_cases.c.id == move.case_id, _cases.c.state == move.from_state)
        .values(state=move.to_state, state_since=move.at, accepted_reason=None, accepted_until=None, updated_at=now)
    )
    conn.execute(
        sa.insert(_events).values(
            id=uuid.uuid4(),
            case_id=move.case_id,
            at=move.at,
            actor=ACTOR,
            kind="state",
            from_value=move.from_state,
            to_value=move.to_state,
            reason=move.reason[:1000],
            evidence=STAMP,
        )
    )


def has_tables(conn: Connection) -> bool:
    inspector = sa.inspect(conn)
    return inspector.has_table("ctem_cases") and inspector.has_table("ctem_case_events")


def backfill(conn: Connection, *, batch_size: int = BATCH_SIZE, now: datetime | None = None) -> dict[str, int]:
    """Move every case its evidence requests disagree with; the counts ``{parked, resumed}``."""
    stamp = now or datetime.now(UTC)
    counts = {"parked": 0, "resumed": 0}
    for rows in _batches(conn, batch_size):
        histories = _histories(conn, [row.id for row in rows])
        for row in rows:
            move = plan(row.id, row.state, histories[row.id], stamp)
            if move is None:
                continue
            _write(conn, move, stamp)
            counts["parked" if move.to_state == "waiting_decision" else "resumed"] += 1
    logger.info("ctem evidence-wait backfill: %s", counts)
    return counts


def undo(conn: Connection) -> int:
    """Revert the moves :func:`backfill` wrote on cases that still stand where it put them; how many."""
    stamped = list(
        conn.execute(
            sa.select(_events.c.id, _events.c.case_id, _events.c.from_value, _events.c.to_value, _events.c.at).where(
                _events.c.kind == "state", _events.c.evidence == STAMP
            )
        )
    )
    reverted = 0
    for event in stamped:
        newer = conn.execute(
            sa.select(sa.func.count())
            .select_from(_events)
            .where(_events.c.case_id == event.case_id, _events.c.kind == "state", _events.c.at > event.at)
        ).scalar()
        if not newer:
            result = conn.execute(
                sa.update(_cases)
                .where(_cases.c.id == event.case_id, _cases.c.state == event.to_value)
                .values(state=event.from_value)
            )
            reverted += result.rowcount or 0
        conn.execute(sa.delete(_events).where(_events.c.id == event.id))
    return reverted
