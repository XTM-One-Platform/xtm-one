# SPDX-License-Identifier: Apache-2.0
"""#6225 (reopened): the team-routed sync reads the tickets a case follows, as the single-target sync does.

The reported case: a P1 KEV case owned by a team on an organization with a team ticket behaviour. Its own
ticket was relinked onto a shared one; the ticket the relink retired went Done in the tracker and the case
never heard of it, because ``sync_case_routed`` (``sync_cases`` and ``sync_one`` on a routed organization)
read only the managed tickets.

- A followed ticket (a relink with a key) and a ticket a relink retired before the fix are read on every
  routed pass, with the adapter of the behaviour they belong to: Done reaches the case, the re-test is asked,
  ``retired_at`` is dropped and the ticket is followed. A second pass adds nothing.
- A followed ticket that cannot be read keeps its status and says so on its sync record and in the notes.
"""

# The fakes stand in for the session and the adapter, as in the #3174 and #5620 tests.
# mypy: disable-error-code="arg-type, attr-defined, index"
from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.ctem.core import case_tickets
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.scoping import pending_events
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from tests.test_ctem_ticketing import NOW, SYNC, FakeSession, _case, _SyncSession
from tests.test_ctem_ticketing_relink_3174 import _GoneAdapter

TEAM = str(uuid.uuid4())


def _routed() -> tb.TicketBehaviors:
    default = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name="Default", is_default=True, integration="i", project="ITS"
    )
    team = tb.Behavior(
        id="net", row_id=uuid.uuid4(), name="net", is_default=False, owner_group=TEAM, integration="j", project="N"
    )
    return tb.TicketBehaviors(default_behavior=default, teams=(team,))


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> _GoneAdapter:
    fake = _GoneAdapter()

    async def _adapter_for(db: Any, *, target: Any = None, repository: str = "") -> Any:
        return fake

    async def _facts(db: Any, case: Any) -> list[tt.AssetFacts]:
        return [tt.AssetFacts("host-1")]

    async def _no_gate(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    monkeypatch.setattr(tt, "case_asset_facts", _facts)
    monkeypatch.setattr(ctem_gate_order, "waits_on_gate", _no_gate)
    return fake


def _entry(case: Any, key: str) -> dict[str, Any]:
    return next(t for t in case.tickets if t["key"] == key)


async def _relinked(adapter: _GoneAdapter, *, legacy: bool) -> Any:
    """A case whose ticket ITS-1 was relinked onto the shared ITS-9: followed, or retired as before the fix."""
    case = _case()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="in_progress", external_status="Doing")
    await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW, replace=legacy)
    if legacy:
        # The record the relink left before #6225: ITS-1 retired while still in flight.
        case.tickets = [
            {**t, "status": "in_progress", "sync": {k: v for k, v in t["sync"].items() if k != "relink_retired"}}
            if t["key"] == "ITS-1"
            else t
            for t in case.tickets
        ]
        assert case_tickets.is_retired(_entry(case, "ITS-1"))
    assert [t["key"] for t in tk.followed_tickets(case)] == ["ITS-1"]
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u1", status="done", external_status="Done")
    return case


def _its1_events(db: FakeSession) -> list[tuple[str, str]]:
    return [
        (e.kind, e.evidence)
        for e in db.added
        if getattr(e, "kind", None) in ("ticket", "retest_requested") and getattr(e, "evidence", "") == "i:ITS-1"
    ]


def _assert_done_reached(case: Any, db: FakeSession) -> None:
    old = _entry(case, "ITS-1")
    assert old["status"] == "done" and not case_tickets.is_retired(old) and old["sync"]["followed"] is True
    assert "retired_at" not in old["sync"]
    assert _its1_events(db) == [("ticket", "i:ITS-1"), ("retest_requested", "i:ITS-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_the_routed_pass_reads_a_followed_ticket_and_its_done_reaches_the_case(
    adapter: _GoneAdapter, legacy: bool
) -> None:
    case = await _relinked(adapter, legacy=legacy)
    db, events = FakeSession(), pending_events.PendingEvents()

    outcome = await tk.sync_case_routed(db, case, _routed(), events=events, now=NOW)

    _assert_done_reached(case, db)
    assert any("ITS-1 is done" in n for n in outcome.notes)
    # The shared ticket stays the managed one, read on the same pass.
    assert tk.managed_ticket(case)["key"] == "ITS-9"
    # A second pass with nothing moved adds nothing for the followed ticket.
    again = FakeSession()
    await tk.sync_case_routed(again, case, _routed(), events=events, now=NOW)
    assert _its1_events(again) == []


def _routed_organization(monkeypatch: pytest.MonkeyPatch, case: Any) -> None:
    from app.services.organization import profile as oc

    row = type("V", (), {"organization_id": case.organization_id})()

    async def _current(db: Any, organization_id: Any = None) -> Any:
        return row

    async def _load(db: Any, organization_id: Any) -> tb.TicketBehaviors:
        return _routed()

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tb, "load", _load)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_the_scheduled_pass_on_a_routed_organization_reads_the_followed_ticket(
    adapter: _GoneAdapter, legacy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _relinked(adapter, legacy=legacy)
    _routed_organization(monkeypatch, case)

    db = _SyncSession([case])
    await ticket_sync.sync_cases(db, events=pending_events.PendingEvents(), now=NOW)

    _assert_done_reached(case, db)
    again = _SyncSession([case])
    await ticket_sync.sync_cases(again, events=pending_events.PendingEvents(), now=NOW)
    assert _its1_events(again) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_sync_one_on_a_routed_organization_reads_the_followed_ticket(
    adapter: _GoneAdapter, legacy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _relinked(adapter, legacy=legacy)
    _routed_organization(monkeypatch, case)
    db = FakeSession()

    answer = await tk.sync_one(db, case, events=pending_events.PendingEvents(), now=NOW)

    assert answer["connected"] is True
    _assert_done_reached(case, db)


@pytest.mark.asyncio
async def test_a_followed_ticket_that_cannot_be_read_says_so_on_the_case(adapter: _GoneAdapter) -> None:
    case = await _relinked(adapter, legacy=False)
    adapter.delete("ITS-1")
    db = FakeSession()

    outcome = await tk.sync_case_routed(db, case, _routed(), now=NOW)

    old = _entry(case, "ITS-1")
    assert old["status"] == "open" and old["sync"]["state"] == "out_of_date"
    assert "no longer exists" in old["sync"]["error"] and old["sync"]["fix_code"] == "relink_case"
    assert any("ITS-1 could not be read" in n for n in outcome.notes)
    assert _its1_events(db) == []
    # Readable again: the next pass clears the error and the Done reaches the case.
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u1", status="done", external_status="Done")
    later = FakeSession()
    await tk.sync_case_routed(later, case, _routed(), now=NOW)
    old = _entry(case, "ITS-1")
    assert old["status"] == "done" and old["sync"]["state"] == "in_sync" and "error" not in old["sync"]


@pytest.mark.asyncio
async def test_a_followed_ticket_whose_behavior_is_gone_is_named_not_read(adapter: _GoneAdapter) -> None:
    case = await _relinked(adapter, legacy=False)
    case.tickets = [{**t, "sync": {**t["sync"], "target": "gone"}} if t.get("sync") else t for t in case.tickets]
    assert [t["key"] for t in tk.followed_tickets(case)] == ["ITS-1"]

    notes = await tk.pull_followed_tickets_routed(FakeSession(), case, _routed(), now=NOW)

    assert _entry(case, "ITS-1")["status"] == "open"
    assert any("ITS-1 was not read" in n and "'gone'" in n for n in notes)
