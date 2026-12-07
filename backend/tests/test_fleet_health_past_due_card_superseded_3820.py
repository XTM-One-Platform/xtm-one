"""#3820: a fleet health past_due card follows the item it is about.

The orchestrator files ``fleet-health:<fleet>:past_due:<item>`` for an overdue
member item. When that item gets a new blocker, loses its blockers, moves its
due date ahead or is finished, the card is cancelled by the platform (its
result naming what changed); a card whose item still waits on the same
blocker stays open. The "Fleet health answered" listener re-reads the item
before applying an answer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.fleet import Fleet
from app.services import fleet_health_cards as cards
from app.services.fleets import fleet_health_answered_prompt

_NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
_PAST = _NOW - timedelta(days=1)


def _item(**overrides: Any) -> SimpleNamespace:
    values = {
        "id": uuid.uuid4(),
        "status": "blocked",
        "blocked_on": None,
        "blocked_on_refs": None,
        "due_at": _PAST,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _result(
    item: SimpleNamespace,
    *,
    previous_status: str = "blocked",
    before: list[str] | None = None,
    refs_before: list[Any] | None = None,
    written: bool = True,
    due_before: datetime | None = _PAST,
) -> str | None:
    return cards.supersession_result(
        item,
        previous_status=previous_status,
        blocked_on_before=before,
        refs_before=refs_before,
        blockers_written=written,
        due_before=due_before,
        now=_NOW,
    )


# -- When the card no longer stands ------------------------------------------------


def test_a_new_blocker_supersedes_the_card_and_names_it() -> None:
    question, decision = str(uuid.uuid4()), str(uuid.uuid4())
    item = _item(blocked_on=[decision])
    text = _result(item, before=[question])
    assert text is not None and decision in text and question not in text


def test_a_new_reference_supersedes_the_card_and_names_it() -> None:
    refs = [{"kind": "pull_request", "repo": "o/r", "number": 7, "release_on": "merged"}]
    text = _result(_item(blocked_on_refs=refs), before=[str(uuid.uuid4())])
    assert text is not None and "o/r#7" in text


def test_a_finished_item_supersedes_the_card() -> None:
    for status in ("done", "cancelled"):
        text = _result(_item(status=status), before=None, written=False)
        assert text == f"Superseded: the item is {status}."


def test_a_due_date_moved_ahead_supersedes_the_card() -> None:
    later = _NOW + timedelta(days=3)
    text = _result(_item(due_at=later), written=False)
    assert text is not None and later.isoformat() in text


def test_every_blocker_lost_has_its_own_result() -> None:
    lost = [str(uuid.uuid4())]
    assert lost[0] in cards.lost_blockers_result(lost)


# -- When the card stands (no regression) ------------------------------------------


def test_the_same_blocker_rewritten_leaves_the_card_open() -> None:
    question = str(uuid.uuid4())
    assert _result(_item(blocked_on=[question]), before=[question]) is None


def test_a_write_that_does_not_touch_the_blockers_leaves_the_card_open() -> None:
    question = str(uuid.uuid4())
    # A note or a status change alone is not a new blocker.
    assert _result(_item(status="in_progress", blocked_on=None), before=[question], written=False) is None


def test_an_item_finished_before_is_not_superseded_again() -> None:
    assert _result(_item(status="done"), previous_status="done", written=False) is None


def test_an_item_without_a_due_date_has_no_card() -> None:
    assert _result(_item(due_at=None, status="done"), due_before=None, written=False) is None


def test_the_card_key_names_the_item_whatever_the_fleet() -> None:
    item_id = uuid.uuid4()
    assert cards.is_past_due_card_key(f"fleet-health:{uuid.uuid4()}:past_due:{item_id}", item_id)
    assert not cards.is_past_due_card_key(f"fleet-health:{uuid.uuid4()}:past_due:{uuid.uuid4()}", item_id)
    assert not cards.is_past_due_card_key(f"ops:past_due:{item_id}", item_id)
    assert cards.past_due_card_key_pattern(item_id).endswith(f":past_due:{item_id}")


# -- The cancellation ---------------------------------------------------------------


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)


class _Session:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows
        self.committed = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, _statement: object) -> _Result:
        return _Result(self._rows)

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_the_open_card_is_cancelled_its_decision_cleared_and_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    item_id = uuid.uuid4()
    decision = uuid.uuid4()
    card = SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"fleet-health:{uuid.uuid4()}:past_due:{item_id}",
        status="blocked",
        needs_human=True,
        ask={"question": "q"},
        result=None,
        claimed_by_agent_id=None,
        claimed_by_run_id=None,
        claimed_at=None,
        last_activity_at=None,
    )
    # A key the LIKE matched loosely is checked again in Python.
    other = SimpleNamespace(**{**vars(card), "id": uuid.uuid4(), "correlation_key": "fleet-health:x:past_due:other"})
    session = _Session([card, other])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    published: list[tuple[object, str]] = []

    async def _publish(wid: object, *, previous_status: str, note: str | None = None) -> None:
        published.append((wid, previous_status))

    monkeypatch.setattr("app.services.work_item.publish_transition", _publish)

    text = f"Superseded: the item now waits on {decision}."
    cancelled = await cards.supersede_past_due_cards(item_id, text)

    assert cancelled == [card.id]
    assert session.committed
    assert card.status == "cancelled" and card.needs_human is False and card.ask is None
    assert card.result == text and str(decision) in card.result
    assert other.status == "blocked"
    assert published == [(card.id, "blocked")]


@pytest.mark.asyncio
async def test_a_card_in_hand_is_left_to_its_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listener applying an answer writes the item: the card it holds stays its own."""
    item_id = uuid.uuid4()
    key = f"fleet-health:{uuid.uuid4()}:past_due:{item_id}"
    claimed = SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=key,
        status="in_progress",
        payload=None,
        result=None,
        claimed_by_run_id=uuid.uuid4(),
    )
    answered = SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=key,
        status="open",
        payload={"answer": {"option": "A"}},
        result=None,
        claimed_by_run_id=None,
    )
    session = _Session([claimed, answered])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)

    assert await cards.supersede_past_due_cards(item_id, "Superseded: the item is cancelled.") == []
    assert not session.committed
    assert claimed.status == "in_progress" and claimed.result is None
    assert answered.status == "open" and answered.result is None
    assert cards.card_in_hand(claimed) and cards.card_in_hand(answered)
    assert not cards.card_in_hand(SimpleNamespace(payload={}, claimed_by_run_id=None))


@pytest.mark.asyncio
async def test_no_card_writes_and_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session([])
    monkeypatch.setattr("app.core.database.async_session", lambda: session)
    assert await cards.supersede_past_due_cards(uuid.uuid4(), "x") == []
    assert not session.committed
    assert await cards.supersede_past_due_cards("not-a-uuid", "x") == []


@pytest.mark.asyncio
async def test_a_store_failure_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> None:
        raise RuntimeError("down")

    monkeypatch.setattr("app.core.database.async_session", _boom)
    assert await cards.supersede_past_due_cards(uuid.uuid4(), "x") == []


# -- The answered listener ---------------------------------------------------------


def test_the_answered_listener_re_reads_the_item_before_applying() -> None:
    fleet = cast(Fleet, SimpleNamespace(name="ops", id=uuid.uuid4()))
    prompt = fleet_health_answered_prompt(fleet)
    assert "re-read with get_work_item" in prompt
    assert "apply nothing" in prompt and "superseded" in prompt
