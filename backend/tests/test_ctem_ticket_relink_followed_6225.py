# SPDX-License-Identifier: Apache-2.0
"""#6225: a relink onto another live ticket keeps the case's own live ticket followed.

- A relink with a key retires the managed ticket only when it is gone (unreadable, cancelled,
  closed by its owner) or on an explicit replace; otherwise it stays followed status-only.
- A followed ticket that reaches Done asks the re-test of the assets it covers.
- A ticket a relink retired before the fix, still in flight at its last pull, is read again.
"""

# The fakes stand in for the session and the adapter, as in the #3174 relink tests.
# mypy: disable-error-code="arg-type, attr-defined"
from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.cases import ticket_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.ticketing import ticket_state
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, FakeSession, _case
from tests.test_ctem_ticketing_relink_3174 import _case_with_deleted_ticket, _GoneAdapter


async def _case_with_live_ticket_and_shared_b() -> tuple[Any, FakeAdapter]:
    adapter, case = _GoneAdapter(), _case()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="in_progress", external_status="Doing")
    return case, adapter


def _entry(case: Any, key: str) -> dict[str, Any]:
    return next(t for t in case.tickets if t["key"] == key)


@pytest.mark.asyncio
async def test_a_relink_onto_another_ticket_keeps_the_live_one_followed() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)

    assert outcome.action == "relinked" and not outcome.error
    assert tk.managed_ticket(case)["key"] == "ITS-9"  # type: ignore[index]
    old = _entry(case, "ITS-1")
    assert not ticket_state.is_retired(old) and old["sync"]["followed"] is True
    assert [t["key"] for t in tk.followed_tickets(case)] == ["ITS-1"]
    assert any("ITS-1 stays followed" in n for n in outcome.notes)
    assert "relinked_from" not in tk.managed_ticket(case)["sync"]  # type: ignore[index]
    follow_up = tk.ticket_follow_up(case, None, NOW)
    assert follow_up is not None and {r["ticket"] for r in follow_up["tickets"]} == {"ITS-1", "ITS-9"}
    assert tk.has_sync_work(case, NOW)
    # Relinking to the followed ticket again is answered as already linked.
    again = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-1", now=NOW)
    assert again.code == "already_linked"


@pytest.mark.asyncio
async def test_the_followed_ticket_done_reaches_the_case_and_asks_its_retest() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()
    await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u1", status="done", external_status="Done")
    db, events = FakeSession(), pending_events.PendingEvents()

    notes = await tk.pull_followed_tickets(db, case, adapter, SYNC, events=events, now=NOW)

    assert _entry(case, "ITS-1")["status"] == "done"
    assert any("ITS-1 is done" in n for n in notes)
    kinds = [getattr(e, "kind", None) for e in db.added]
    assert "ticket" in kinds and "retest_requested" in kinds
    retest = next(e for e in db.added if getattr(e, "kind", None) == "retest_requested")
    assert retest.evidence == "i:ITS-1"
    # A second read with nothing moved asks nothing again.
    again = FakeSession()
    await tk.pull_followed_tickets(again, case, adapter, SYNC, events=events, now=NOW)
    assert not again.added


@pytest.mark.asyncio
async def test_the_scheduled_sync_reads_the_followed_ticket() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()
    await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u1", status="done", external_status="Done")

    outcome = await tk.sync_case(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)

    assert _entry(case, "ITS-1")["status"] == "done"
    assert any("ITS-1 is done" in n for n in outcome.notes)


@pytest.mark.asyncio
async def test_a_relink_still_retires_a_ticket_that_is_gone() -> None:
    case, adapter = await _case_with_deleted_ticket()
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="open", external_status="To Do")

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)

    old = _entry(case, "ITS-1")
    assert ticket_state.is_retired(old) and old["sync"]["retired_reason"] == "relinked to ITS-9"
    assert tk.followed_tickets(case) == []
    assert any("ITS-1 is retired" in n for n in outcome.notes)


@pytest.mark.asyncio
async def test_an_explicit_replace_retires_the_live_ticket() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()

    await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW, replace=True)

    old = _entry(case, "ITS-1")
    assert ticket_state.is_retired(old) and old["sync"]["retired_reason"] == "relinked to ITS-9"
    assert tk.managed_ticket(case)["sync"]["relinked_from"] == "ITS-1"  # type: ignore[index]
    assert tk.followed_tickets(case) == []


@pytest.mark.asyncio
async def test_a_ticket_retired_by_a_relink_before_the_fix_is_read_again() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()
    # The state the relink left before #6225: ITS-1 retired while in progress, ITS-9 managed.
    tk.retire_ticket(case, _entry(case, "ITS-1"), NOW, reason="relinked to ITS-9")
    case.tickets = [{**t, "status": "in_progress"} if t["key"] == "ITS-1" else t for t in case.tickets]
    ticket_record.record_ticket(
        FakeSession(),
        case,
        integration="i",
        key="ITS-9",
        status="in_progress",
        now=NOW,
        sync={"state": "in_sync", "since": NOW.isoformat(), "provider": "jira", "correlation": "c"},
    )
    assert [t["key"] for t in tk.followed_tickets(case)] == ["ITS-1"]
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u1", status="done", external_status="Done")
    db = FakeSession()

    await tk.pull_followed_tickets(db, case, adapter, SYNC, now=NOW)

    old = _entry(case, "ITS-1")
    assert old["status"] == "done" and not ticket_state.is_retired(old) and old["sync"]["followed"] is True
    assert "retest_requested" in [getattr(e, "kind", None) for e in db.added]


@pytest.mark.asyncio
async def test_an_unreadable_key_keeps_the_ticket_and_follows_nothing() -> None:
    case, adapter = await _case_with_live_ticket_and_shared_b()

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-404", now=NOW)

    assert outcome.code == "key_unreadable"
    assert tk.managed_ticket(case)["key"] == "ITS-1" and tk.followed_tickets(case) == []  # type: ignore[index]
