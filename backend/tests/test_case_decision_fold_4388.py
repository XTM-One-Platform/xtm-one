"""One person, one open decision per CTEM case (#4388).

Unit tests of the pure parts; the database paths (fold at create, the past_due note,
the weekly finding, the upgrade repair) run in CI's PostgreSQL suites.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services import work_item_case_decision_fold as fold
from app.services.fleets import fleet_past_due_trigger
from app.services.integration_event_filters import payload_filter_reason

NOW = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)


def test_the_overdue_listener_leaves_items_behind_their_case_decision_out():
    flt = fleet_past_due_trigger()["filter"]
    assert payload_filter_reason({"needs_human": False, "waits_on_case_decision": True}, flt) is not None
    assert payload_filter_reason({"needs_human": False, "waits_on_case_decision": False}, flt) is None
    # A payload raised before the field existed still reaches the listener (unchanged behaviour).
    assert payload_filter_reason({"needs_human": False}, flt) is None


def test_ctem_gates_are_never_folded():
    assert fold.is_ctem_gate("ctem:remediation:abc")
    assert not fold.is_ctem_gate("sla-brief:abc")
    assert not fold.is_ctem_gate("fleet-health:f:past_due:i")
    assert not fold.is_ctem_gate(None)


def test_uuids_in_key_in_order_once():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert fold.uuids_in_key(f"sla-brief:{a}:{b}:{a}") == [a, b]
    assert fold.uuids_in_key("no-id") == []


def test_person_is_the_recipient_else_the_user():
    p, u = uuid.uuid4(), uuid.uuid4()
    assert fold.person_of(SimpleNamespace(waits_for_user_id=p, user_id=u)) == p
    assert fold.person_of(SimpleNamespace(waits_for_user_id=None, user_id=u)) == u


def test_fold_note_names_the_key_and_caps_the_text():
    note = fold.fold_note("SLA briefing", "x" * 5000, "sla-brief:abc")
    assert "sla-brief:abc" in note and "#4388" in note
    assert len(note) < fold.NOTE_CAP + 300


def test_past_due_note_once_per_item_and_due_date():
    decision = SimpleNamespace(id=uuid.uuid4(), payload={}, description="brief", last_activity_at=None)
    item = SimpleNamespace(id=uuid.uuid4())
    assert fold.note_past_due_on_decision(decision, item, "2026-12-01T00:00:00+00:00", NOW)
    assert not fold.note_past_due_on_decision(decision, item, "2026-12-01T00:00:00+00:00", NOW)
    assert decision.description.count("past its due date") == 1
    assert fold.note_past_due_on_decision(decision, item, "2026-12-05T00:00:00+00:00", NOW)


def test_platform_cancel_is_not_a_persons_cancel():
    card = SimpleNamespace(payload={"a": 1}, status="blocked", needs_human=True, ask={"q": 1})
    fold.platform_cancel(card, "why", NOW)
    assert card.status == "cancelled" and card.needs_human is None and card.ask is None
    assert fold.is_platform_cancel(card.payload) and card.payload["a"] == 1
    assert not fold.is_platform_cancel({"a": 1})


def test_sla_framing_and_active_ticket():
    assert fold.has_sla_framing(SimpleNamespace(title="SLA breached: decide remediation", ask=None))
    assert fold.has_sla_framing(SimpleNamespace(title="Decide", ask={"question": "Missed deadline on case"}))
    assert not fold.has_sla_framing(SimpleNamespace(title="Decide the remediation", ask={"question": "Patch?"}))
    assert fold.active_ticket([{"key": "T-1", "status": "done"}, {"key": "T-2", "status": "open"}])["key"] == "T-2"
    assert fold.active_ticket([{"key": "T-1", "status": "done"}]) is None
    assert fold.active_ticket(None) is None


def test_the_sla_repair_needs_a_decision_filed_at_or_after_the_breach() -> None:
    breach = datetime(2026, 12, 1, tzinfo=UTC)
    case = SimpleNamespace(sla_breached_at=breach)
    assert fold.filed_by_breach(SimpleNamespace(created_at=breach), case)
    assert fold.filed_by_breach(SimpleNamespace(created_at=datetime(2026, 12, 2)), case)
    # An "overdue" title on a decision the case had before its breach is not an SLA re-file.
    assert not fold.filed_by_breach(SimpleNamespace(created_at=datetime(2026, 11, 30, tzinfo=UTC)), case)
    assert not fold.filed_by_breach(SimpleNamespace(created_at=breach), SimpleNamespace(sla_breached_at=None))


async def _never_refiled(db: object, key: object, case_id: object) -> None:
    return None


async def test_a_refiled_card_key_leaves_one_note(monkeypatch: pytest.MonkeyPatch) -> None:
    person, case_id = uuid.uuid4(), uuid.uuid4()
    decision = SimpleNamespace(
        id=uuid.uuid4(), payload={}, description="brief", last_activity_at=None, waits_for_user_id=person
    )

    async def case_of_key(db: object, key: object, payload: object = None) -> uuid.UUID:
        return case_id

    async def is_open(db: object, cid: uuid.UUID) -> bool:
        return True

    async def decisions(db: object, cid: uuid.UUID) -> list[object]:
        return [decision]

    monkeypatch.setattr(fold, "case_of_key", case_of_key)
    monkeypatch.setattr(fold, "_case_is_open", is_open)
    monkeypatch.setattr(fold, "open_case_decisions", decisions)
    monkeypatch.setattr(fold, "note_line", lambda text_, now: text_)
    monkeypatch.setattr(fold, "_refiled_before", _never_refiled)
    key = f"sla-brief:{case_id}"
    first = await fold.fold_into_open_decision(
        None, key=key, payload=None, title="SLA briefing", description="one", person=person, now=NOW
    )
    second = await fold.fold_into_open_decision(
        None, key=key, payload=None, title="SLA briefing", description="two", person=person, now=NOW
    )
    assert first is not None and first.note and second is not None and second.note is None
    assert first.decision_id == second.decision_id == decision.id
    assert decision.description.count("Folded into this decision") == 1
    assert decision.payload[fold.FOLDED_KEYS_KEY] == [f"sla-brief:{case_id}"]
