"""A Mobilize decision filed under a ticketing setting re-reads it (#4421, #5149).

``services/ctem/ticketing/mobilize_premise.py`` with the fakes of ``test_ctem_ticketing``.
#5149 removed ``create_on``: no premise is recorded any more, and a decision
filed under an old premise (``create_on`` manual) is lifted at its next Re-check
or sweep: the ticket opens once and the card is cancelled with a note naming the
rule in force; a ticket a person recorded meanwhile is adopted, never duplicated.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.ticketing import mobilize_premise as premise
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticketing import NOW, FakeAdapter, _case

#: The premise a decision filed before #5149 carries.
_OLD = {"create_on": "manual", "refusal": "create_on_manual"}


class _Db:
    def __init__(self, cases) -> None:
        self.cases = {c.id: c for c in cases}
        self.added: list[object] = []
        self.items: list[object] = []
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    def add(self, row: object) -> None:
        self.added.append(row)

    async def get(self, _model, ident, **_kw):
        items = {getattr(i, "id", None): i for i in self.items}
        return self.cases.get(ident) or items.get(ident)

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def execute(self, _statement):
        items = list(self.items)
        return SimpleNamespace(
            all=lambda: [],
            scalar=lambda: 0,
            scalars=lambda: _Scalars(items),
        )


class _Scalars(list):
    """A ``ScalarResult`` stand-in: iterable like the old fake and with ``all()`` like SQLAlchemy's (#4974)."""

    def all(self) -> list[object]:
        return list(self)


def _item(case: Any, *, payload: dict[str, Any] | None = None, description: str = "", status: str = "blocked") -> Any:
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
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    adapter = FakeAdapter()

    # A behaviour saved before #5149 still carries create_on: it reads, the key dropped.
    default = tb.Behavior(
        id=tb.DEFAULT_ID,
        row_id=uuid.uuid4(),
        name=tb.DEFAULT_NAME,
        is_default=True,
        integration="i",
        project="ITS",
        sync=TicketingSync.model_validate({"create_on": "manual"}),
    )

    async def _current(db, organization_id=None):
        return SimpleNamespace(organization_id=org)

    async def _load(db, organization_id):
        return tb.TicketBehaviors(default_behavior=default)

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    return SimpleNamespace(org=org, adapter=adapter)


def test_no_premise_is_recorded_since_create_on_is_gone() -> None:
    assert premise.premise_of(_case(severity="P1"), TicketingSync()) is None
    assert premise.premise_of(_case(severity="P3"), TicketingSync()) is None
    # A saved profile with the removed key parses (#5149).
    assert TicketingSync.model_validate({"create_on": "manual"}) == TicketingSync()


@pytest.mark.asyncio
async def test_the_filing_leaves_the_payload_as_given(world: Any) -> None:
    case = _case(organization_id=world.org, severity="P1")
    db = _Db([case])
    key = f"ctem:f1:case-mobilize:{case.id}"
    assert await premise.with_ticketing_premise(db, key, {"a": 1}) == {"a": 1}
    assert await premise.with_ticketing_premise(db, f"ctem:review:{case.id}", {"a": 1}) == {"a": 1}


@pytest.mark.asyncio
async def test_recheck_of_an_old_premise_opens_one_ticket_and_cancels_the_card(world: Any) -> None:
    case = _case(organization_id=world.org, severity="P3", state="waiting_decision")
    db = _Db([case])
    item = _item(case, payload={premise.PREMISE_KEY: dict(_OLD)})
    outcome = await premise.recheck(db, item, now=NOW)
    assert outcome == {"outcome": "lifted", "ticket": "ITS-1"}
    assert world.adapter.created == 1 and tk.managed_ticket(case)["key"] == "ITS-1"
    assert item.status == "cancelled" and item.needs_human is False and "ITS-1" in item.result
    assert premise.NO_RULE in item.description and "was manual" in item.description
    notes = [e for e in db.added if isinstance(e, CtemCaseEvent) and e.kind == "note"]
    assert len(notes) == 1 and "Ticketing settings changed" in notes[0].reason
    # A replay on a cancelled card opens nothing more.
    assert (await premise.recheck(db, item, now=NOW))["outcome"] == "not_mobilize"
    assert world.adapter.created == 1


@pytest.mark.asyncio
async def test_a_ticket_a_person_recorded_meanwhile_is_adopted_never_duplicated(world):
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    world.adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u", status="open", external_status="To Do")
    case.tickets = [{"integration": "i", "key": "ITS-9", "url": "u", "status": "open", "at": NOW.isoformat()}]
    item = _item(case, payload={premise.PREMISE_KEY: dict(_OLD)})
    outcome = await premise.recheck(_Db([case]), item, now=NOW)
    assert outcome == {"outcome": "lifted", "ticket": "ITS-9"} and world.adapter.created == 0
    assert item.status == "cancelled"


