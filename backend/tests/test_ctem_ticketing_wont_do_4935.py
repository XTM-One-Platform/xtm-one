# SPDX-License-Identifier: Apache-2.0
"""#4935: a ticket closed Won't Do by its owner is cancelled, never re-tested nor reopened; one ticket detaches.

- The Jira resolution is read: Done with resolution "Won't Do" is ``cancelled``, and a status
  named "Won't Do" in the done category too (the cancel names come before the category).
- A ``cancelled`` ticket asks no re-test, is detached (history kept, a case note) and a later
  failed re-test never reopens it; a ref set ``cancelled`` by hand is not overwritten by the pull.
- ``detach_managed_ticket`` / ``sync_one(detach=True)``: no relink, no new ticket; the next sync
  pass neither pulls nor pushes it.
- Every automatic reopen comments the case and the reason; ``on_reopen: off`` reopens nothing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest

from app.integrations.providers.jira import ticketing as jira_tk
from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.core import case_tickets
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, _case
from tests.test_ctem_ticketing import FakeSession as _FakeSession


def FakeSession() -> Any:  # noqa: N802 - the shared fake, typed as the session the code takes
    return _FakeSession()


class _Resp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self.is_success = True
        self.content = b"{}"
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _issue(status: str, category: str, resolution: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {"status": {"name": status, "statusCategory": {"key": category}}, "priority": {}}
    fields["resolution"] = {"name": resolution} if resolution else None
    return {"key": "PRJ-1", "fields": fields}


@pytest.mark.parametrize(
    ("name", "category", "resolution", "expected"),
    [
        ("Done", "done", "Won't Do", "cancelled"),
        ("Done", "done", "Won\u2019t Do", "cancelled"),
        ("Closed", "done", "Declined", "cancelled"),
        ("Done", "done", "Duplicate", "cancelled"),
        ("Done", "done", "Cancelled", "cancelled"),
        ("Won't Do", "done", None, "cancelled"),
        ("Done", "done", "Done", "done"),
        ("Done", "done", None, "done"),
        # A resolution left on an issue moved back to an open status does not cancel it.
        ("To Do", "new", "Won't Do", "open"),
        ("In Progress", "indeterminate", "Won't Do", "in_progress"),
    ],
)
def test_the_resolution_and_the_cancel_names_come_before_the_category(
    name: str, category: str, resolution: str | None, expected: str
) -> None:
    assert jira_tk.issue_status(name, category=category, resolution=resolution or "") == expected


def test_the_resolution_map_reads_a_custom_resolution_and_the_status_map_still_wins() -> None:
    custom = {"Not an IT action": "cancelled"}
    assert (
        jira_tk.issue_status("Done", category="done", resolution="Not an IT action", resolution_map=custom)
        == "cancelled"
    )
    assert (
        jira_tk.issue_status(
            "Done",
            category="done",
            resolution="Won't Do",
            status_map={"Done": "done"},
        )
        == "done"
    )


@pytest.mark.asyncio
async def test_the_jira_adapter_reads_the_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.jira import _common

    asked: list[dict[str, Any]] = []

    async def _request(method: str, url: str, action: str, **kwargs: Any) -> tuple[Any, str]:
        asked.append(kwargs.get("params") or {})
        return _Resp(_issue("Done", "done", "Won't Do")), ""

    monkeypatch.setattr(_common, "jira_request", _request)
    adapter = jira_tk.JiraAdapter("https://jira.example.com", {}, "PRJ")
    remote = await adapter.read_status("PRJ-1")
    assert remote.status == "cancelled"
    assert remote.external_status == "Done (Won't Do)"
    assert any("resolution" in str(p.get("fields") or "") for p in asked)


async def _case_with_ticket() -> tuple[Any, Any, Any]:
    db, adapter, case = FakeSession(), cast(Any, FakeAdapter()), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    return case, adapter, db


def _notes(db: Any) -> list[CtemCaseEvent]:
    return [row for row in db.added if isinstance(row, CtemCaseEvent) and row.kind == "note"]


@pytest.mark.asyncio
async def test_a_wont_do_ticket_asks_no_retest_is_detached_and_a_failed_retest_never_reopens_it() -> None:
    case, adapter, db = await _case_with_ticket()
    adapter.tickets["ITS-1"] = tk.RemoteTicket(
        key="ITS-1", url="u", status="cancelled", external_status="Done (Won't Do)"
    )

    outcome = await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)

    assert not outcome.retest_requested
    assert tk.managed_ticket(case) is None
    kept = next(t for t in case.tickets if t["key"] == "ITS-1")
    assert (
        case_tickets.is_detached(kept)
        and case_tickets.is_retired(kept)
        and "Won't Do" in kept["sync"]["detached_reason"]
    )
    assert any(n.reason == tk.DETACH_NOTE_REASON for n in _notes(db))

    # A later failed re-test: the next sync pass writes nothing on the detached ticket.
    case.validations = [{"result": "failed", "at": (NOW + timedelta(hours=1)).isoformat()}]
    later = NOW + timedelta(hours=2)
    again = await tk.sync_case(FakeSession(), case, adapter, SYNC, integration="jira", now=later)
    assert again.action == "none" and not again.created and not again.updated
    assert adapter.tickets["ITS-1"].status == "cancelled" and adapter.created == 1
    assert not tk.needs_reopen(case, kept)


@pytest.mark.asyncio
async def test_a_ref_set_cancelled_by_hand_is_not_overwritten_by_the_pull() -> None:
    case, adapter, db = await _case_with_ticket()
    case.tickets[0]["status"] = "cancelled"  # record_ctem_case_ticket(status=cancelled)
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="done", external_status="Done")

    outcome = await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)

    assert not outcome.retest_requested
    assert tk.managed_ticket(case) is None
    assert case.tickets[0]["status"] == "cancelled" and case_tickets.is_detached(case.tickets[0])


@pytest.mark.asyncio
async def test_a_case_closed_accepted_risk_keeps_its_cancelled_ticket_synced() -> None:
    case, adapter, db = await _case_with_ticket()
    case.state = "accepted_risk"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    assert adapter.tickets["ITS-1"].status == "cancelled"
    await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)
    # Cancelled by the case, not by its owner: still the managed ticket, reopened if the case reopens.
    assert tk.managed_ticket(case) is not None


@pytest.mark.asyncio
async def test_detach_retires_the_ticket_opens_none_and_the_next_pass_neither_pulls_nor_pushes() -> None:
    case, adapter, db = await _case_with_ticket()

    outcome = tk.detach_managed_ticket(db, case, now=NOW, actor="user-1", reason="not an IT action")

    assert outcome.action == "detached" and outcome.updated
    assert tk.managed_ticket(case) is None and adapter.created == 1
    kept = case.tickets[0]
    assert case_tickets.is_detached(kept) and "not an IT action" in kept["sync"]["detached_reason"]
    assert [n.actor for n in _notes(db) if n.reason == tk.DETACH_NOTE_REASON] == ["user-1"]

    class _Counting(FakeAdapter):
        def __init__(self, inner: Any) -> None:
            super().__init__()
            self.tickets, self.by_correlation, self.created = inner.tickets, inner.by_correlation, inner.created
            self.reads = 0
            self.updates = 0

        async def read_status(self, key: str) -> tk.RemoteTicket:
            self.reads += 1
            return cast(tk.RemoteTicket, await super().read_status(key))

        async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None) -> tk.RemoteTicket:
            self.updates += 1
            return cast(tk.RemoteTicket, await super().update(key, draft, status=status))

    counting: Any = _Counting(adapter)
    case.state = "resolved"
    nxt = await tk.sync_case(FakeSession(), case, counting, SYNC, integration="jira", now=NOW)
    assert counting.reads == 0 and counting.updates == 0 and counting.created == 1 and not nxt.created
    # Nothing left to detach: a stable refusal code.
    assert tk.detach_managed_ticket(db, case, now=NOW).code == "no_ticket_to_detach"


@pytest.mark.asyncio
async def test_a_detached_ticket_found_by_correlation_is_never_taken_back() -> None:
    case, adapter, db = await _case_with_ticket()
    tk.detach_managed_ticket(db, case, now=NOW)
    outcome = await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    assert outcome.created and adapter.created == 2
    assert tk.managed_ticket(case)["key"] == "ITS-2"  # type: ignore[index]


async def _reopen_due() -> tuple[Any, Any, Any]:
    case, adapter, db = await _case_with_ticket()
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    case.state = "remediating"
    case.validations = [{"result": "failed", "at": (NOW + timedelta(hours=1)).isoformat()}]
    return case, adapter, db


@pytest.mark.asyncio
async def test_an_automatic_reopen_comments_the_case_and_the_reason() -> None:
    case, adapter, db = await _reopen_due()
    later = NOW + timedelta(hours=2)

    await tk.push_case_state(db, case, adapter, SYNC, base_url="https://xtm.example", now=later)

    assert adapter.tickets["ITS-1"].status == "open"
    assert len(adapter.comments) == 1
    key, text = adapter.comments[0]
    assert key == "ITS-1" and str(case.id) in text and "re-test failed" in text
    assert f"https://xtm.example/ctem/cases/{case.id}" in text


@pytest.mark.asyncio
async def test_on_reopen_off_reopens_nothing_and_notes_the_case_once() -> None:
    case, adapter, db = await _reopen_due()
    off = TicketingSync(on_reopen="off")
    later = NOW + timedelta(hours=2)
    ticket = tk.managed_ticket(case)
    assert ticket is not None and tk.needs_reopen(case, ticket)

    outcome = await tk.push_case_state(db, case, adapter, off, now=later)

    assert adapter.tickets["ITS-1"].status == "done" and not adapter.comments and not outcome.created
    assert any(n.reason == tk.REOPEN_OFF_REASON for n in _notes(db))
    ticket = tk.managed_ticket(case)
    assert ticket is not None and not tk.needs_reopen(case, ticket)
    # The next sync pass does not push again: no second note.
    before = len(_notes(db))
    await tk.sync_case(db, case, adapter, off, integration="jira", now=later + timedelta(minutes=5))
    assert len(_notes(db)) == before
    # A newer failed re-test asks again.
    case.validations.append({"result": "failed", "at": (later + timedelta(hours=1)).isoformat()})
    assert tk.needs_reopen(case, tk.managed_ticket(case))  # type: ignore[arg-type]


def test_on_reopen_accepts_off_and_resolution_map_parses() -> None:
    sync = TicketingSync.model_validate({"on_reopen": "off", "resolution_map": {"Not ours": "cancelled"}})
    assert sync.on_reopen == "off" and sync.resolution_map == {"Not ours": "cancelled"}
