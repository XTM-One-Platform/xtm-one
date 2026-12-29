"""The CTEM case sync card reads the Jira fields and assignable users it offers (#4899).

``POST /cases/ticket-behaviors/sync-options`` (#5258) answers the create-screen
custom fields with their values, the assignable users matching a search and the
stored assignee's display name, on the behaviour being edited; ServiceNow answers
its provider only, so the dialog shows neither control.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.api.v1 import ticket_behaviors as api
from app.integrations.providers.jira import ticketing as jira_tk
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_behaviors import TicketBehaviorFields
from app.services.organization.profile import TicketingSync

SEVERITY = "customfield_10049"
LEVELS = ["0 - Urgent impact", "1 - Major impact", "2 - Medium impact", "3 - Low impact"]
ACCOUNT = "5b10ac8d82e05b22cc7d4ef5"
USERS = [{"accountId": ACCOUNT, "displayName": "Ada Lovelace"}, {"accountId": "other", "displayName": "Grace Hopper"}]


def _jira() -> tuple[jira_tk.JiraAdapter, list[tuple[str, str, dict[str, Any]]]]:
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    calls: list[tuple[str, str, dict]] = []

    async def _call(method, path, action, **kwargs):
        calls.append((method, path, kwargs))
        if path.startswith("issue/createmeta/"):
            if path.endswith("/issuetypes"):
                return {"issueTypes": [{"id": "10002", "name": "Task"}]}
            return {
                "fields": [
                    {"fieldId": "priority", "allowedValues": [{"name": "High"}]},
                    {
                        "fieldId": SEVERITY,
                        "name": "Severity",
                        "schema": {"type": "option"},
                        "allowedValues": [{"value": v} for v in LEVELS],
                    },
                ]
            }
        if path == "user/assignable/search":
            wanted = kwargs["params"].get("accountId")
            return [row for row in USERS if not wanted or row["accountId"] == wanted]
        return {}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


def _profile(**sync: Any) -> TicketBehaviorFields:
    return TicketBehaviorFields(integration="jira-main", project="ITS", sync=TicketingSync(**sync))


@pytest.mark.asyncio
async def test_assignable_users_search_the_project_and_name_each_account():
    adapter, calls = _jira()
    users = await adapter.assignable_users("ada")
    assert users == [{"account_id": ACCOUNT, "name": "Ada Lovelace"}, {"account_id": "other", "name": "Grace Hopper"}]
    assert calls[-1][2]["params"] == {"project": "ITS", "maxResults": 20, "query": "ada"}


@pytest.mark.asyncio
async def test_assignable_users_not_read_answer_none():
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")

    async def _down(*_a, **_k):
        raise tk.TicketingError("Jira is down", fix="reconnect", fix_code="reconnect_jira")

    adapter._call = _down  # type: ignore[method-assign]
    assert await adapter.assignable_users("ada") is None


@pytest.mark.asyncio
async def test_jira_options_carry_the_fields_the_users_and_the_assignee_name(monkeypatch):
    adapter, _calls = _jira()

    async def _adapter_for(_db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    answer = await tk.sync_field_options(None, _profile(assignee=ACCOUNT), "")
    assert answer["provider"] == "jira"
    assert answer["fields"][SEVERITY] == {"name": "Severity", "values": LEVELS}
    assert len(answer["users"]) == 2
    assert answer["assignee_name"] == "Ada Lovelace"
    assert "reason_code" not in answer


@pytest.mark.asyncio
async def test_servicenow_offers_neither_control(monkeypatch):
    class _ServiceNow:
        provider = "servicenow"

    async def _adapter_for(_db, *, target=None, repository=""):
        return _ServiceNow()

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    assert await tk.sync_field_options(None, _profile(), "") == {"provider": "servicenow"}


@pytest.mark.asyncio
async def test_no_target_answers_the_reason(monkeypatch):
    async def _adapter_for(_db, *, target=None, repository=""):
        return tk.NOT_CONNECTED

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    assert await tk.sync_field_options(None, TicketBehaviorFields(), "") == {
        "provider": None,
        "reason": tk.NOT_CONNECTED,
        "reason_code": "not_connected",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "code"),
    [
        (tk.NO_CREDENTIAL, "not_authorized"),
        (jira_tk.NO_SITE, "no_site"),
        (tk.INTEGRATION_GONE, "integration_missing"),
        ("jira has no ticketing sync yet", "unavailable"),
    ],
)
async def test_a_refused_adapter_names_the_cause_the_card_acts_on(monkeypatch, reason, code):
    """UX r1 B2 of #4918: the card says the cause (an unauthorized integration) and its fix."""

    async def _adapter_for(_db, *, target=None, repository=""):
        return reason

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    answer = await tk.sync_field_options(None, _profile(), "")
    assert answer == {"provider": None, "reason": reason, "reason_code": code}


@pytest.mark.asyncio
async def test_jira_metadata_not_read_answers_unread(monkeypatch):
    adapter, _calls = _jira()

    async def _none(*_args, **_kwargs):
        return None

    async def _adapter_for(_db, *, target=None, repository=""):
        return adapter

    adapter.field_options = _none  # type: ignore[method-assign]
    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    answer = await tk.sync_field_options(None, _profile(), "")
    assert answer["fields"] is None
    assert answer["reason_code"] == "unread"


@pytest.mark.asyncio
async def test_the_route_reads_the_behaviour_being_edited(monkeypatch):
    seen: list[TicketBehaviorFields] = []

    async def _options(_db, target, query):
        seen.append(target)
        return {"provider": "jira", "fields": {}, "users": [], "assignee_name": None}

    monkeypatch.setattr(tk, "sync_field_options", _options)
    edited = TicketBehaviorFields(integration="jira-other", project="OPS", sync=TicketingSync(record_type="Bug"))
    answer = await api.ticket_behavior_sync_options(body=edited, q="ada", db=None, _admin=None)
    assert answer.provider == "jira"
    assert (seen[0].integration, seen[0].project, seen[0].sync.record_type, seen[0].sync.assignee) == (
        "jira-other",
        "OPS",
        "Bug",
        "",
    )
