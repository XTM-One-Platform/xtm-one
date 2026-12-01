# SPDX-License-Identifier: Apache-2.0
"""#3174: a deleted Jira issue is not a broken project, and a case can take another ticket.

- A 404 on ``issue/{key}`` with the project still readable reads ``relink_case``;
  a project that is gone keeps ``fix_ticketing_project``.
- ``relink_ticket`` with a key links that existing ticket, the old one kept in the
  history as retired; without a key it opens one new ticket (correlation dedupe).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_ticketing as tk
from app.services.organization_context import TicketingSync
from tests.test_ctem_ticketing import NOW, SYNC, FakeAdapter, FakeSession, _case


class _Resp:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.is_success = 200 <= status < 300
        self.content = b"{}"

    def json(self) -> dict[str, Any]:
        return {}


def _jira(monkeypatch: pytest.MonkeyPatch, *, project_ok: bool) -> tk.JiraAdapter:
    """A Jira adapter whose issue calls answer 404 and whose project reads (or not)."""
    from app.integrations.providers.jira import _common

    async def _request(method: str, url: str, action: str, **kwargs: Any) -> tuple[Any, str]:
        if "/project/" in url:
            return (_Resp(200), "") if project_ok else (_Resp(404), "not found")
        if url.endswith("/mypermissions"):
            resp = _Resp(200)
            resp.json = lambda: {  # type: ignore[method-assign]
                "permissions": {"BROWSE_PROJECTS": {"havePermission": True}, "CREATE_ISSUES": {"havePermission": True}}
            }
            return resp, ""
        return _Resp(404), "Issue does not exist or you do not have permission to see it."

    monkeypatch.setattr(_common, "jira_request", _request)
    return tk.JiraAdapter("https://jira.example.com", {}, "PRJ")


@pytest.mark.asyncio
async def test_an_issue_404_with_a_readable_project_asks_a_relink(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _jira(monkeypatch, project_ok=True)
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.read_status("PRJ-7")
    assert raised.value.fix_code == "relink_case"
    assert "PRJ-7" in raised.value.fix


@pytest.mark.asyncio
async def test_an_issue_404_with_the_project_gone_keeps_the_project_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _jira(monkeypatch, project_ok=False)
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.read_status("PRJ-7")
    assert raised.value.fix_code == "fix_ticketing_project"


class _GoneAdapter(FakeAdapter):
    """A fake adapter where a ticket can be deleted: reading it, or any unknown key, answers relink_case."""

    def delete(self, key: str) -> None:
        self.tickets.pop(key, None)
        self.by_correlation = {c: k for c, k in self.by_correlation.items() if k != key}

    async def read_status(self, key: str):
        if key not in self.tickets:
            raise tk.TicketingError(f"the issue {key} no longer exists", fix="relink", fix_code="relink_case")
        return await super().read_status(key)


async def _case_with_deleted_ticket() -> tuple[Any, _GoneAdapter]:
    adapter, case = _GoneAdapter(), _case()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    adapter.delete("ITS-1")
    await tk.pull_ticket_status(FakeSession(), case, adapter, SYNC, now=NOW)
    ticket = tk.managed_ticket(case)
    assert ticket is not None and ticket["sync"]["fix_code"] == "relink_case"
    return case, adapter


@pytest.mark.asyncio
async def test_relink_to_an_existing_issue_makes_it_the_managed_ticket() -> None:
    case, adapter = await _case_with_deleted_ticket()
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="in_progress", external_status="Doing")

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)

    assert outcome.action == "relinked" and not outcome.error
    managed = tk.managed_ticket(case)
    assert managed is not None and managed["key"] == "ITS-9" and managed["sync"]["state"] == "in_sync"
    assert managed["sync"]["relinked_from"] == "ITS-1"
    old = next(t for t in case.tickets if t["key"] == "ITS-1")
    assert tk.is_retired(old) and old["sync"]["retired_reason"] == "relinked to ITS-9"
    # The next sync pulls the new ticket, never the deleted one.
    pulled = await tk.sync_case(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    assert pulled.action == "pulled" and not pulled.error


@pytest.mark.asyncio
async def test_relink_to_an_unknown_key_changes_nothing() -> None:
    case, adapter = await _case_with_deleted_ticket()
    before = [dict(t) for t in case.tickets]

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-404", now=NOW)

    assert outcome.action == "none" and outcome.error and outcome.code == "key_unreadable"
    assert case.tickets == before
    # Asking for the ticket the case already has is refused with its own code.
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="open", external_status="To Do")
    await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)
    same = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)
    assert same.action == "none" and same.code == "already_linked"


@pytest.mark.asyncio
async def test_recreate_opens_one_new_ticket_and_the_case_leaves_out_of_date() -> None:
    case, adapter = await _case_with_deleted_ticket()

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)

    assert outcome.created and outcome.action == "created" and adapter.created == 2 and not outcome.code
    managed = tk.managed_ticket(case)
    assert managed is not None and managed["key"] == "ITS-2" and managed["sync"]["state"] == "in_sync"
    assert tk.is_retired(next(t for t in case.tickets if t["key"] == "ITS-1"))
    # A replayed recreate finds the live ticket by correlation, never a third one.
    again = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    assert not again.created and again.action == "relinked" and adapter.created == 2
    assert tk.managed_ticket(case)["key"] == "ITS-2"  # type: ignore[index]


@pytest.mark.asyncio
async def test_the_servicenow_relink_case_is_unchanged() -> None:
    """ServiceNow already answered relink_case on a missing record; the relink path takes it the same way."""
    case, adapter = await _case_with_deleted_ticket()
    adapter.provider = "servicenow"  # type: ignore[misc]
    adapter.tickets["INC0009"] = tk.RemoteTicket(key="INC0009", url="s", status="open", external_status="1")
    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="INC0009", now=NOW)
    assert outcome.action == "relinked" and tk.managed_ticket(case)["sync"]["provider"] == "servicenow"  # type: ignore[index]


@pytest.mark.asyncio
async def test_recreate_needs_a_ticket_to_replace_and_an_open_case() -> None:
    adapter = _GoneAdapter()
    fresh = await tk.relink_ticket(FakeSession(), _case(), adapter, SYNC, integration="i", now=NOW)
    assert fresh.action == "none" and fresh.code == "no_ticket_to_replace" and adapter.created == 0

    case, adapter = await _case_with_deleted_ticket()
    case.state = "closed"
    closed = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    assert closed.action == "none" and closed.code == "case_not_open" and adapter.created == 1
    # A closed case still takes an existing ticket, so it no longer ends in error.
    adapter.tickets["ITS-9"] = tk.RemoteTicket(key="ITS-9", url="u9", status="done", external_status="Done")
    linked = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", key="ITS-9", now=NOW)
    assert linked.action == "relinked" and tk.managed_ticket(case)["key"] == "ITS-9"  # type: ignore[index]


@pytest.mark.asyncio
async def test_a_failed_recreate_reads_pending_never_created() -> None:
    """A recreate whose creation fails leaves a pending entry the scheduled pass retries (#2888): action pending."""
    case, adapter = await _case_with_deleted_ticket()

    async def _refuse(draft: Any) -> Any:
        raise tk.TicketingError("create refused", fix="grant", fix_code="grant_jira_create_permission")

    adapter.create = _refuse  # type: ignore[method-assign]
    outcome = await tk.relink_ticket(FakeSession(), case, adapter, SYNC, integration="i", now=NOW)
    assert outcome.action == "pending" and outcome.error and not outcome.created
    assert "pending" in tk.RELINK_DONE and set(tk.RELINK_REFUSALS) >= {"key_unreadable", "case_not_open"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sync", "code"),
    [
        (TicketingSync(create_on="manual"), tk.REFUSED_MANUAL),
        (TicketingSync(create_on="mobilize_p1"), tk.REFUSED_SEVERITY),
    ],
)
async def test_an_agent_recreate_follows_create_on_and_keeps_the_old_ticket(sync: Any, code: str) -> None:
    """An agent's recreate opens a ticket as sync_case does: create_on refuses it before the old one is retired."""
    case, adapter = await _case_with_deleted_ticket()
    case.severity = "P2"
    before = [dict(t) for t in case.tickets]

    outcome = await tk.relink_ticket(FakeSession(), case, adapter, sync, integration="i", now=NOW)

    assert outcome.action == "none" and outcome.refused["code"] == code and adapter.created == 1
    assert case.tickets == before and not tk.is_retired(tk.managed_ticket(case))
    # A person (the case page, or an answered Mobilize decision) opens it whatever create_on says.
    by_person = await tk.relink_ticket(FakeSession(), case, adapter, sync, integration="i", now=NOW, by_person=True)
    assert by_person.action == "created" and adapter.created == 2


@pytest.mark.asyncio
async def test_an_agent_recreate_stops_at_the_daily_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    case, adapter = await _case_with_deleted_ticket()

    async def _opened(*_: Any) -> int:
        return 3

    monkeypatch.setattr(tk, "tickets_opened_since", _opened)
    outcome = await tk.relink_ticket(
        FakeSession(), case, adapter, TicketingSync(max_tickets_per_day=3), integration="i", now=NOW
    )
    assert outcome.action == "none" and outcome.refused["code"] == tk.REFUSED_DAILY_CAP and adapter.created == 1
    assert not tk.is_retired(tk.managed_ticket(case))


@pytest.mark.asyncio
async def test_a_recreate_carries_the_chosen_option_preconditions() -> None:
    case, adapter = await _case_with_deleted_ticket()
    drafts: list[Any] = []
    create = adapter.create

    async def _create(draft: Any) -> Any:
        drafts.append(draft)
        return await create(draft)

    adapter.create = _create  # type: ignore[method-assign]
    await tk.relink_ticket(
        FakeSession(), case, adapter, SYNC, integration="i", now=NOW, preconditions=["take a backup first"]
    )
    assert drafts and "take a backup first" in drafts[-1].description
