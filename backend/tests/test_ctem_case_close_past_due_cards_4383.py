"""#4383: a case close cancels the fleet health ``past_due`` cards about the items it ends.

A ``past_due`` card filed as a plain decision (``needs_human`` with an ask, no
``blocked_on``) is not reached by the #4202 ``blocked_on`` walk, and the bulk write of
``cancel_case_work`` never goes through the work item service that supersedes the
cards of an item it ends. The close now cancels them in the same session, with the
same result, ``needs_human`` and the ask cleared; a card in hand is left to its run.
The upgrade repair ends the cards already orphaned on a terminal item and the items
keyed with the id of a case closed before they were filed; a second run changes nothing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import fleet_health_cards
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.repairs import past_due_repair as ctem_past_due_repair

NOW = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)


def _row(key: str, *, status: str = "open", **kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        owner_agent_id=uuid.uuid4(),
        correlation_key=key,
        status=status,
        needs_human=True,
        ask={"question": "Overdue: what now?"},
        claimed_by_run_id=None,
        claimed_by_agent_id=None,
        claimed_at=None,
        blocked_reason=None,
        blocked_on=[],
        completed_at=None,
        result=None,
        created_at=NOW - timedelta(days=2),
        payload={},
        last_activity_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _card(item: Any, **kw: Any) -> SimpleNamespace:
    return _row(f"fleet-health:{uuid.uuid4()}:past_due:{item.id}", **kw)


class _Cards:
    """A session that answers the open rows of the table to a ``past_due`` card read."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.reads = 0

    async def execute(self, statement: Any) -> Any:
        self.reads += 1
        sql = str(statement)
        if "work_items.id, work_items.status" in sql:
            pairs = [(r.id, r.status) for r in self.rows]
            return SimpleNamespace(all=lambda: pairs)
        live = [r for r in self.rows if r.status in ("open", "claimed", "in_progress", "blocked")]
        return SimpleNamespace(scalars=lambda: iter(live))


@pytest.fixture
def no_events(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    published: list[Any] = []
    monkeypatch.setattr(fleet_health_cards, "publish_after_commit", lambda _db, prev: published.append(dict(prev)))
    return published


async def test_a_close_cancels_a_past_due_card_with_no_blocked_on(
    monkeypatch: pytest.MonkeyPatch, no_events: list[Any]
) -> None:
    case_id = uuid.uuid4()
    loop_item = _row(f"ctem:f1:case:{case_id}")
    card = _card(loop_item)
    other = _card(_row("dev:another"))
    db = _Cards([loop_item, card, other])

    async def _open_items(_db: Any, _case: Any, **_kw: Any) -> list[Any]:
        return [loop_item]

    async def _armed_timers(_db: Any, _case: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    result = f"Cancelled: CTEM case {case_id} moved to resolved by the platform: nothing is left to decide."
    items, _ = await ctem_case_delete.cancel_case_work(
        db,  # type: ignore[arg-type]
        SimpleNamespace(id=case_id, validations=[], attack_path=None),
        item_result=result,
        timer_outcome="cancelled",
        now=NOW,
    )
    assert items == [loop_item] and loop_item.status == "cancelled"
    assert card.status == "cancelled" and card.needs_human is False and card.ask is None
    assert card.result == result and str(case_id) in card.result and card.completed_at == NOW
    assert other.status == "open" and other.needs_human is True
    assert no_events == [{card.id: "open"}]


async def test_a_card_in_hand_is_left_to_its_run(no_events: list[Any]) -> None:
    item = _row("ctem:f1:case:x", status="cancelled")
    answered = _card(item, payload={"answer": {"label": "New due date: +7 days"}})
    claimed = _card(item, status="claimed", claimed_by_run_id=uuid.uuid4())
    db = _Cards([item, answered, claimed])
    previous = await fleet_health_cards.cancel_past_due_cards_about(db, [item.id], "Cancelled", now=NOW)
    assert previous == {}
    assert answered.status == "open" and claimed.status == "claimed"


async def test_the_caller_cancelled_card_is_not_cancelled_again() -> None:
    item = _row("ctem:f1:case:x")
    card = _card(item, status="cancelled")
    item_card = _card(item)
    db = _Cards([item, card, item_card])
    previous = await fleet_health_cards.cancel_past_due_cards_about(
        db, [item.id], "Cancelled", now=NOW, skip=[item_card.id]
    )
    assert previous == {} and item_card.status == "open"


async def test_no_read_without_items() -> None:
    db = _Cards([])
    assert await fleet_health_cards.cancel_past_due_cards_about(db, [], "x", now=NOW) == {}
    assert db.reads == 0
    assert await ctem_case_delete._cancel_past_due_cards(db, [], "x", now=NOW) == []  # type: ignore[arg-type]


async def test_the_repair_cancels_an_orphan_card_and_leaves_an_open_item_card() -> None:
    done = _row("ctem:f1:case:a", status="cancelled")
    alive = _row("ctem:f1:case:b", status="blocked")
    orphan = _card(done)
    standing = _card(alive)
    in_hand = _card(done, payload={"answer": {"label": "Cancel"}})
    db = _Cards([done, alive, orphan, standing, in_hand])
    first = await fleet_health_cards.cancel_orphaned_past_due_cards(db, now=NOW)
    assert first == {orphan.id: "open"}
    assert orphan.status == "cancelled" and orphan.needs_human is False and orphan.ask is None
    assert "#4383" in orphan.result and "cancelled" in orphan.result
    assert standing.status == "open" and standing.needs_human is True
    assert in_hand.status == "open"
    # Idempotent: the second run finds nothing.
    assert await fleet_health_cards.cancel_orphaned_past_due_cards(db, now=NOW) == {}


def test_case_ids_in_key() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert ctem_past_due_repair.case_ids_in_key(f"sla-brief:{a}") == [a]
    assert ctem_past_due_repair.case_ids_in_key(f"x:{a}:{b}:{a}") == [a, b]
    assert ctem_past_due_repair.case_ids_in_key("sla-brief:1a2b3c4d") == []
    assert ctem_past_due_repair.case_ids_in_key(None) == []


class _Repair:
    """The two reads of :func:`cancel_closed_case_items`: the open items, then the closed cases."""

    def __init__(self, items: list[Any], cases: list[Any]) -> None:
        self.items = items
        self.cases = cases

    async def execute(self, statement: Any) -> Any:
        sql = str(statement)
        if "FROM ctem_cases" in sql:
            cases = list(self.cases)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))
        live = [
            (i.correlation_key, i.payload, i.created_at)
            for i in self.items
            if i.status not in ("done", "cancelled") and i.claimed_by_run_id is None
        ]
        return SimpleNamespace(all=lambda: live)


