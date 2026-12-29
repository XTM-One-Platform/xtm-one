"""A breached case SLA is never the remediation card's deadline, and both surfaces read one deadline (#4975)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.decisions import case_gate_records as gates
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.decisions import remediation_decision as rd
from app.services.decision_ask import ask_with_due_deadline

NOW = datetime(2026, 12, 11, 11, 29, tzinfo=UTC)
_CASE = "0b6f5a52-7c1e-4d3a-9f53-3c7e1d2a9b10"


def _options() -> list[rd.RemediationOption]:
    return rd.parse_options([{"key": "A", "label": "Upgrade"}, {"key": "B", "label": "Accept the risk"}])


def test_a_future_sla_stays_the_deadline() -> None:
    due = NOW + timedelta(hours=6)
    ask = rd.decision_ask(
        "Chrome", _options(), "A", figures=False, reason="the gate waits", severity="P1", sla_due_at=due, now=NOW
    )
    assert ask["deadline"] == due.isoformat()
    assert "SLA breached" not in ask["context"]


def test_a_breached_sla_gives_a_forward_deadline_and_says_so() -> None:
    breached = datetime(2026, 12, 3, 10, 38, tzinfo=UTC)
    ask = rd.decision_ask(
        "Chrome", _options(), "A", figures=False, reason="the gate waits", severity="P2", sla_due_at=breached, now=NOW
    )
    assert datetime.fromisoformat(ask["deadline"]) == NOW + timedelta(hours=72)
    assert datetime.fromisoformat(ask["deadline"]) > NOW
    assert ask["context"].startswith("P2 case. SLA breached on 2026-12-03. The remediation decision waits")


def test_a_breached_sla_without_a_known_severity_leaves_no_past_deadline() -> None:
    breached = (NOW - timedelta(days=2)).isoformat()
    ask = rd.decision_ask(
        "Chrome", _options(), "A", figures=False, reason="the gate waits", sla_due_at=breached, now=NOW
    )
    assert "deadline" not in ask
    assert "SLA breached on 2026-12-09" in ask["context"]


def test_decision_deadline_reads_text_and_naive_dates() -> None:
    assert rd.decision_deadline(None, "P1", now=NOW) == (None, None)
    assert rd.decision_deadline("not a date", "P1", now=NOW) == (None, None)
    ahead = datetime(2026, 12, 12, 9, 0)
    assert rd.decision_deadline(ahead, "P1", now=NOW) == (ahead.replace(tzinfo=UTC), None)
    deadline, breached = rd.decision_deadline("2026-12-01T00:00:00Z", "p1", now=NOW)
    assert deadline == NOW + timedelta(hours=24) and breached == datetime(2026, 12, 1, tzinfo=UTC)


def test_a_later_due_date_keeps_the_forward_deadline_on_the_card() -> None:
    breached = datetime(2026, 12, 3, 10, 38, tzinfo=UTC)
    ask = rd.decision_ask(
        "Chrome", _options(), "A", figures=False, reason="the gate waits", severity="P1", sla_due_at=breached, now=NOW
    )
    kept, warning = ask_with_due_deadline(ask, NOW + timedelta(days=4))
    assert kept["deadline"] == ask["deadline"] and warning is not None


async def test_pending_decisions_and_the_gate_record_read_the_card_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import work_item as work_item_service

    card = (NOW + timedelta(hours=24)).isoformat()
    item: dict[str, Any] = {
        "id": "r1",
        "correlation_key": f"ctem:remediation:{_CASE}",
        "title": "Remediation decision: Chrome",
        "needs_human": True,
        "due_at": (NOW + timedelta(days=4)).isoformat(),
        "ask": {"deadline": card},
        "created_at": NOW.isoformat(),
    }

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        return [item] if kwargs.get("correlation_key_prefix") == "ctem:" else []

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    pending = await order.pending_decisions(_CASE, user_id="u1")
    assert [p["deadline"] for p in pending] == [card]
    entry = gates._open_entry("ctem.remediation.decision", item, {})
    assert entry["decision"]["deadline"] == card


def test_an_item_without_an_ask_deadline_falls_back_to_its_due_date() -> None:
    due = (NOW + timedelta(days=1)).isoformat()
    assert order.decision_deadline_of({"due_at": due, "ask": {}}) == due
    assert order.decision_deadline_of({"due_at": due, "ask": None}) == due
