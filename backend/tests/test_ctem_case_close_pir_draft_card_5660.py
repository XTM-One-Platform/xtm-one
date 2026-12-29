"""#5660: a case close hands a PIR desk draft card to the desk instead of stranding its draft.

The PIR desk draft approval card (``opencti:pir-desk:approval:draft:<draft id>``,
``payload.ctem_case_id``) asks about a draft that lives in OpenCTI. ``cancel_case_work``
cancelled it with the case, so the draft was never validated, discarded or extended
again. A close (or a delete) now hands it to the desk: a draft serving only the ended case
gets the platform's discard answer and reopens to the desk, whose "Gate answered" run
applies its discard path; a draft serving another case or the PIR standing case keeps its
card open, the ended case named and flagged for removal. Every item the close still
cancels has its ``blocked_reason`` cleared.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.agents.gate_answered import GATE_ANSWERED
from app.agents.opencti_pir_desk import DRAFT_APPROVAL_PREFIX, ORCHESTRATOR
from app.services import fleet_health_cards
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.cases import close_cancel

NOW = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)

_ASK = {
    "question": "Validate this draft into the live data?",
    "context": "The draft holds 3 reports.",
    "options": [
        {"key": "A", "label": "Validate", "effect": "The draft is applied."},
        {"key": "B", "label": "Discard", "effect": "The draft is left for deletion."},
    ],
    "recommendation": "A",
}


def _row(key: str, **kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        owner_agent_id=uuid.uuid4(),
        correlation_key=key,
        status="blocked",
        needs_human=True,
        ask=dict(_ASK),
        claimed_by_run_id=None,
        claimed_by_agent_id=None,
        claimed_at=None,
        blocked_reason="Waiting for a person to validate or discard the draft.",
        blocked_on=[],
        blocked_on_refs=None,
        completed_at=None,
        result=None,
        description="Brief.",
        created_at=NOW - timedelta(days=1),
        payload={},
        last_activity_at=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _draft_card(case_id: uuid.UUID, **payload: Any) -> SimpleNamespace:
    return _row(f"{DRAFT_APPROVAL_PREFIX}{uuid.uuid4()}", payload={"ctem_case_id": str(case_id), **payload})


@pytest.fixture
def case_of(monkeypatch: pytest.MonkeyPatch) -> Any:
    published: list[Any] = []
    monkeypatch.setattr(fleet_health_cards, "publish_after_commit", lambda _db, prev: None)

    async def _no_cards(*_a: Any, **_kw: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(fleet_health_cards, "cancel_past_due_cards_about", _no_cards)
    monkeypatch.setattr(ctem_case_delete, "_publish_handed_cards", lambda _db, answered: published.append(answered))

    async def _armed_timers(_db: Any, _case: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)

    def _bind(rows: list[Any]) -> list[Any]:
        async def _open_items(_db: Any, _case: Any, **_kw: Any) -> list[Any]:
            return list(rows)

        monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
        return published

    return _bind


async def _close(case_id: uuid.UUID, *, ended: str | None = "moved to resolved") -> list[Any]:
    items, _ = await ctem_case_delete.cancel_case_work(
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(id=case_id, validations=[], attack_path=None),
        item_result=close_cancel.CLOSED_ITEM_RESULT.format(case_id=case_id, state="resolved", who="the platform"),
        timer_outcome="cancelled",
        now=NOW,
        ended=ended,
    )
    return items


async def test_a_draft_serving_only_the_closed_case_is_discarded_by_the_desk(case_of: Any) -> None:
    case_id = uuid.uuid4()
    card = _draft_card(case_id)
    published = case_of([card])
    items = await _close(case_id)
    # Not cancelled: the platform answers discard and the card reopens to the desk's Gate answered run.
    assert card not in items
    assert card.status == "open" and card.needs_human is None and card.ask is None
    assert card.blocked_reason is None and card.claimed_by_run_id is None
    answer = card.payload["answer"]
    assert answer["option"] == "B" and answer["label"] == "Discard"
    assert str(case_id) in answer["text"] and "moved to resolved" in answer["text"]
    assert answer["answered_by"] == "the platform" and answer["answered_at"] == NOW.isoformat()
    assert card.description.startswith("2026-12-15 14:00Z: ANSWERED by the platform: [B] Discard")
    # Published as an answer: the desk's answered-only listener hears it.
    assert published == [{card.id: "blocked"}]


async def test_a_draft_serving_another_open_case_keeps_its_card(case_of: Any) -> None:
    case_id, other = uuid.uuid4(), uuid.uuid4()
    card = _draft_card(case_id, ctem_case_ids=[str(case_id), str(other)])
    published = case_of([card])
    items = await _close(case_id)
    assert card not in items
    assert card.status == "blocked" and card.needs_human is True and card.result is None
    # The other case still lists it: its pending decisions read payload.ctem_case_id.
    assert card.payload["ctem_case_id"] == str(other)
    assert card.payload["ctem_case_ids"] == [str(other)]
    assert card.payload["closed_ctem_case_ids"] == [str(case_id)]
    context = card.ask["context"]
    # #6185: what the desk wrote opens the card, the platform's line follows it.
    subject, line = context.splitlines()
    assert subject == "The draft holds 3 reports."
    assert line.startswith(f"CTEM case {case_id} was moved to resolved: its content in this draft is flagged")
    assert f"CTEM case {other}" in line
    assert "answer" not in card.payload
    assert published == [{}]


async def test_a_draft_serving_the_standing_case_keeps_its_card(case_of: Any) -> None:
    case_id = uuid.uuid4()
    card = _draft_card(case_id, standing_case_id="case--1234")
    case_of([card])
    await _close(case_id)
    assert card.status == "blocked" and card.needs_human is True
    assert "ctem_case_id" not in card.payload and card.payload["ctem_case_ids"] == []
    assert "the PIR standing case case--1234" in card.ask["context"]


async def test_a_platform_cancelled_item_never_keeps_a_stale_blocked_reason(case_of: Any) -> None:
    case_id = uuid.uuid4()
    gate = _row(f"ctem:validation:{case_id}")
    case_of([gate])
    items = await _close(case_id)
    assert items == [gate] and gate.status == "cancelled" and gate.needs_human is False
    assert gate.blocked_reason is None
    assert str(case_id) in gate.result and "resolved" in gate.result


async def test_a_bulk_cancel_without_an_end_still_cancels_the_card(case_of: Any) -> None:
    # A merge (#4379) or a purge names no end: unchanged, its own result decides.
    case_id = uuid.uuid4()
    card = _draft_card(case_id)
    case_of([card])
    items = await _close(case_id, ended=None)
    assert items == [card] and card.status == "cancelled" and card.blocked_reason is None


async def test_a_card_no_longer_waiting_is_cancelled_as_before(case_of: Any) -> None:
    case_id = uuid.uuid4()
    card = _draft_card(case_id)
    card.needs_human = None
    case_of([card])
    items = await _close(case_id)
    assert items == [card] and card.status == "cancelled"


def test_the_discard_path_names_the_platform_answer_and_the_closed_cases() -> None:
    seeded = next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == ORCHESTRATOR and a["name"] == GATE_ANSWERED)
    flat = seeded["prompt"].replace("\n", " ")
    assert "or the platform's when the only case the draft served closed" in flat
    assert "payload lists closed_ctem_case_ids" in flat


def test_the_close_and_the_delete_hand_the_cards_over() -> None:
    import inspect

    assert 'ended=f"moved to {state}"' in inspect.getsource(close_cancel.cancel_on_close)
    assert 'ended="deleted"' in inspect.getsource(ctem_case_delete)


def test_the_retired_asset_and_proposed_close_resolves_hand_the_cards_over() -> None:
    # _cancel_decisions serves the sweep's retired-asset resolve and apply_proposed_close (#5660 review).
    import inspect

    from app.services.ctem.cases import case_asset_retire as ctem_case_asset_retire

    assert 'ended="moved to resolved"' in inspect.getsource(ctem_case_asset_retire._cancel_decisions)