async def test_the_repair_ends_an_item_keyed_on_a_closed_case_filed_before_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = SimpleNamespace(id=uuid.uuid4(), state="resolved", state_since=NOW - timedelta(days=1))
    reopened_later = SimpleNamespace(id=uuid.uuid4(), state="resolved", state_since=NOW - timedelta(days=3))
    brief = _row(f"sla-brief:{closed.id}")
    new_work = _row(f"sla-brief:{reopened_later.id}")
    calls: list[Any] = []

    async def _cancel(_db: Any, case: Any, **kw: Any) -> tuple[list[Any], list[Any]]:
        calls.append((case.id, kw))
        brief.status = "cancelled"
        return [brief], []

    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    db = _Repair([brief, new_work], [closed, reopened_later])
    assert await ctem_past_due_repair.cancel_closed_case_items(db, now=NOW) == 1  # type: ignore[arg-type]
    assert [c for c, _ in calls] == [closed.id]
    kw = calls[0][1]
    assert kw["keep_held"] is True and kw["filed_before"] == closed.state_since
    assert "#4383" in kw["item_result"] and str(closed.id) in kw["item_result"]
    # Idempotent: the cancelled item no longer selects its case.
    calls.clear()
    assert await ctem_past_due_repair.cancel_closed_case_items(db, now=NOW) == 0  # type: ignore[arg-type]
    assert calls == []


async def test_the_card_read_compiles_on_postgres() -> None:
    from sqlalchemy.dialects import postgresql

    captured: list[Any] = []

    class _Capture:
        async def execute(self, statement: Any) -> Any:
            captured.append(statement)
            return SimpleNamespace(scalars=lambda: iter(()))

    await fleet_health_cards.cancel_past_due_cards_about(_Capture(), [uuid.uuid4()], "x", now=NOW)
    sql = str(captured[0].compile(dialect=postgresql.dialect()))
    assert "LIKE" in sql and "FOR UPDATE SKIP LOCKED" in sql
