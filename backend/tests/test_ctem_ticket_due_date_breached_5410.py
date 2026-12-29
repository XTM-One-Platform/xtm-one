"""A ticket's due date is never written in the past when the case SLA is already breached (#5410).

``services/ctem/ticketing/ticketing.ticket_due``: an SLA still ahead is the due date; an SLA already
past gives the create day plus ``breached_lead_days`` business days, and the description keeps
the original date marked "breached". An update never sends that due date (Jira, ServiceNow).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticketing as tk
from app.services.organization.profile import TicketingSync

# A Monday at noon, read relative to itself: two business days on is the Wednesday.
NOW = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
NOW -= timedelta(days=NOW.weekday())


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
        sla_due_at=NOW - timedelta(days=2),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
    )
    base.update(kw)
    return CtemCase(**base)


def test_a_breached_sla_gives_today_plus_the_lead_and_names_the_breach() -> None:
    case = _case()
    draft = tk.draft_of(case, TicketingSync(), now=NOW, provider="jira")
    assert draft.due_date == (NOW + timedelta(days=2)).date().isoformat()
    assert draft.due_date > NOW.date().isoformat()
    assert draft.due_breached
    original = case.sla_due_at.date().isoformat()
    assert f"Due (SLA): {original} (breached)" in draft.description.splitlines()[0].split(" | ")


def test_the_lead_is_read_from_the_behaviour_and_counts_business_days() -> None:
    friday = NOW + timedelta(days=4)
    draft = tk.draft_of(
        _case(sla_due_at=friday - timedelta(days=1)), TicketingSync(breached_lead_days=1), now=friday, provider="jira"
    )
    assert draft.due_date == (friday + timedelta(days=3)).date().isoformat()
    same_day = tk.draft_of(_case(), TicketingSync(breached_lead_days=0), now=NOW, provider="jira")
    assert same_day.due_date == NOW.date().isoformat()


def test_a_future_sla_is_unchanged() -> None:
    case = _case(sla_due_at=NOW + timedelta(hours=24))
    draft = tk.draft_of(case, TicketingSync(), now=NOW, provider="jira")
    original = (NOW + timedelta(hours=24)).date().isoformat()
    assert draft.due_date == original and not draft.due_breached
    assert f"Due (SLA): {original}" in draft.description.splitlines()[0].split(" | ")
    assert "breached" not in draft.description


def test_due_date_from_sla_off_writes_no_due_date() -> None:
    draft = tk.draft_of(_case(), TicketingSync(due_date_from_sla=False), now=NOW, provider="jira")
    assert draft.due_date == "" and not draft.due_breached
    assert "Due (SLA)" not in draft.description


def test_business_days_skip_the_weekend() -> None:
    assert tk.add_business_days(date(2026, 12, 10), 2) == date(2026, 12, 14)  # Thursday to Monday
    assert tk.add_business_days(date(2026, 12, 12), 0) == date(2026, 12, 14)  # Saturday to Monday
    assert tk.add_business_days(date(2026, 12, 14), 2) == date(2026, 12, 16)


def test_the_lead_is_bounded() -> None:
    assert TicketingSync().breached_lead_days == 2
    for bad in (-1, 31):
        with pytest.raises(ValidationError):
            TicketingSync(breached_lead_days=bad)


def _jira() -> tuple[jira_tk.JiraAdapter, list[tuple[str, str, dict[str, Any]]]]:
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    calls: list[tuple[str, str, dict]] = []

    async def _call(method, path, action, **kwargs):
        calls.append((method, path, kwargs))
        if path.startswith("issue/createmeta/"):
            return {"issueTypes": [{"id": "10002", "name": "Task"}]} if path.endswith("/issuetypes") else {"fields": []}
        if method in ("post", "put") and path.startswith("issue") and "json" in kwargs:
            return {"key": "ITS-9"} if method == "post" else {}
        return {"key": "ITS-9", "fields": {"status": {"name": "To Do"}}}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


def _sent(calls: list[tuple[str, str, dict]], method: str) -> dict[str, Any]:
    return next(
        kw["json"]["fields"] for m, path, kw in calls if m == method and path.startswith("issue") and "json" in kw
    )


@pytest.mark.asyncio
async def test_jira_sets_the_breached_due_date_at_create_and_never_moves_it_at_update() -> None:
    adapter, calls = _jira()
    draft = tk.draft_of(_case(), TicketingSync(), now=NOW, provider="jira")
    await adapter.create(draft)
    assert _sent(calls, "post")["duedate"] == draft.due_date
    await adapter.update("ITS-9", draft)
    assert "duedate" not in _sent(calls, "put")
    ahead = tk.draft_of(_case(sla_due_at=NOW + timedelta(days=3)), TicketingSync(), now=NOW, provider="jira")
    calls.clear()
    await adapter.update("ITS-9", ahead)
    assert _sent(calls, "put")["duedate"] == ahead.due_date


@pytest.mark.asyncio
async def test_servicenow_sets_the_breached_due_date_at_create_and_never_moves_it_at_update() -> None:
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident")
    draft = tk.draft_of(_case(), TicketingSync(), provider="servicenow", now=NOW)
    assert adapter._body(draft)["due_date"] == f"{draft.due_date} 23:59:59"
    sent: list[dict[str, Any]] = []

    async def _call(method, url, action, **kwargs):
        if method == "patch":
            sent.append(kwargs["json"])
        return {"number": "INC1", "sys_id": "abc", "state": "1"}

    async def _sys_id(key: str) -> str:
        return "abc"

    adapter._call = _call  # type: ignore[method-assign]
    adapter._sys_id = _sys_id  # type: ignore[method-assign]
    adapter._remote = lambda row: row  # type: ignore[method-assign]
    await adapter.update("INC1", draft)
    assert "due_date" not in sent[0]
