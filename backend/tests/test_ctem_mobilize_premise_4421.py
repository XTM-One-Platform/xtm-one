"""A Mobilize decision filed under a ticketing setting re-reads it (#4421).

``services/ctem_mobilize_premise.py`` with the fakes of ``test_ctem_ticketing``:
the premise recorded at the filing, a Re-check (and the sweep) after the owner
moved ``create_on`` from manual to ``mobilize_p1_p2`` opens the ticket once and
cancels the card with a note naming the change; a case the new rule still does
not cover keeps its card; a ticket a person recorded meanwhile is adopted, never
duplicated.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_mobilize_premise as premise
from app.services import ctem_ticketing as tk
from app.services.organization_context import TicketingSync
from tests.test_ctem_ticketing import NOW, FakeAdapter, _case


class _Db:
    def __init__(self, cases) -> None:
        self.cases = {c.id: c for c in cases}
        self.added: list[object] = []
        self.items: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def get(self, _model, ident, **_kw):
        return self.cases.get(ident)

    @asynccontextmanager
    async def begin_nested(self):
        yield self

    async def execute(self, _statement):
        items = list(self.items)
        return SimpleNamespace(
            all=lambda: [],
            scalar=lambda: 0,
            scalars=lambda: iter(items),
        )


def _item(case, *, payload=None, description="", status="blocked"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"ctem:f1:case-mobilize:{case.id}",
        status=status,
        needs_human=True,
        title="Open the ticket of this case by hand",
        description=description,
        blocked_reason=None,
        ask={"question": "Open the ticket?", "context": ""},
        payload=payload or {},
        completed_at=None,
        last_activity_at=None,
        result=None,
    )


@pytest.fixture
def world(monkeypatch):
    from app.services import organization_context as oc

    org = uuid.uuid4()
    state = {"create_on": "manual"}
    adapter = FakeAdapter()

    def _row():
        return SimpleNamespace(
            organization_id=org,
            profile={"ticketing": {"integration": "i", "project": "ITS", "sync": {"create_on": state["create_on"]}}},
        )

    async def _current(db, organization_id=None):
        return _row()

    async def _adapter(db, profile):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    return SimpleNamespace(org=org, state=state, adapter=adapter)


def test_the_premise_is_the_refusal_of_the_settings():
    case = _case(severity="P1")
    assert premise.premise_of(case, TicketingSync(create_on="manual")) == {
        "create_on": "manual",
        "refusal": tk.REFUSED_MANUAL,
    }
    assert premise.premise_of(case, TicketingSync(create_on="mobilize_p1_p2")) is None
    p3 = _case(severity="P3")
    assert premise.premise_of(p3, TicketingSync(create_on="mobilize_p1_p2"))["refusal"] == tk.REFUSED_SEVERITY


@pytest.mark.asyncio
async def test_the_filing_records_the_premise_of_a_mobilize_decision(world):
    case = _case(organization_id=world.org, severity="P1")
    db = _Db([case])
    key = f"ctem:f1:case-mobilize:{case.id}"
    assert (await premise.with_ticketing_premise(db, key, {}))[premise.PREMISE_KEY] == {
        "create_on": "manual",
        "refusal": tk.REFUSED_MANUAL,
    }
    # Another decision, or a setting that does not refuse, is left as given.
    assert await premise.with_ticketing_premise(db, f"ctem:review:{case.id}", {"a": 1}) == {"a": 1}
    world.state["create_on"] = "mobilize_p1_p2"
    assert await premise.with_ticketing_premise(db, key, {"a": 1}) == {"a": 1}


@pytest.mark.asyncio
async def test_recheck_after_the_setting_changed_opens_one_ticket_and_cancels_the_card(world):
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    db = _Db([case])
    item = _item(case, payload={premise.PREMISE_KEY: {"create_on": "manual", "refusal": tk.REFUSED_MANUAL}})
    # Same setting: the card is still accurate and nothing is written.
    assert (await premise.recheck(db, item, now=NOW))["outcome"] == "still_refused"
    assert item.status == "blocked" and world.adapter.created == 0
    world.state["create_on"] = "mobilize_p1_p2"
    outcome = await premise.recheck(db, item, now=NOW)
    assert outcome == {"outcome": "lifted", "ticket": "ITS-1"}
    assert world.adapter.created == 1 and tk.managed_ticket(case)["key"] == "ITS-1"
    assert item.status == "cancelled" and item.needs_human is False and "ITS-1" in item.result
    assert "automatic for P1 and P2 cases" in item.description and "was manual" in item.description
    notes = [e for e in db.added if isinstance(e, CtemCaseEvent) and e.kind == "note"]
    assert len(notes) == 1 and "Ticketing settings changed" in notes[0].reason
    # A replay on a cancelled card opens nothing more.
    assert (await premise.recheck(db, item, now=NOW))["outcome"] == "not_mobilize"
    assert world.adapter.created == 1


@pytest.mark.asyncio
async def test_a_severity_the_new_rule_does_not_cover_keeps_the_card_unchanged(world):
    case = _case(organization_id=world.org, severity="P3", state="waiting_decision")
    item = _item(case, payload={premise.PREMISE_KEY: {"create_on": "manual", "refusal": tk.REFUSED_MANUAL}})
    world.state["create_on"] = "mobilize_p1_p2"
    before = item.description
    assert (await premise.recheck(_Db([case]), item, now=NOW))["outcome"] == "still_refused"
    assert item.status == "blocked" and item.description == before and world.adapter.created == 0


@pytest.mark.asyncio
async def test_a_ticket_a_person_recorded_meanwhile_is_adopted_never_duplicated(world):
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    world.adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u", status="open", external_status="To Do")
    case.tickets = [{"integration": "i", "key": "ITS-9", "url": "u", "status": "open", "at": NOW.isoformat()}]
    item = _item(case, description="The settings answered create_on_manual: open the ticket by hand.")
    world.state["create_on"] = "mobilize_p1_p2"
    outcome = await premise.recheck(_Db([case]), item, now=NOW)
    assert outcome == {"outcome": "lifted", "ticket": "ITS-9"} and world.adapter.created == 0
    assert item.status == "cancelled"


@pytest.mark.asyncio
async def test_the_sweep_acts_without_a_recheck_and_skips_cards_without_premise(world):
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    other = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    db = _Db([case, other])
    filed = _item(case, payload={premise.PREMISE_KEY: {"create_on": "manual", "refusal": tk.REFUSED_MANUAL}})
    plain = _item(other)
    db.items = [filed, plain]
    world.state["create_on"] = "mobilize_p1_p2"
    counts = await premise.sweep(db, now=NOW)
    assert counts == {"read": 1, "lifted": 1, "still_refused": 0, "errors": 0}
    assert filed.status == "cancelled" and plain.status == "blocked" and world.adapter.created == 1
