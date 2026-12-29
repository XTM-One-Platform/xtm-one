# SPDX-License-Identifier: Apache-2.0
"""#6865: the priority, the due date and the mapped fields of an open ticket follow its case.

- A field is written only while it holds what the sync last wrote on it; one a person set stays, on a pull as on a
  closure.
- A record from before the rule: the history of the ticket says who may have set the field; without one, a field that
  is set stays.
- An unchanged case reads and writes nothing, and a breached SLA never moves a due date (#5410).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_contract import TicketDraft, TicketingError
from app.services.organization.profile import TicketingSync
from tests.test_ctem_ticket_ownership_6448 import NOW, Session, _case, _no_reads, _record  # noqa: F401

SEVERITY = "customfield_10042"
SYNC = TicketingSync(field_map={SEVERITY: {"P1": "Critical", "P2": "High", "P3": "Low"}})
BASE = "https://xtm.example"


class Jira(jira_tk.JiraAdapter):
    """The adapter on one issue held in memory: its fields, its changelog and the calls made."""

    def __init__(self) -> None:
        super().__init__("https://api.example", {}, "ITS", site_url="https://its.example")
        self.issue: dict[str, Any] = {}
        self.history: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.sent: list[dict[str, Any]] = []
        self.refuse: set[str] = set()
        self.status = "To Do"

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        self.calls.append((method, path))
        body = kwargs.get("json") or {}
        if path == "issue/createmeta/ITS/issuetypes":
            return {"issueTypes": [{"id": "1", "name": "Task"}]}
        if path.startswith("issue/createmeta/"):
            offered = [{"value": v} for v in ("Critical", "High", "Low")]
            names = ("Highest", "High", "Medium", "Low")
            return {
                "fields": [
                    {"fieldId": "priority", "allowedValues": [{"name": n} for n in names]},
                    {"fieldId": SEVERITY, "name": "Severity", "allowedValues": offered, "schema": {"type": "option"}},
                ]
            }
        if path == "search/jql":
            return {"issues": []}
        if (method, path) == ("post", "issue"):
            self.issue = {"priority": {"name": "Medium"}, **body["fields"]}
            return {"key": "ITS-7"}
        if path.endswith("/changelog"):
            rows = [{"items": [{"field": name, "fieldId": name}]} for name in self.history]
            return {"values": rows, "total": len(rows), "isLast": True}
        if path.endswith("/transitions"):
            if method == "post":
                self.status = "Done"
            return {"transitions": [{"id": "9", "name": "Done", "to": {"name": "Done"}}]}
        if (method, path) == ("put", "issue/ITS-7"):
            refused = self.refuse & set(body["fields"])
            if refused:
                raise TicketingError("refused", fix_code="fix_ticketing_field", fields=sorted(refused))
            self.sent.append(body["fields"])
            self.by("sync", **body["fields"])
            return {}
        if (method, path) == ("get", "issue/ITS-7"):
            return {"key": "ITS-7", "fields": {**self.issue, "status": {"name": self.status}}}
        return {}

    def by(self, _who: str, **fields: Any) -> None:
        self.history += [name for name, value in fields.items() if self.issue.get(name) != value]
        self.issue |= fields

    def held(self) -> tuple[Any, Any, Any]:
        severity = self.issue.get(SEVERITY)
        return self.issue["priority"]["name"], self.issue.get("duedate"), severity and severity["value"]

    def fields_sent(self) -> list[dict[str, Any]]:
        """The writes to the fields the case fills, the text aside."""
        names = ("priority", "duedate", SEVERITY)
        return [found for body in self.sent if (found := {k: v for k, v in body.items() if k in names})]


async def _sync(case: CtemCase, adapter: Any, minutes: int, sync: TicketingSync = SYNC, **kw: Any) -> tk.SyncOutcome:
    db = cast(AsyncSession, Session(case))
    at = NOW + timedelta(minutes=minutes)
    return await tk.sync_case(db, case, adapter, sync, integration="jira", base_url=BASE, now=at, **kw)


async def _opened(case: CtemCase, adapter: Any, sync: TicketingSync = SYNC) -> None:
    db = cast(AsyncSession, Session(case))
    outcome = await tk.ensure_ticket(db, case, adapter, sync, integration="jira", base_url=BASE, now=NOW)
    assert outcome.created and not outcome.error
    await _sync(case, adapter, 1, sync)


def _day(days: int) -> str:
    return f"{NOW + timedelta(days=days):%Y-%m-%d}"


@pytest.mark.asyncio
async def test_the_fields_of_an_open_ticket_follow_the_case_once() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    assert jira.held() == ("Highest", _day(7), "Critical") and jira.fields_sent() == []
    case.severity, case.sla_due_at = "P3", NOW + timedelta(days=30)
    outcomes = [await _sync(case, jira, minutes) for minutes in (2, 3, 4)]
    assert jira.held() == ("Medium", _day(30), "Low") and len(jira.fields_sent()) == 1
    assert not any(o.error for o in outcomes) and _record(case)["state"] == "in_sync"


@pytest.mark.asyncio
@pytest.mark.parametrize("unchanged", ["the case", "the case, its SLA now past"])
async def test_nothing_is_read_nor_written_for_the_fields_while_the_case_asks_the_same(unchanged: str) -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    if "past" in unchanged:
        case.sla_breached_at = case.sla_due_at
        await _sync(case, jira, 60 * 24 * 8)
    jira.calls.clear()
    for minutes in (1, 2):
        await _sync(case, jira, 60 * 24 * 8 + minutes if "past" in unchanged else minutes + 1)
    # The status read of each pass, and nothing else.
    assert jira.calls == [("get", "issue/ITS-7")] * 2
    assert jira.held() == ("Highest", _day(7), "Critical") and jira.fields_sent() == []


@pytest.mark.asyncio
async def test_a_field_a_person_set_stays_and_the_others_follow() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    jira.by("Ana", priority={"name": "High"})
    case.severity, case.sla_due_at = "P3", NOW + timedelta(days=30)
    first, second = await _sync(case, jira, 2), await _sync(case, jira, 3)
    assert jira.held() == ("High", _day(30), "Low")
    assert "the ticket's priority left as set in the ticketing system" in first.notes and second.notes == []
    # The closure of the case does not put the priority back either.
    case.state = "resolved"
    await _sync(case, jira, 4)
    assert jira.status == "Done" and jira.held() == ("High", _day(30), "Low")


@pytest.mark.asyncio
async def test_a_closure_still_carries_the_fields_nobody_changed() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    case.severity, case.state = "P3", "resolved"
    await _sync(case, jira, 2)
    assert jira.status == "Done" and jira.held() == ("Medium", _day(7), "Low")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ([], ("Medium", _day(30), "Low")),
        (["priority"], ("Highest", _day(30), "Low")),
        (["duedate", SEVERITY], ("Medium", _day(7), "Critical")),
        # A change the history does not name by its field proves nothing.
        ([""], ("Highest", _day(7), "Critical")),
    ],
)
async def test_a_ticket_from_before_the_rule_is_told_by_its_history(
    history: list[str], expected: tuple[str, str, str]
) -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    for key in ("fields_written", "fields_asked"):
        _record(case).pop(key)
    jira.history = history
    case.severity, case.sla_due_at = "P3", NOW + timedelta(days=30)
    for minutes in (2, 3):
        await _sync(case, jira, minutes)
    assert jira.held() == expected and len(jira.fields_sent()) == (
        1 if expected != ("Highest", _day(7), "Critical") else 0
    )


@pytest.mark.asyncio
async def test_a_mapping_added_in_the_settings_reaches_an_open_ticket() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira, TicketingSync())
    assert jira.held() == ("Highest", _day(7), None)
    await _sync(case, jira, 2)
    assert jira.held() == ("Highest", _day(7), "Critical")


@pytest.mark.asyncio
async def test_a_refused_field_is_said_once_and_the_others_are_written() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    jira.refuse = {"priority"}
    case.severity = "P3"
    first, second = await _sync(case, jira, 2), await _sync(case, jira, 3)
    assert jira.held() == ("Highest", _day(7), "Low") and len(jira.fields_sent()) == 1
    assert any("refused priority, set it by hand" in note for note in first.notes) and second.notes == []


@pytest.mark.asyncio
async def test_a_failed_write_is_an_error_until_it_goes_through() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    write = jira.rewrite_fields

    async def _down(_key: str, _draft: TicketDraft) -> tuple[str, ...]:
        raise TicketingError("Jira did not answer")

    cast(Any, jira).rewrite_fields = _down
    case.severity = "P3"
    assert "keeps its former" in (await _sync(case, jira, 2)).error and _record(case)["state"] == "error"
    cast(Any, jira).rewrite_fields = write
    assert not (await _sync(case, jira, 3)).error and _record(case)["state"] == "in_sync"
    assert jira.held() == ("Medium", _day(7), "Low")


@pytest.mark.asyncio
async def test_the_fields_wait_for_the_next_pass_when_this_one_wrote_enough() -> None:
    case, jira = _case(), Jira()
    await _opened(case, jira)
    case.severity = "P3"
    # The description takes the one write left.
    await _sync(case, jira, 2, budget=tk.DescriptionBudget(left=1))
    assert jira.held()[0] == "Highest"
    await _sync(case, jira, 3, budget=tk.DescriptionBudget(left=1))
    assert jira.held() == ("Medium", _day(7), "Low")


class ServiceNow(sn_tk.ServiceNowAdapter):
    """The adapter on one record held in memory."""

    def __init__(self) -> None:
        super().__init__("https://sn.example", {}, "incident")
        self.row: dict[str, Any] = {}
        self.sent: list[dict[str, Any]] = []

    async def _call(self, method: str, url: str, action: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        if method == "get":
            return [self.row] if self.row else []
        if method == "post":
            self.row = {"sys_id": "abc", "number": "INC7", "state": "1", **body}
        else:
            self.sent.append(body)
            self.row |= body
        return self.row


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["recorded", "no record", "no record, empty"])
async def test_servicenow_has_no_history_so_a_set_field_with_no_record_stays(before: str) -> None:
    case, servicenow = _case(), ServiceNow()
    await _opened(case, servicenow)
    assert servicenow.row["urgency"] == "1"
    if before != "recorded":
        _record(case).pop("fields_written")
    if "empty" in before:
        servicenow.row["urgency"] = ""
    case.severity = "P3"
    await _sync(case, servicenow, 2)
    assert servicenow.row["urgency"] == ("1" if before == "no record" else "3")
    assert [b for b in servicenow.sent if "urgency" in b] == ([] if before == "no record" else [{"urgency": "3"}])


@pytest.mark.parametrize(
    ("sent", "read"),
    [
        ({"value": "Low"}, {"id": "3", "value": "Low", "self": "https://its.example"}),
        ([{"value": "b"}, {"value": "a"}], [{"id": "1", "value": "a"}, {"id": "2", "value": "b"}]),
        (3, 3.0),
        ("Tier 1", " Tier 1"),
        (
            "Tier 1",
            {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Tier 1"}]}]},
        ),
    ],
)
def test_a_jira_value_reads_as_it_was_sent(sent: Any, read: Any) -> None:
    assert jira_tk._as_text(sent) == jira_tk._as_text(read)
    assert jira_tk._as_text({"value": "a", "child": {"value": "b"}}) != jira_tk._as_text({"value": "a"})
