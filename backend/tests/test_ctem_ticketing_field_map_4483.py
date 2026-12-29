"""Jira project fields and assignee on CTEM tickets (#4483).

A P1 case's ticket carries the project's own Severity field mapped from the case
severity and the configured assignee; a value the project does not offer is refused
at save with the offered values named; a field Jira refuses at create is dropped,
the ticket still created, and the case sync status names the field and its fix.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from app.integrations.providers.jira import ticketing as jira_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_behaviors import TicketBehaviorFields
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
SEVERITY = "customfield_10049"
LEVELS = ["0 - Urgent impact", "1 - Major impact", "2 - Medium impact", "3 - Low impact"]
FIELD_MAP = {SEVERITY: {"P1": "0 - Urgent impact", "P2": "1 - Major impact", "P3": "2 - Medium impact"}}
ACCOUNT = "5b10ac8d82e05b22cc7d4ef5"


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch the exposed VPN gateway",
        remediation_kind="patch",
        keys=["patch:asset/vpn.example.com"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P1",
        sla_due_at=NOW + timedelta(hours=24),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
    )
    base.update(kw)
    return CtemCase(**base)


class FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""


def _jira(
    *, refuse: set[str] | None = None, metadata: bool = True, assignable: bool = True
) -> tuple[jira_tk.JiraAdapter, list[tuple[str, str, dict[str, Any]]]]:
    """A Jira adapter on a fake REST: a JSM project whose Task screen carries an option Severity field."""
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    calls: list[tuple[str, str, dict]] = []
    refused = set(refuse or ())

    async def _call(method, path, action, **kwargs):
        calls.append((method, path, kwargs))
        if path.startswith("issue/createmeta/"):
            if not metadata:
                raise tk.TicketingError("Jira is down", fix="reconnect", fix_code="reconnect_jira")
            if path.endswith("/issuetypes"):
                return {"issueTypes": [{"id": "10002", "name": "Task"}]}
            return {
                "fields": [
                    {"fieldId": "priority", "allowedValues": [{"name": n} for n in ("Blocker", "High", "Low")]},
                    {
                        "fieldId": SEVERITY,
                        "name": "Severity",
                        "schema": {"type": "option"},
                        "allowedValues": [{"value": v} for v in LEVELS],
                    },
                    {"fieldId": "customfield_10050", "name": "Root cause", "schema": {"type": "string"}},
                ]
            }
        if path == "user/assignable/search":
            return [{"accountId": ACCOUNT}] if assignable else []
        # The save-time target check (#2887): the project reads and the account holds both permissions.
        if path == "project/ITS":
            return {"key": "ITS"}
        if path == "mypermissions":
            return {"permissions": {name: {"havePermission": True} for name in ("BROWSE_PROJECTS", "CREATE_ISSUES")}}
        if method in ("post", "put") and path.startswith("issue") and "json" in kwargs:
            sent = set(kwargs["json"]["fields"])
            hit = sorted(sent & refused)
            if hit:
                raise tk.TicketingError(
                    f"Jira refused: {', '.join(hit)}", fix="fix", fix_code="fix_ticketing_field", fields=hit
                )
            return {"key": "ITS-9"} if method == "post" else {}
        return {"key": "ITS-9", "fields": {"status": {"name": "To Do"}}}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


def _bodies(calls: list[tuple[str, str, dict]], method: str) -> list[dict[str, Any]]:
    return [kw["json"]["fields"] for m, path, kw in calls if m == method and path.startswith("issue") and "json" in kw]


@pytest.mark.asyncio
@pytest.mark.parametrize(("severity", "level"), [("P1", "0 - Urgent impact"), ("P3", "2 - Medium impact")])
async def test_a_ticket_carries_the_mapped_severity_field_and_the_assignee(severity, level):
    adapter, calls = _jira()
    sync = TicketingSync(field_map=FIELD_MAP, assignee=ACCOUNT)
    remote = await adapter.create(tk.draft_of(_case(severity=severity), sync, provider="jira"))
    sent = _bodies(calls, "post")[0]
    assert sent[SEVERITY] == {"value": level}
    assert sent["assignee"] == {"accountId": ACCOUNT}
    assert remote.refused == ()


@pytest.mark.asyncio
async def test_an_update_carries_the_severity_field_never_the_assignee():
    adapter, calls = _jira()
    sync = TicketingSync(field_map=FIELD_MAP, assignee=ACCOUNT)
    await adapter.update("ITS-9", tk.draft_of(_case(severity="P2"), sync, provider="jira"))
    sent = _bodies(calls, "put")[0]
    assert sent[SEVERITY] == {"value": "1 - Major impact"}
    assert "assignee" not in sent


@pytest.mark.asyncio
async def test_no_field_map_and_no_assignee_send_what_they_sent_before():
    adapter, calls = _jira()
    await adapter.create(tk.draft_of(_case(), TicketingSync(), now=NOW, provider="jira"))
    sent = _bodies(calls, "post")[0]
    assert set(sent) == {"project", "summary", "issuetype", "description", "labels", "priority", "duedate"}


def test_servicenow_drafts_carry_no_jira_field():
    draft = tk.draft_of(_case(), TicketingSync(field_map=FIELD_MAP, assignee=ACCOUNT), provider="servicenow")
    assert draft.fields == () and draft.assignee == ""


@pytest.mark.asyncio
async def test_a_field_jira_refuses_at_create_is_dropped_and_named_on_the_case():
    adapter, calls = _jira(refuse={SEVERITY})
    comments: list[tuple[str, str]] = []

    async def _comment(key: str, text: str) -> None:
        comments.append((key, text))

    adapter.comment = _comment  # type: ignore[method-assign]
    db, case = FakeSession(), _case()
    sync = TicketingSync(field_map=FIELD_MAP, assignee=ACCOUNT)
    outcome = await tk.ensure_ticket(db, case, adapter, sync, integration="jira", now=NOW)  # type: ignore[arg-type]
    assert outcome.created
    first, retried = _bodies(calls, "post")
    assert SEVERITY in first and SEVERITY not in retried
    assert retried["assignee"] == {"accountId": ACCOUNT}
    ticket = tk.managed_ticket(case)
    assert ticket is not None and ticket["key"] == "ITS-9"
    assert ticket["sync"]["state"] == "error"
    assert ticket["sync"]["fix_code"] == "fix_ticketing_field"
    assert SEVERITY in ticket["sync"]["error"]
    assert comments and comments[0][0] == "ITS-9" and SEVERITY in comments[0][1]


@pytest.mark.asyncio
async def test_a_refusal_of_a_field_the_sync_did_not_map_still_fails_the_create():
    adapter, _calls = _jira(refuse={"summary"})
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.create(tk.draft_of(_case(), TicketingSync(field_map=FIELD_MAP), provider="jira"))
    assert raised.value.fields == ("summary",)


def _profile(**sync: Any) -> TicketBehaviorFields:
    return TicketBehaviorFields(integration=str(uuid.uuid4()), project="ITS", sync=TicketingSync(**sync))


class _IntegrationSession:
    async def get(self, model, key):
        return type("Integration", (), {"provider": "jira"})()


def _serve(monkeypatch: pytest.MonkeyPatch, adapter: jira_tk.JiraAdapter) -> None:
    async def _adapter_for(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)


@pytest.mark.asyncio
async def test_settings_save_refuses_a_value_the_field_does_not_offer(monkeypatch):
    adapter, _calls = _jira()
    _serve(monkeypatch, adapter)
    problem = await tk.target_problem(_IntegrationSession(), _profile(field_map={SEVERITY: {"P1": "Critical"}}))
    assert problem and problem["field"] == f"sync.field_map.{SEVERITY}.P1"
    assert problem["code"] == "unsupported_field_value"
    assert "0 - Urgent impact, 1 - Major impact" in problem["message"]
    assert await tk.target_problem(_IntegrationSession(), _profile(field_map=FIELD_MAP, assignee=ACCOUNT)) is None


@pytest.mark.asyncio
async def test_settings_save_refuses_a_field_the_screen_does_not_carry(monkeypatch):
    adapter, _calls = _jira()
    _serve(monkeypatch, adapter)
    problem = await tk.target_problem(_IntegrationSession(), _profile(field_map={"customfield_99999": {"P1": "x"}}))
    assert problem and problem["code"] == "unsupported_field"
    assert f"{SEVERITY} (Severity)" in problem["message"]


@pytest.mark.asyncio
async def test_settings_save_refuses_an_assignee_the_project_cannot_assign(monkeypatch):
    adapter, _calls = _jira(assignable=False)
    _serve(monkeypatch, adapter)
    problem = await tk.target_problem(_IntegrationSession(), _profile(assignee=ACCOUNT))
    assert problem and problem["field"] == "sync.assignee" and problem["code"] == "unassignable_assignee"


@pytest.mark.asyncio
async def test_settings_save_goes_on_when_the_metadata_cannot_be_read(monkeypatch):
    adapter, _calls = _jira(metadata=False)
    _serve(monkeypatch, adapter)
    assert await tk.target_problem(_IntegrationSession(), _profile(field_map={SEVERITY: {"P1": "Critical"}})) is None


def test_field_map_keys_are_custom_field_ids_and_severities():
    with pytest.raises(ValidationError):
        TicketingSync(field_map={"severity": {"P1": "x"}})
    with pytest.raises(ValidationError):
        TicketingSync(field_map={SEVERITY: {"P4": "x"}})
    assert TicketingSync(field_map={SEVERITY: {"P1": " ", "P2": " High "}}).field_map == {SEVERITY: {"P2": "High"}}


@pytest.mark.asyncio
async def test_priority_options_name_the_project_fields_and_their_values():
    adapter, _calls = _jira()
    answer = await tk.priority_options(adapter, TicketingSync(field_map=FIELD_MAP))
    assert answer["fields"][SEVERITY] == {"name": "Severity", "values": LEVELS}
    assert answer["fields"]["customfield_10050"]["values"] is None
    assert answer["field_map"] == FIELD_MAP
