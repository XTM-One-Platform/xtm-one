# SPDX-License-Identifier: Apache-2.0

"""Make a CTEM case's state agree with its open decisions at the upgrade (#5115): the data migration's rules.

Since #4974 (tickets) and #5115 (treatment plans, applied changes), nothing takes a case out of
``waiting_decision`` while a person's decision of the case is open. Cases moved before those rules
still read ``remediating`` while their decision waits: the board hides the pending decision and the
decision card offers a choice the system already acted on. Their decision items also carry the
deadline in ``ask.deadline`` only, which no staleness rule reads. :func:`repair` fixes both, once:

- a case in ``remediating`` whose newest state move left ``waiting_decision`` on a ticket, a plan or
  an applied change (:data:`AUTOMATIC_REASONS`) while one of its ``ctem:`` decisions, still open and
  waiting on a person, was already filed goes back to ``waiting_decision``, with a history entry
  naming the decision;
- every open ``ctem:`` decision waiting on a person with an ``ask.deadline`` and no ``due_at`` gets
  that deadline as its due date, so the stale flag and the ``work_item.past_due`` reminder see it.

Demo cases are left out. A second run changes nothing. Each case move is one ``state`` event by
``system`` whose ``evidence`` is :data:`STAMP`, and each due date written is marked in the item's
payload (:data:`DUE_MARK_KEY`), so :func:`undo` (the downgrade) reverts exactly these writes.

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

logger = logging.getLogger(__name__)

#: Cases read per keyset batch.
BATCH_SIZE = 200
#: The ``evidence`` of the state events this repair writes; the downgrade reverts those alone.
STAMP = "migration r5115gatestate1"
#: The payload key marking a due date this repair wrote from the ask's deadline.
DUE_MARK_KEY = "_due_from_ask_deadline"
#: The actor of the moves, as the sweep writes them.
ACTOR = "system"
#: The reasons of the automatic moves out of ``waiting_decision`` a pending decision now holds back
#: (``ctem_case_status.after_ticket``, ``after_remediation_plan``, ``after_applied_change``).
AUTOMATIC_REASONS: frozenset[str] = frozenset(
    {"remediation ticket in flight", "remediation decided", "change applied through an integration"}
)
#: Work item statuses that no longer wait on anyone.
TERMINAL_STATUSES: tuple[str, ...] = ("done", "cancelled")

_cases = sa.table(
    "ctem_cases",
    sa.column("id"),
    sa.column("state"),
    sa.column("state_since"),
    sa.column("demo"),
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
_items = sa.table(
    "work_items",
    sa.column("id"),
    sa.column("correlation_key"),
    sa.column("title"),
    sa.column("needs_human"),
    sa.column("status"),
    sa.column("due_at", sa.DateTime(timezone=True)),
    # Typed so a dict is written and read as JSON on every driver.
    sa.column("ask", sa.JSON),
    sa.column("payload", sa.JSON),
    sa.column("created_at"),
)


@dataclass(frozen=True)
class Move:
    """One move back to ``waiting_decision``: the case, from, when, why."""

    case_id: Any
    from_state: str
    at: datetime
    reason: str


def _utc(value: Any) -> datetime | None:
    """*value* (a datetime or an ISO-8601 text) in UTC; ``None`` when absent or unreadable."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def gate_of_key(key: str) -> str:
    """The plain name of a decision's gate from its correlation key, e.g. ``ctem:remediation:<id>`` -> remediation."""
    parts = str(key or "").split(":")
    return ":".join(parts[1:-1]) or "decision"


def plan(case_id: Any, state: str, events: Iterable[Any], decisions: Iterable[Any], now: datetime) -> Move | None:
    """The move back one case's history and open decisions imply, ``None`` when none. Pure.

    *events* are the case's ``state`` events (``at``, ``from_value``, ``to_value``, ``reason``), any
    order; *decisions* its open decision items waiting on a person (``correlation_key``,
    ``created_at``). A case moves back only when its newest state move is an automatic move out of
    ``waiting_decision`` (:data:`AUTOMATIC_REASONS`) and one of the decisions was filed before it:
    that decision was pending when the case left, and still is.
    """
    if state != "remediating":
        return None
    moves = [e for e in events if getattr(e, "kind", "state") == "state"]
    if not moves:
        return None
    newest = max(moves, key=lambda e: _utc(getattr(e, "at", None)) or datetime.min.replace(tzinfo=UTC))
    left_at = _utc(getattr(newest, "at", None))
    if (
        getattr(newest, "from_value", None) != "waiting_decision"
        or getattr(newest, "to_value", None) != "remediating"
        or str(getattr(newest, "reason", "") or "") not in AUTOMATIC_REASONS
        or left_at is None
    ):
        return None
    pending = sorted(
        (d for d in decisions if (_utc(getattr(d, "created_at", None)) or now) <= left_at),
        key=lambda d: _utc(getattr(d, "created_at", None)) or now,
    )
    if not pending:
        return None
    key = str(getattr(pending[0], "correlation_key", "") or "")
    return Move(
        case_id,
        state,
        now,
        f"state repaired: the {gate_of_key(key)} decision is still open, the case waits on it "
        f"(left on '{getattr(newest, 'reason', '')}' while it waited)",
    )


def due_from_deadline(ask: Any) -> datetime | None:
    """The due date an open decision gets from its *ask*'s deadline, ``None`` when it has none. Pure."""
    if not isinstance(ask, dict):
        return None
    return _utc(ask.get("deadline"))