@pytest.mark.asyncio
async def test_the_sweep_acts_without_a_recheck_and_skips_cards_without_premise(world):
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    other = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    db = _Db([case, other])
    filed = _item(case, payload={premise.PREMISE_KEY: dict(_OLD)})
    plain = _item(other)
    db.items = [filed, plain]
    counts = await premise.sweep(db, now=NOW)
    assert counts == {"read": 1, "lifted": 1, "still_refused": 0, "errors": 0, "deferred": 0}
    assert filed.status == "cancelled" and plain.status == "blocked" and world.adapter.created == 1
    # One commit before the tracker is called (#6871), one per decision read: a later failure never rolls back a
    # created ticket.
    assert db.commits == 2


@pytest.mark.asyncio
async def test_a_decision_that_fails_is_rolled_back_and_the_sweep_goes_on(world: Any, monkeypatch: Any) -> None:
    """#6871: no savepoint, the creation commits. A failure rolls the session back, the next decision is read again."""
    cases = [_case(organization_id=world.org, severity="P1", state="waiting_decision") for _ in range(2)]
    db = _Db(cases)
    db.items = [_item(c, payload={premise.PREMISE_KEY: dict(_OLD)}) for c in cases]
    sync_one = tk.sync_one

    async def _fails_once(session: Any, case: Any, **kwargs: Any) -> Any:
        if case is cases[0]:
            raise RuntimeError("the connection was cut")
        return await sync_one(session, case, **kwargs)

    monkeypatch.setattr(tk, "sync_one", _fails_once)
    counts = await premise.sweep(db, now=NOW)
    assert counts == {"read": 2, "lifted": 1, "still_refused": 0, "errors": 1, "deferred": 0}
    assert db.rollbacks == 1 and world.adapter.created == 1


def test_a_premise_is_never_inferred_from_the_text_of_the_card() -> None:
    case = _case(severity="P1")
    quoted = _item(case, description="A note quoting create_on_manual and keep ticket creation manual.")
    assert premise.filed_premise(quoted) is None


def test_the_sweep_query_selects_only_cards_with_a_premise_least_recently_checked_first() -> None:
    from sqlalchemy.dialects import postgresql

    compiled = premise.open_mobilize_decisions_query().compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    sql, params = str(compiled), [str(v) for v in compiled.params.values()]
    assert "ticketing_premise" in " ".join(params) and any("refusal" in p for p in params)
    assert any("checked_at" in p for p in params)
    assert "IS NOT NULL" in sql and "NULLS FIRST" in sql and "LIMIT" in sql


@pytest.mark.asyncio
async def test_the_sweep_stamps_a_card_it_leaves_so_the_next_sweep_moves_on(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(organization_id=world.org, severity="P3", state="waiting_decision")
    db = _Db([case])
    item = _item(case, payload={premise.PREMISE_KEY: dict(_OLD)})
    db.items = [item]
    monkeypatch.setattr(tk, "pending_creation", lambda _case: {"next_retry_at": "later"})
    monkeypatch.setattr(tk, "retry_due", lambda _ticket, _now: False)
    counts = await premise.sweep(db, now=NOW)
    assert counts["lifted"] == 0 and item.status == "blocked"
    recorded = item.payload[premise.PREMISE_KEY]
    assert recorded["checked_at"] == NOW.isoformat() and recorded["refusal"] == _OLD["refusal"]


@pytest.mark.asyncio
async def test_the_sweep_stops_at_the_pass_deadline(world: Any) -> None:
    cases = [_case(organization_id=world.org, severity="P1", state="waiting_decision") for _ in range(2)]
    db = _Db(cases)
    db.items = [_item(c, payload={premise.PREMISE_KEY: dict(_OLD)}) for c in cases]
    counts = await premise.sweep(db, now=NOW, deadline=0.0)
    assert counts["deferred"] == 2 and counts["read"] == 0 and world.adapter.created == 0
    assert all(getattr(i, "status", None) == "blocked" for i in db.items)


@pytest.mark.asyncio
async def test_a_failed_creation_waits_for_its_retry_back_off(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(organization_id=world.org, severity="P1", state="waiting_decision")
    item = _item(case, payload={premise.PREMISE_KEY: dict(_OLD)})
    monkeypatch.setattr(tk, "pending_creation", lambda _case: {"next_retry_at": "later"})
    monkeypatch.setattr(tk, "retry_due", lambda _ticket, _now: False)
    assert (await premise.recheck(_Db([case]), item, now=NOW))["outcome"] == "backoff"
    assert world.adapter.created == 0 and item.status == "blocked"
