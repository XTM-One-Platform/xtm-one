"""#5645: a case with no loop severity is ticketed at the priority it shows, never silently at none.

A CTEM case shown as critical (its default policy) whose ``severity`` is null was ticketed with no
priority (Jira's project default applied), no mapped Severity field and ``Severity: not set``, the tool
answering a bare ``created``. The draft now takes the shown priority's severity (critical P1, high P2,
medium P3), names its basis, and a ticket created with no priority sent says why in the outcome.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.jira import ticketing as jira_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import ticket_record
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
Calls = list[tuple[str, str, dict[str, Any]]]
SEVERITY = "customfield_10049"
LEVELS = ["0 - Urgent impact", "1 - Major impact", "2 - Medium impact"]
FIELD_MAP = {SEVERITY: {"P1": "0 - Urgent impact", "P2": "1 - Major impact", "P3": "2 - Medium impact"}}


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch the exposed VPN gateway",
        remediation_kind="configuration",
        keys=["config:asset/vpn.example.com"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        trigger_path="new_vulnerability",
        risk_scenario_ids=[],
        severity=None,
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


def _jira(*, priorities: tuple[str, ...] | None = ("Blocker", "High", "Low")) -> tuple[jira_tk.JiraAdapter, Calls]:
    """A Jira adapter on a fake REST: a scheme without Highest, an option Severity field."""
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    calls: Calls = []

    async def _call(method: str, path: str, action: str, **kwargs: Any) -> Any:
        calls.append((method, path, kwargs))
        if path.startswith("issue/createmeta/"):
            if path.endswith("/issuetypes"):
                return {"issueTypes": [{"id": "10002", "name": "Task"}]}
            fields: list[dict[str, Any]] = [
                {
                    "fieldId": SEVERITY,
                    "name": "Severity",
                    "schema": {"type": "option"},
                    "allowedValues": [{"value": v} for v in LEVELS],
                },
            ]
            if priorities is not None:
                fields.append({"fieldId": "priority", "allowedValues": [{"name": n} for n in priorities]})
            return {"fields": fields}
        if method == "post" and path.startswith("issue") and "json" in kwargs:
            return {"key": "ITS-9"}
        return {"key": "ITS-9", "fields": {"status": {"name": "To Do"}}}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


def _sent(calls: Calls) -> dict[str, Any]:
    return next(
        kw["json"]["fields"] for m, path, kw in calls if m == "post" and path.startswith("issue") and "json" in kw
    )


@pytest.mark.parametrize(
    ("loop", "shown", "expected"),
    [
        ("P2", "critical", ("P2", "")),
        (None, "critical", ("P1", tk.SHOWN_PRIORITY_BASIS)),
        (None, "High", ("P2", tk.SHOWN_PRIORITY_BASIS)),
        (None, "medium", ("P3", tk.SHOWN_PRIORITY_BASIS)),
        (None, "", ("", "")),
        (None, "unknown", ("", "")),
    ],
)
def test_the_ticket_severity_is_the_loop_one_else_the_shown_priority(
    loop: str | None, shown: str, expected: tuple[str, str]
) -> None:
    assert tk.ticket_severity(loop, shown) == expected


def test_a_case_with_no_loop_severity_drafts_at_its_shown_priority() -> None:
    draft = tk.draft_of(
        _case(), TicketingSync(field_map=FIELD_MAP), shown_priority="critical", now=NOW, provider="jira"
    )
    assert draft.severity == "P1"
    assert draft.priority == "Highest"
    assert dict(draft.fields) == {SEVERITY: "0 - Urgent impact"}
    assert "**Severity:** P1 (default policy)" in draft.description.splitlines()[0].split(" | ")


def test_a_set_loop_severity_wins_over_the_shown_priority_and_names_no_basis() -> None:
    draft = tk.draft_of(_case(severity="P3"), TicketingSync(), shown_priority="critical", now=NOW, provider="jira")
    assert (draft.severity, draft.priority) == ("P3", "Medium")
    assert "**Severity:** P3" in draft.description.splitlines()[0].split(" | ")


def test_servicenow_takes_the_derived_urgency() -> None:
    draft = tk.draft_of(_case(), TicketingSync(), provider="servicenow", shown_priority="high", now=NOW)
    assert draft.priority == "2"


@pytest.mark.asyncio
async def test_jira_sends_the_top_of_a_scheme_without_highest_and_the_p1_field() -> None:
    adapter, calls = _jira()
    await adapter.create(
        tk.draft_of(_case(), TicketingSync(field_map=FIELD_MAP), shown_priority="critical", now=NOW, provider="jira")
    )
    sent = _sent(calls)
    assert sent["priority"] == {"name": "Blocker"}
    assert sent[SEVERITY] == {"value": "0 - Urgent impact"}
    assert adapter.priority_unsent == ""


@pytest.mark.asyncio
async def test_an_underivable_priority_is_named_never_a_bare_success() -> None:
    adapter, calls = _jira()
    draft = tk.draft_of(_case(), TicketingSync(), now=NOW, provider="jira")
    assert "**Severity:** not set" in draft.description.splitlines()[0].split(" | ")
    await adapter.create(draft)
    assert "priority" not in _sent(calls)
    assert tk.priority_not_sent(adapter, draft) == "the case has no severity and no shown priority to derive one from"


@pytest.mark.asyncio
async def test_a_scheme_with_no_priority_field_is_named() -> None:
    adapter, _calls = _jira(priorities=None)
    draft = tk.draft_of(_case(), TicketingSync(), shown_priority="critical", now=NOW, provider="jira")
    await adapter.create(draft)
    assert tk.priority_not_sent(adapter, draft) == "the priority scheme of ITS has no priority field"


def test_a_github_issue_has_no_priority_to_report() -> None:
    class _GitHub:
        provider = "github"

    assert tk.priority_not_sent(_GitHub(), tk.draft_of(_case(), TicketingSync(), now=NOW, provider="jira")) == ""


@pytest.mark.asyncio
async def test_ensure_ticket_notes_a_priority_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, _calls = _jira()
    recorded: list[str] = []

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ticket_record, "record_ticket", lambda *_a, **kw: recorded.append(kw["key"]))
    monkeypatch.setattr(tk, "_note_refused_fields", _nothing)

    class _Db:
        def add(self, _row: object) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def get(self, *_args: Any, **_options: Any) -> None:
            """#6871: the case is read again once the tracker answered."""

    db: Any = _Db()
    outcome = await tk.ensure_ticket(db, _case(), adapter, TicketingSync(), integration="jira", now=NOW)
    assert outcome.created and recorded == ["ITS-9"]
    assert outcome.notes == ["priority: not sent, the case has no severity and no shown priority to derive one from"]

    adapter2, calls2 = _jira()
    outcome2 = await tk.ensure_ticket(
        db, _case(), adapter2, TicketingSync(), integration="jira", now=NOW, shown_priority="critical"
    )
    assert outcome2.created and outcome2.notes == []
    assert _sent(calls2)["priority"] == {"name": "Blocker"}