def _open_decisions(conn: Connection, case_ids: list[Any]) -> dict[str, list[Any]]:
    """The open decisions waiting on a person of each case, keyed by the case id as text."""
    out: dict[str, list[Any]] = {str(case_id): [] for case_id in case_ids}
    if not case_ids:
        return out
    clauses = [_items.c.correlation_key.like(f"ctem:%:{case_id}") for case_id in case_ids]
    rows = conn.execute(
        sa.select(_items.c.correlation_key, _items.c.created_at).where(
            _items.c.needs_human.is_(True),
            _items.c.status.not_in(TERMINAL_STATUSES),
            sa.or_(*clauses),
        )
    )
    for row in rows:
        case_id = str(row.correlation_key or "").rsplit(":", 1)[-1]
        if case_id in out:
            out[case_id].append(row)
    return out


def _batches(conn: Connection, batch_size: int) -> Iterator[list[Any]]:
    last_id: Any = None
    while True:
        query = (
            sa.select(_cases.c.id, _cases.c.state)
            .where(_cases.c.state == "remediating", _cases.c.demo.is_(False))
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


def _state_events(conn: Connection, case_ids: list[Any]) -> dict[Any, list[Any]]:
    rows = conn.execute(
        sa.select(_events.c.case_id, _events.c.at, _events.c.from_value, _events.c.to_value, _events.c.reason).where(
            _events.c.case_id.in_(case_ids), _events.c.kind == "state"
        )
    )
    out: dict[Any, list[Any]] = {case_id: [] for case_id in case_ids}
    for row in rows:
        out.setdefault(row.case_id, []).append(row)
    return out


def _write(conn: Connection, move: Move, now: datetime) -> None:
    conn.execute(
        sa.update(_cases)
        .where(_cases.c.id == move.case_id, _cases.c.state == move.from_state)
        .values(state="waiting_decision", state_since=move.at, updated_at=now)
    )
    conn.execute(
        sa.insert(_events).values(
            id=uuid.uuid4(),
            case_id=move.case_id,
            at=move.at,
            actor=ACTOR,
            kind="state",
            from_value=move.from_state,
            to_value="waiting_decision",
            reason=move.reason[:1000],
            evidence=STAMP,
        )
    )


def _repair_due_dates(conn: Connection) -> int:
    rows = list(
        conn.execute(
            sa.select(_items.c.id, _items.c.ask, _items.c.payload).where(
                _items.c.needs_human.is_(True),
                _items.c.status.not_in(TERMINAL_STATUSES),
                _items.c.due_at.is_(None),
                _items.c.correlation_key.like("ctem:%"),
            )
        )
    )
    written = 0
    for row in rows:
        due = due_from_deadline(row.ask)
        if due is None:
            continue
        payload = dict(row.payload) if isinstance(row.payload, dict) else {}
        payload[DUE_MARK_KEY] = STAMP
        conn.execute(
            sa.update(_items)
            .where(_items.c.id == row.id, _items.c.due_at.is_(None))
            .values(due_at=due, payload=payload)
        )
        written += 1
    return written


def has_tables(conn: Connection) -> bool:
    inspector = sa.inspect(conn)
    return all(inspector.has_table(name) for name in ("ctem_cases", "ctem_case_events", "work_items"))


def repair(conn: Connection, *, batch_size: int = BATCH_SIZE, now: datetime | None = None) -> dict[str, int]:
    """Move back every case its open decisions disagree with and date the decisions; ``{moved, dated}``."""
    stamp = now or datetime.now(UTC)
    counts = {"moved": 0, "dated": 0}
    for rows in _batches(conn, batch_size):
        ids = [row.id for row in rows]
        histories = _state_events(conn, ids)
        decisions = _open_decisions(conn, ids)
        for row in rows:
            move = plan(row.id, row.state, histories.get(row.id, []), decisions.get(str(row.id), []), stamp)
            if move is None:
                continue
            _write(conn, move, stamp)
            counts["moved"] += 1
    counts["dated"] = _repair_due_dates(conn)
    logger.info("ctem gate state repair: %s", counts)
    return counts


def undo(conn: Connection) -> dict[str, int]:
    """Revert the writes :func:`repair` made, on cases still standing where it put them; the counts."""
    reverted = 0
    stamped = list(
        conn.execute(
            sa.select(_events.c.id, _events.c.case_id, _events.c.from_value, _events.c.at).where(
                _events.c.kind == "state", _events.c.evidence == STAMP
            )
        )
    )
    for event in stamped:
        newer = conn.execute(
            sa.select(sa.func.count())
            .select_from(_events)
            .where(_events.c.case_id == event.case_id, _events.c.kind == "state", _events.c.at > event.at)
        ).scalar()
        if not newer:
            result = conn.execute(
                sa.update(_cases)
                .where(_cases.c.id == event.case_id, _cases.c.state == "waiting_decision")
                .values(state=event.from_value)
            )
            reverted += result.rowcount or 0
        conn.execute(sa.delete(_events).where(_events.c.id == event.id))
    undated = 0
    for row in conn.execute(sa.select(_items.c.id, _items.c.payload).where(_items.c.correlation_key.like("ctem:%"))):
        payload = row.payload if isinstance(row.payload, dict) else {}
        if payload.get(DUE_MARK_KEY) != STAMP:
            continue
        kept = {k: v for k, v in payload.items() if k != DUE_MARK_KEY}
        conn.execute(sa.update(_items).where(_items.c.id == row.id).values(due_at=None, payload=kept))
        undated += 1
    return {"reverted": reverted, "undated": undated}
