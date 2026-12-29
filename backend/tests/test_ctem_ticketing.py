"""Two-way ticketing sync for CTEM cases (#917): contract, idempotency, status mapping.

``services/ctem/ticketing/ticketing.py`` with a fake adapter and a fake session: one
ticket per case whatever the replays, the status mapping both ways, the sync
states (in sync, out of date with its since, error with its fix) and the
re-test asked when a ticket reaches done.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_state, ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_behaviors import TicketBehaviorFields
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 11, 21, 16, 0, tzinfo=UTC)

#: The Default behaviour each organization of a test reads (#5258), set by :func:`_row`.
_DEFAULTS: dict[uuid.UUID, tb.Behavior] = {}


def _row(org: uuid.UUID, default: dict[str, str]) -> object:
    """The organization version of *org*, whose Default behaviour carries *default* (integration, project)."""
    _DEFAULTS[org] = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=uuid.uuid4(), name=tb.DEFAULT_NAME, is_default=True, **default
    )
    return type("V", (), {"organization_id": org})()


@pytest.fixture(autouse=True)
def _behaviors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Behaviours are read from :data:`_DEFAULTS`, never from a database."""

    async def _load(db: object, organization_id: object) -> tb.TicketBehaviors:
        return tb.TicketBehaviors(default_behavior=_DEFAULTS.get(organization_id))  # type: ignore[arg-type]

    monkeypatch.setattr(tb, "load", _load)
    _DEFAULTS.clear()


class FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        """#6871: the creation is committed before the tracker is called."""

    async def get(self, *_args: Any, **_options: Any) -> None:
        """#6871: the case is read again once the tracker answered."""


class FakeAdapter:
    provider = "jira"

    def __init__(self) -> None:
        self.tickets: dict[str, tk.RemoteTicket] = {}
        self.by_correlation: dict[str, str] = {}
        self.created = 0
        self.fail: str | None = None
        self.comments: list[tuple[str, str]] = []

    def _check(self) -> None:
        if self.fail:
            raise tk.TicketingError(self.fail, fix="reconnect", fix_code="reconnect_jira")

    async def find_all(self, references: list[str], *, since: datetime | None = None) -> list[Any]:
        self._check()
        keys = [self.by_correlation[r] for r in references if r in self.by_correlation]
        return [self.tickets[key] for key in keys if key in self.tickets]

    async def create(self, draft: tk.TicketDraft):
        self._check()
        self.created += 1
        key = f"ITS-{self.created}"
        ticket = tk.RemoteTicket(key=key, url=f"https://jira/browse/{key}", status="open", external_status="To Do")
        self.tickets[key] = ticket
        self.by_correlation[draft.correlation] = key
        return ticket

    async def update(self, key: str, draft: tk.TicketDraft, *, status: str | None = None):
        self._check()
        if status:
            self.tickets[key] = tk.RemoteTicket(
                key=key, url=self.tickets[key].url, status=status, external_status=status
            )
        return self.tickets[key]

    async def comment(self, key: str, text: str) -> None:
        self.comments.append((key, text))

    async def read_status(self, key: str):
        self._check()
        return self.tickets[key]


def _case(**kw) -> CtemCase:
    base = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Close the exposure of admin.example.com",
        remediation_kind="close_exposure",
        keys=["close_exposure:asset/admin.example.com"],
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


SYNC = TicketingSync()


def _assets_listed(names: str) -> str:
    """The Affected assets section of a ticket body listing *names* (#5688: a bulleted list)."""
    return "\n".join([tk.ASSETS_SECTION_HEADING, "", *(f"- {n}" for n in names.split(", ")), ""])


@pytest.mark.asyncio
async def test_one_ticket_per_case_whatever_the_replays():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    first = await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    assert first.created and adapter.created == 1
    again = await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    assert not again.created and adapter.created == 1
    # A retried run that lost the case write finds the ticket again by its correlation.
    fresh = _case(id=case.id)
    found = await tk.ensure_ticket(db, fresh, adapter, SYNC, integration="jira", now=NOW)
    assert not found.created and adapter.created == 1
    assert fresh.tickets[0]["key"] == "ITS-1"
    assert fresh.tickets[0]["sync"]["state"] == "in_sync"
    assert fresh.tickets[0]["sync"]["correlation"] == tk.correlation_of(case)


def test_draft_maps_title_priority_due_date_labels_and_link():
    case = _case(severity="P2")
    draft = tk.draft_of(
        case, TicketingSync(labels=["security"]), base_url="https://xtm.example/", now=NOW, provider="jira"
    )
    # #5541: the severity is the ticket's priority, never a title prefix.
    assert draft.title == case.title and not draft.title.startswith("[P2]")
    assert draft.priority == "High"
    assert draft.due_date == (NOW + timedelta(hours=24)).date().isoformat()
    assert draft.labels == ("security", "xtm-ctem")
    assert draft.link == f"https://xtm.example/ctem/cases/{case.id}"
    assert tk.correlation_of(case) in draft.description
    custom = tk.draft_of(case, TicketingSync(priority_map={"P2": "Major"}), provider="jira")
    assert custom.priority == "Major"
    assert tk.draft_of(case, SYNC, provider="servicenow").priority == "2"


@pytest.mark.parametrize(
    ("name", "category", "custom", "expected"),
    [
        ("To Do", "new", None, "open"),
        ("In Progress", "indeterminate", None, "in_progress"),
        ("Done", "done", None, "done"),
        ("Fixed in prod", "", {"fixed in prod": "done"}, "done"),
        ("Won't Do", "done", {"Won't Do": "cancelled"}, "cancelled"),
        ("Awaiting vendor", "", None, "open"),
    ],
)
def test_status_mapping_customer_map_first_then_categories(name, category, custom, expected):
    assert jira_tk.issue_status(name, status_map=custom, category=category) == expected


@pytest.mark.parametrize(
    ("table", "state", "expected"),
    [
        ("", "1", "open"),
        ("", "2", "in_progress"),
        ("", "6", "done"),
        ("", "8", "cancelled"),
        ("incident", "6", "done"),
        ("incident", "3", "in_progress"),
        ("change_request", "3", "done"),
        ("change_request", "4", "cancelled"),
        ("change_request", "-1", "in_progress"),
        ("change_request", "-5", "open"),
        ("problem", "106", "done"),
        ("problem", "101", "open"),
    ],
)
def test_servicenow_states_are_read_per_table(table, state, expected):
    assert sn_tk.record_status(state, table=table) == expected


def _servicenow(table: str) -> tuple[sn_tk.ServiceNowAdapter, list[tuple[str, dict[str, Any]]]]:
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, table)
    calls: list[tuple[str, dict]] = []

    async def _call(method, url, action, **kwargs):
        calls.append((method, kwargs))
        if method == "get":
            return [{"sys_id": "abc", "number": "CHG001", "state": "-1"}]
        return {"sys_id": "abc", "number": "CHG001", "state": kwargs["json"].get("state", "")}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


@pytest.mark.parametrize(
    ("table", "status", "written"),
    [
        ("change_request", "done", "3"),
        ("change_request", "cancelled", "4"),
        ("incident", "done", "6"),
        ("problem", "done", "106"),
    ],
)
async def test_servicenow_writes_the_state_of_its_table(table, status, written):
    adapter, calls = _servicenow(table)
    draft = tk.draft_of(_case(severity="P1"), SYNC, provider="servicenow")
    remote = await adapter.update("CHG001", draft, status=status)
    assert calls[-1][0] == "patch"
    assert calls[-1][1]["json"]["state"] == written
    assert remote.status == status


def test_servicenow_refuses_a_table_it_does_not_map():
    with pytest.raises(tk.TicketingError):
        sn_tk.ServiceNowAdapter("https://sn.example", {}, "sn_vul_vulnerable_item")


class _IntegrationSession:
    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def get(self, model, key):
        return type("Integration", (), {"provider": self.provider})()


def _profile(record_type: str) -> TicketBehaviorFields:
    return TicketBehaviorFields(integration=str(uuid.uuid4()), sync=TicketingSync(record_type=record_type))


async def test_settings_save_refuses_an_unknown_servicenow_table_only():
    problem = await tk.target_problem(_IntegrationSession("servicenow"), _profile("sn_vul_vulnerable_item"))
    assert problem and problem["field"] == "sync.record_type" and "record_type" in problem["message"]
    assert await tk.target_problem(_IntegrationSession("servicenow"), _profile("change_request")) is None
    assert await tk.target_problem(_IntegrationSession("servicenow"), _profile("")) is None
    assert await tk.target_problem(_IntegrationSession("jira"), _profile("Bug")) is None


ITS_SCHEME = ["Blocker", "High", "Medium", "Low"]


def _jira(scheme: list[str] | None = ITS_SCHEME) -> tuple[jira_tk.JiraAdapter, list[tuple[str, str, dict[str, Any]]]]:
    """A Jira adapter on a fake REST: a project whose Task offers *scheme* (``None``: the metadata fails)."""
    adapter = jira_tk.JiraAdapter("https://jira.example", {}, "ITS")
    calls: list[tuple[str, str, dict]] = []

    async def _call(method, path, action, **kwargs):
        calls.append((method, path, kwargs))
        if path.startswith("issue/createmeta/"):
            if scheme is None:
                raise tk.TicketingError("Jira is down", fix="reconnect", fix_code="reconnect_jira")
            if path.endswith("/issuetypes"):
                return {"issueTypes": [{"id": "10001", "name": "Bug"}, {"id": "10002", "name": "Task"}]}
            return {"fields": [{"fieldId": "priority", "allowedValues": [{"name": n} for n in scheme]}]}
        if method == "post" and path == "issue":
            return {"key": "ITS-7"}
        # The save-time target check (#2887): the project reads and the account holds both permissions.
        if path == "project/ITS":
            return {"key": "ITS"}
        if path == "mypermissions":
            return {"permissions": {name: {"havePermission": True} for name in ("BROWSE_PROJECTS", "CREATE_ISSUES")}}
        return {"key": "ITS-7", "fields": {"status": {"name": "To Do"}}}

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


def _sent_priority(calls: list[tuple[str, str, dict]], method: str) -> object:
    body = next(kw["json"] for m, path, kw in calls if m == method and path.startswith("issue") and "json" in kw)
    return body["fields"].get("priority")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("severity", "expected"), [("P1", {"name": "Blocker"}), ("P2", {"name": "High"}), ("P3", {"name": "Medium"})]
)
async def test_jira_create_sends_a_priority_the_project_offers(severity, expected):
    # #2894: no priority_map and a scheme without Highest: the severity takes the scheme's rank.
    adapter, calls = _jira()
    await adapter.create(tk.draft_of(_case(severity=severity), SYNC, provider="jira"))
    assert _sent_priority(calls, "post") == expected


@pytest.mark.asyncio
async def test_jira_priority_map_value_in_the_scheme_is_sent_unchanged_and_the_scheme_read_once():
    adapter, calls = _jira()
    sync = TicketingSync(priority_map={"P1": "high"})
    await adapter.create(tk.draft_of(_case(severity="P1"), sync, provider="jira"))
    await adapter.update("ITS-7", tk.draft_of(_case(severity="P1"), sync, provider="jira"))
    assert _sent_priority(calls, "post") == {"name": "High"}
    assert _sent_priority(calls, "put") == {"name": "High"}
    assert sum(1 for _m, path, _kw in calls if path.startswith("issue/createmeta/")) == 2


@pytest.mark.asyncio
async def test_jira_create_sends_no_priority_when_the_scheme_cannot_be_read():
    adapter, calls = _jira(None)
    remote = await adapter.create(tk.draft_of(_case(severity="P1"), SYNC, provider="jira"))
    assert remote.key == "ITS-7"
    assert _sent_priority(calls, "post") is None


class _Resp:
    def __init__(self, status: int, body: object) -> None:
        self.status_code = status
        self._body = body
        self.content = b"x"
        self.is_success = 200 <= status < 300

    def json(self) -> object:
        return self._body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "fix_code"),
    [
        (400, {"errors": {"priority": "The priority selected is invalid."}}, "fix_ticketing_field"),
        (401, {"errorMessages": ["unauthorized"]}, "reconnect_jira"),
        (400, {"errorMessages": ["bad"]}, "reconnect_jira"),
        # The project itself is the target fix of #2887, never a sync field.
        (400, {"errors": {"project": "valid project is required"}}, "fix_ticketing_project"),
        (404, {"errorMessages": ["No project could be found"]}, "fix_ticketing_project"),
        (403, {"errorMessages": ["forbidden"]}, "grant_jira_create_permission"),
    ],
)
async def test_a_jira_field_refusal_is_typed_never_a_reconnect(monkeypatch, status, body, fix_code):
    from app.integrations.providers.jira import _common

    async def _request(method, url, action, **kwargs):
        return _Resp(status, body), f"Jira {status}"

    monkeypatch.setattr(_common, "jira_request", _request)
    with pytest.raises(tk.TicketingError) as raised:
        await jira_tk.JiraAdapter("https://jira.example", {}, "ITS")._call("post", "issue", "create")
    assert raised.value.fix_code == fix_code
    if fix_code == "fix_ticketing_field":
        assert "priority" in raised.value.fix


@pytest.mark.asyncio
async def test_a_failed_jira_create_records_the_field_fix_code():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)

    async def _refuse(key, draft, *, status=None):
        raise tk.TicketingError("Jira refused update: priority", fix="fix priority", fix_code="fix_ticketing_field")

    adapter.update = _refuse  # type: ignore[method-assign]
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    assert case.tickets[-1]["sync"]["state"] == "error"
    assert case.tickets[-1]["sync"]["fix_code"] == "fix_ticketing_field"


def _jira_profile(priority_map: dict[str, str]) -> TicketBehaviorFields:
    return TicketBehaviorFields(
        integration=str(uuid.uuid4()), project="ITS", sync=TicketingSync(priority_map=priority_map)
    )


@pytest.mark.asyncio
async def test_settings_save_refuses_a_jira_priority_the_project_does_not_offer(monkeypatch):
    adapter, _calls = _jira()

    async def _adapter_for(db, *, target, repository=""):
        return adapter

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    problem = await tk.target_problem(_IntegrationSession("jira"), _jira_profile({"P1": "Highest"}))
    assert problem and problem["field"] == "sync.priority_map.P1"
    assert problem["message"].startswith("sync.priority_map.P1:")
    assert "Blocker, High, Medium, Low" in problem["message"]
    assert await tk.target_problem(_IntegrationSession("jira"), _jira_profile({"P1": "Blocker"})) is None
    assert await tk.target_problem(_IntegrationSession("jira"), _jira_profile({})) is None


@pytest.mark.asyncio
async def test_settings_save_goes_on_when_the_jira_scheme_cannot_be_read(monkeypatch):
    adapter, _calls = _jira(None)

    async def _adapter_for(db, *, target, repository=""):
        return adapter

    monkeypatch.setattr(tk, "adapter_for", _adapter_for)
    assert await tk.target_problem(_IntegrationSession("jira"), _jira_profile({"P1": "Highest"})) is None


def test_no_create_rule_is_left_in_the_settings() -> None:
    """#5149: the "Ticket for a case" setting is gone; a profile saved with it still reads."""
    assert not hasattr(tk, "should_create") and not hasattr(tk, "creation_refusal")
    assert "create_on" not in TicketingSync.model_fields
    assert TicketingSync.model_validate({"create_on": "manual", "labels": ["a"]}).labels == ["a"]


@pytest.mark.asyncio
async def test_ticket_done_asks_the_retest_once_and_never_resolves_the_case():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="done", external_status="Done")
    outcome = await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)
    assert outcome.retest_requested
    assert case.state == "validating"  # the ticket done hands the case to its re-test (#1503)
    assert case.tickets[0]["status"] == "done"
    again = await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)
    assert not again.retest_requested
    off = _case()
    await tk.ensure_ticket(db, off, adapter, SYNC, integration="jira", now=NOW)
    adapter.tickets["ITS-2"] = tk.RemoteTicket(key="ITS-2", url="u", status="done")
    quiet = await tk.pull_ticket_status(db, off, adapter, TicketingSync(done_starts_retest=False), now=NOW)
    assert not quiet.retest_requested


@pytest.mark.asyncio
async def test_resolved_case_closes_the_ticket_and_a_failed_retest_reopens_it():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    assert adapter.tickets["ITS-1"].status == "done"
    case.state = "new"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    assert adapter.tickets["ITS-1"].status == "open"
    assert case.tickets[-1]["status"] == "open"


@pytest.mark.asyncio
async def test_a_ticket_shared_by_two_cases_reopens_once_and_both_read_it_open_5871():
    import copy

    db, adapter, first = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, first, adapter, SYNC, integration="jira", now=NOW)
    first.state = "resolved"
    await tk.push_case_state(db, first, adapter, SYNC, now=NOW)
    second = _case(state="resolved", tickets=copy.deepcopy(first.tickets))
    first.state = second.state = "new"
    for _ in range(2):
        for case in (first, second):
            outcome = await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
            assert not outcome.error
            assert case.tickets[-1]["status"] == "open"
            assert case.tickets[-1]["sync"]["state"] == "in_sync"
    # The second case found the ticket open again: no second reopen comment.
    assert [key for key, _text in adapter.comments] == ["ITS-1"]


def _jira_workflow(
    status: dict[str, Any], transitions: list[dict[str, Any]]
) -> tuple[jira_tk.JiraAdapter, list[tuple[str, str, dict[str, Any]]]]:
    """A Jira adapter whose issue ITS-7 is in *status* and offers *transitions* (#5871)."""
    adapter, calls = _jira()
    inner = adapter._call

    async def _call(method, path, action, **kwargs):
        if path == "issue/ITS-7/transitions":
            calls.append((method, path, kwargs))
            return {"transitions": transitions} if method == "get" else {}
        if method == "get" and path == "issue/ITS-7":
            calls.append((method, path, kwargs))
            return {"key": "ITS-7", "fields": {"status": status}}
        return await inner(method, path, action, **kwargs)

    adapter._call = _call  # type: ignore[method-assign]
    return adapter, calls


REOPENED = {"name": "Reopened", "statusCategory": {"key": "new"}}
DONE = {"name": "Done", "statusCategory": {"key": "done"}}
REOPENED_WAYS_OUT = [
    {"id": "4", "name": "Start progress", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
    {"id": "5", "name": "Mark as done", "to": DONE},
]


@pytest.mark.asyncio
async def test_jira_update_posts_no_transition_when_the_issue_is_already_at_the_wanted_status_5871():
    adapter, calls = _jira_workflow(REOPENED, REOPENED_WAYS_OUT)
    for _ in range(2):
        remote = await adapter.update("ITS-7", tk.draft_of(_case(), SYNC, provider="jira"), status="open")
        assert (remote.status, remote.external_status) == ("open", "Reopened")
    assert not [c for c in calls if c[1] == "issue/ITS-7/transitions"]


@pytest.mark.asyncio
async def test_jira_update_without_a_path_names_the_current_status_and_the_transitions_5871():
    adapter, calls = _jira_workflow(DONE, [{"id": "9", "name": "Archive", "to": DONE}])
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.update("ITS-7", tk.draft_of(_case(), SYNC, provider="jira"), status="open")
    assert raised.value.fix_code == "map_jira_status"
    assert "in Done" in str(raised.value) and "Archive" in str(raised.value)
    assert not [c for c in calls if c[0] == "post" and c[1] == "issue/ITS-7/transitions"]


@pytest.mark.asyncio
async def test_jira_update_moves_an_issue_not_yet_at_the_wanted_status_5871():
    adapter, calls = _jira_workflow(DONE, [{"id": "3", "name": "Reopen", "to": REOPENED}])
    await adapter.update("ITS-7", tk.draft_of(_case(), SYNC, provider="jira"), status="open")
    posted = [c[2]["json"] for c in calls if c[0] == "post" and c[1] == "issue/ITS-7/transitions"]
    assert posted == [{"transition": {"id": "3"}}]


@pytest.mark.asyncio
async def test_reopen_can_open_a_linked_ticket_instead():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=NOW)
    case.state = "new"
    outcome = await tk.push_case_state(db, case, adapter, TicketingSync(on_reopen="linked"), now=NOW)
    assert outcome.created and adapter.created == 2
    assert [t["key"] for t in case.tickets] == ["ITS-1", "ITS-2"]
    assert adapter.comments and adapter.comments[0][0] == "ITS-2"


@pytest.mark.asyncio
async def test_cut_integration_gives_out_of_date_with_its_since_then_error_with_the_fix():
    db, adapter, case = FakeSession(), FakeAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    adapter.fail = "401 unauthorized"
    await tk.pull_ticket_status(db, case, adapter, SYNC, now=NOW)
    later = NOW + timedelta(hours=2)
    await tk.pull_ticket_status(db, case, adapter, SYNC, now=later)
    sync = case.tickets[0]["sync"]
    assert sync["state"] == "out_of_date"
    assert sync["since"] == NOW.isoformat()
    assert sync["fix"] == "reconnect"
    assert sync["fix_code"] == "reconnect_jira"
    case.state = "resolved"
    await tk.push_case_state(db, case, adapter, SYNC, now=later)
    assert case.tickets[0]["sync"]["state"] == "error"
    assert "401" in case.tickets[0]["sync"]["error"]
    assert case.tickets[0]["sync"]["fix_code"] == "reconnect_jira"
    adapter.fail = None
    await tk.pull_ticket_status(db, case, adapter, SYNC, now=later)
    assert case.tickets[0]["sync"]["state"] == "in_sync"


class _RefusingAdapter(FakeAdapter):
    """Refuses the creation the way Jira refuses a project the account cannot create in (#2888)."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse = True

    async def create(self, draft: tk.TicketDraft):
        if self.refuse:
            raise jira_tk.jira_failure(400, "Jira refused create: project: The target project doesn't exist")
        return await super().create(draft)


@pytest.mark.asyncio
async def test_a_failed_create_is_kept_on_the_case_with_its_fix_and_no_ticket_event_2888():
    db, adapter, case = FakeSession(), _RefusingAdapter(), _case()
    outcome = await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    assert outcome.error and not outcome.created
    [entry] = case.tickets
    assert entry["key"] == "" and tk.is_pending_creation(entry)
    assert entry["sync"]["state"] == "error"
    assert entry["sync"]["fix_code"] == "fix_ticketing_project"
    assert entry["sync"]["attempts"] == 1
    assert entry["sync"]["next_retry_at"] == (NOW + ticket_state.RETRY_FIRST).isoformat()
    # Not a ticket: no managed ticket, no ticket event, the case does not move.
    assert tk.managed_ticket(case) is None and db.added == [] and case.state == "remediating"
    # A second failure replaces the entry and doubles the back-off.
    later = NOW + timedelta(minutes=6)
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=later)
    [entry] = case.tickets
    assert entry["sync"]["attempts"] == 2
    assert entry["sync"]["next_retry_at"] == (later + timedelta(minutes=10)).isoformat()


def test_the_retry_back_off_doubles_and_is_capped_2888():
    assert [tk.retry_delay(n) for n in (1, 2, 3)] == [timedelta(minutes=m) for m in (5, 10, 20)]
    assert tk.retry_delay(30) == tk.RETRY_MAX


@pytest.mark.asyncio
async def test_the_scheduled_pass_retries_a_failed_creation_to_exactly_one_ticket_2888(monkeypatch):
    from app.services.ctem.scoping import pending_events
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    decided = _case(organization_id=org, severity="P1")
    undecided = _case(organization_id=org, severity="P1")
    adapter = _RefusingAdapter()
    row = _row(org, {"integration": "i", "project": "ITS"})

    async def _current(db, organization_id=None):
        return row

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    db = _SyncSession([decided, undecided])
    events = pending_events.PendingEvents()
    # The Mobilize decision was answered: the gated create is refused by Jira.
    refused = await tk.sync_case(db, decided, adapter, SYNC, integration="i", create=True, now=NOW)
    assert refused.error and tk.pending_creation(decided) is not None
    # Within the back-off the pass does not call the system again.
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW + timedelta(minutes=1))
    assert counts["created"] == 0 and counts["errors"] == 0
    # Still refused after the back-off: one more attempt, still pending, counted as an error.
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW + timedelta(minutes=6))
    assert counts["errors"] == 1 and tk.pending_creation(decided)["sync"]["attempts"] == 2
    # Access granted: the next due pass creates the ticket, and repeated passes keep it to one.
    adapter.refuse = False
    later = NOW + timedelta(hours=1)
    for _ in range(3):
        await ticket_sync.sync_cases(db, events=events, now=later)
    assert adapter.created == 1
    assert tk.pending_creation(decided) is None
    assert [t["key"] for t in decided.tickets] == ["ITS-1"]
    assert tk.managed_ticket(decided)["sync"]["state"] == "in_sync"
    # A case with no Mobilize decision is never opened by the pass.
    assert undecided.tickets == []


@pytest.mark.asyncio
async def test_a_case_that_left_the_open_states_stops_the_retry_2888():
    db, adapter, case = FakeSession(), _RefusingAdapter(), _case()
    await tk.ensure_ticket(db, case, adapter, SYNC, integration="jira", now=NOW)
    case.state = "resolved"
    adapter.refuse = False
    outcome = await tk.sync_case(db, case, adapter, SYNC, integration="jira", now=NOW + timedelta(hours=1))
    assert adapter.created == 0 and case.tickets == [] and not outcome.created


@pytest.mark.asyncio
async def test_no_ticketing_declared_is_a_reason_not_an_error():
    assert await tk.adapter_for(FakeSession(), target=TicketBehaviorFields()) == tk.NOT_CONNECTED
    assert await tk.adapter_for(FakeSession(), target=None) == tk.NOT_CONNECTED


class _SyncSession(FakeSession):
    def __init__(self, cases: list[CtemCase]) -> None:
        super().__init__()
        self.cases = cases

    async def execute(self, _statement):
        cases = self.cases
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(cases)})()})()

    async def get(self, _model: object, case_id: object, **_options: object) -> CtemCase | None:
        # The locked re-read of a case before a write (#2373).
        return next((c for c in self.cases if c.id == case_id), None)


@pytest.mark.asyncio
async def test_scheduled_pass_never_creates_then_pulls_pushes_and_raises_the_retest_once(monkeypatch):
    from app.services.ctem.scoping import pending_events
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    mobilized = _case(organization_id=org, severity="P1")
    waiting = _case(organization_id=org, severity="P1", state="new")
    low = _case(organization_id=org, severity="P3")
    adapter = FakeAdapter()
    row = _row(org, {"integration": "i", "project": "ITS"})

    async def _current(db, organization_id=None):
        return row

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    db = _SyncSession([mobilized, waiting, low])
    events = pending_events.PendingEvents()
    # The pass opens no ticket: only the Mobilization role's gated call does (gate ctem.mobilize).
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW)
    assert counts["created"] == 0 and adapter.created == 0
    assert (await tk.sync_case(db, mobilized, adapter, SYNC, integration="i", now=NOW)).notes == [
        "no ticket yet: propose one through the Mobilize gate, or a person opens it from the case"
    ]
    created = await tk.sync_case(db, mobilized, adapter, SYNC, integration="i", create=True, now=NOW)
    assert created.action == "created" and adapter.created == 1
    assert waiting.tickets == [] and low.tickets == []
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="done", external_status="Done")
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW)
    assert counts["retest"] == 1
    assert [name for name, _data, _id in events.items] == [tk.CASE_RETEST_REQUESTED]
    assert events.items[0][1]["ticket_key"] == "ITS-1"
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW)
    assert counts["retest"] == 0 and len(events.items) == 1
    mobilized.state = "resolved"
    counts = await ticket_sync.sync_cases(db, events=events, now=NOW)
    assert counts["pushed"] == 0  # already done: nothing to push
    # The re-test failed after the ticket was done: the case reopens, so does the ticket.
    mobilized.state = "new"
    mobilized.validations = [{"result": "failed", "at": (NOW + timedelta(minutes=5)).isoformat()}]
    later = NOW + timedelta(minutes=10)
    counts = await ticket_sync.sync_cases(db, events=events, now=later)
    assert counts["pushed"] == 1 and adapter.tickets["ITS-1"].status == "open"


class _CountSession(FakeSession):
    """Answers the daily ticket count of ``tickets_opened_since`` (#2901)."""

    def __init__(self, opened: int = 0) -> None:
        super().__init__()
        self.opened = opened

    async def execute(self, _statement):
        opened = self.opened
        return type("R", (), {"scalar": lambda self: opened})()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["new", "analyzing", "waiting_decision", "remediating", "validating"])
async def test_an_agent_proposes_a_ticket_at_any_open_stage_and_any_severity(state: str) -> None:
    """#5149: the agent's create (the Mobilize gate) opens the ticket at any open stage, P3 included; once."""
    case = _case(severity="P3", state=state)
    adapter = FakeAdapter()
    session: Any = FakeSession()
    fake: Any = adapter
    done = await tk.sync_case(session, case, fake, SYNC, integration="i", create=True, now=NOW)
    assert done.action == "created" and adapter.created == 1 and not done.refused
    # Idempotence unchanged: a replayed create finds the same ticket.
    again = await tk.sync_case(session, case, fake, SYNC, integration="i", create=True, now=NOW)
    assert adapter.created == 1 and again.action != "created"


@pytest.mark.asyncio
async def test_no_ticket_opens_by_itself_without_a_create() -> None:
    """#5149: no auto-open: a sync without create on an open P1 case opens nothing and says how to get one."""
    adapter = FakeAdapter()
    case = _case(severity="P1", state="remediating")
    session: Any = FakeSession()
    fake: Any = adapter
    outcome = await tk.sync_case(session, case, fake, SYNC, integration="i", now=NOW)
    assert adapter.created == 0 and not outcome.created
    assert any("Mobilize gate" in n for n in outcome.notes)


@pytest.mark.asyncio
async def test_the_daily_cap_refuses_an_agent_create_with_the_reset_time():
    """#2901: max_tickets_per_day reached: refused with the reset; under it, or for a person, it creates once."""
    capped = TicketingSync(max_tickets_per_day=2)
    adapter = FakeAdapter()
    case = _case(severity="P1")
    outcome = await tk.sync_case(_CountSession(2), case, adapter, capped, integration="i", create=True, now=NOW)
    assert adapter.created == 0 and outcome.refused["code"] == tk.REFUSED_DAILY_CAP
    assert outcome.refused["resets_at"] == "2026-11-22T00:00:00+00:00"
    assert outcome.refused["resets_at"] in outcome.refused["reason"]
    person = await tk.sync_case(
        _CountSession(2), _case(severity="P1"), adapter, capped, integration="i", create=True, by_person=True, now=NOW
    )
    assert person.action == "created" and adapter.created == 1
    after = await tk.sync_case(
        _CountSession(0), case, adapter, capped, integration="i", create=True, now=NOW + timedelta(days=1)
    )
    assert after.action == "created" and adapter.created == 2
    again = await tk.sync_case(_CountSession(0), case, adapter, capped, integration="i", create=True, now=NOW)
    assert adapter.created == 2 and again.action != "created"


def test_the_daily_window_is_the_utc_day():
    start, resets = tk.day_window(datetime(2026, 11, 21, 23, 59, tzinfo=UTC))
    assert start.isoformat() == "2026-11-21T00:00:00+00:00" and resets.isoformat() == "2026-11-22T00:00:00+00:00"


def test_a_done_ticket_waiting_for_its_retest_is_not_reopened():
    case = _case(state="remediating")
    done = {"key": "ITS-1", "status": "done", "at": NOW.isoformat(), "sync": {"state": "in_sync"}}
    assert not tk.needs_reopen(case, done)
    closed_by_case = {**done, "sync": {"state": "in_sync", "closed_by_case": True}}
    assert tk.needs_reopen(case, closed_by_case)
    old_failure = _case(validations=[{"result": "failed", "at": (NOW - timedelta(hours=1)).isoformat()}])
    assert not tk.needs_reopen(old_failure, done)


@pytest.mark.asyncio
async def test_scheduled_pass_with_no_ticketing_does_nothing(monkeypatch):
    from app.services.organization import profile as oc

    async def _none(db, organization_id=None):
        return None

    monkeypatch.setattr(oc, "current_version", _none)
    counts = await ticket_sync.sync_cases(_SyncSession([_case()]), now=NOW)
    assert counts == {
        "created": 0,
        "pulled": 0,
        "pushed": 0,
        "retest": 0,
        "errors": 0,
        "deferred": 0,
        "not_connected": 1,
    }


@pytest.mark.asyncio
async def test_the_mobilization_tool_path_opens_one_ticket_on_create_and_needs_ticketing(monkeypatch):
    """#917 slice 4: sync_one is the only way the Mobilization role touches a ticket."""
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    case = _case(organization_id=org, severity="P3", state="new")
    adapter = FakeAdapter()
    row = _row(org, {"integration": "i", "project": "ITS"})

    async def _current(db, organization_id=None):
        return row

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    # Without create, a P3 case not yet mobilized gets no ticket.
    answer = await tk.sync_one(FakeSession(), case, now=NOW)
    assert answer["connected"] and answer["ticket"] is None and adapter.created == 0
    # #5149: an agent's create on a P3 case at its first stage opens it once, a retry finds it again.
    answer = await tk.sync_one(FakeSession(), case, create=True, now=NOW)
    assert answer["action"] == "created" and answer["ticket"]["key"] == "ITS-1" and "refused" not in answer
    again = await tk.sync_one(FakeSession(), case, create=True, now=NOW)
    assert again["action"] == "pulled" and adapter.created == 1
    # A resolved case is never given a new ticket by create.
    closed = _case(organization_id=org, state="resolved")
    assert (await tk.sync_one(FakeSession(), closed, create=True, now=NOW))["ticket"] is None


@pytest.mark.asyncio
async def test_the_mobilization_tool_path_without_ticketing_is_a_reason(monkeypatch):
    from app.services.organization import profile as oc

    async def _none(db, organization_id=None):
        return None

    monkeypatch.setattr(oc, "current_version", _none)
    answer = await tk.sync_one(FakeSession(), _case(), create=True, now=NOW)
    assert answer == {"connected": False, "reason": tk.NOT_CONNECTED, "settings": tk.SETTINGS_PATH}


def test_the_settings_link_opens_the_ticket_behaviour_card_on_the_response_tab() -> None:
    # #5224: the Ticket behaviour card moved to the Response tab with #5151; the Risk tab has no such card.
    assert tk.SETTINGS_PATH == "/ctem/cases/configuration/response?card=ticketing_targets"


def test_the_ticket_creation_is_never_paused_by_the_mobilize_gate() -> None:
    """#1675: the Mobilize decision is one work item; sync_ctem_case_ticket always runs."""
    from app.agents.builtin_fleet_docs import BUILTIN_FLEET_STRUCTURED
    from app.services.fleet_autonomy import AUTONOMY_LEVELS, gated_tool_rules

    gates = BUILTIN_FLEET_STRUCTURED["ctem-vuln-prioritization"]["gates"]
    for level in AUTONOMY_LEVELS:
        assert not [r for r in gated_tool_rules(level, gates) if r["name"] == "sync_ctem_case_ticket"]


@pytest.mark.asyncio
async def test_a_jira_status_event_moves_its_case_at_once_and_asks_the_retest_once(monkeypatch):
    from app.services.ctem.scoping import pending_events
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    case = _case(organization_id=org)
    other = _case(organization_id=org)
    adapter = FakeAdapter()
    await tk.ensure_ticket(FakeSession(), case, adapter, SYNC, integration="jira-1", now=NOW)
    row = _row(org, {"integration": "jira-1", "project": "ITS"})

    async def _current(db, organization_id=None):
        return row

    monkeypatch.setattr(oc, "current_version", _current)
    db = _SyncSession([other, case])
    events = pending_events.PendingEvents()
    moved = await tk.apply_inbound_status(
        db,
        provider="jira",
        integration_id="jira-1",
        key="ITS-1",
        status_name="In Progress",
        category="indeterminate",
        events=events,
    )
    assert moved is not None and moved.updated and not moved.retest_requested
    assert tk.managed_ticket(case)["status"] == "in_progress" and other.tickets == []
    done = await tk.apply_inbound_status(
        db, provider="jira", integration_id="jira-1", key="ITS-1", status_name="Done", category="done", events=events
    )
    assert done.retest_requested and case.state == "validating"  # the case closes on the re-test, never on the ticket
    again = await tk.apply_inbound_status(
        db, provider="jira", integration_id="jira-1", key="ITS-1", status_name="Done", category="done", events=events
    )
    assert not again.updated and [n for n, _d, _i in events.items] == [tk.CASE_RETEST_REQUESTED]
    assert tk.managed_ticket(case)["sync"]["state"] == "in_sync"
    # CTEM-19-UI (#1032): each move raised the live frame, the unchanged replay none,
    # and the case history says the re-test started because the ticket is done.
    assert [f["event_kind"] for f in events.frames] == ["ticket", "ticket"]
    assert all(f["case_id"] == str(case.id) for f in events.frames)
    retests = [r for r in db.added if getattr(r, "kind", None) == "retest_requested"]
    assert len(retests) == 1
    assert getattr(retests[0], "evidence", None) == "jira-1:ITS-1" and getattr(retests[0], "actor", None) == "system"


@pytest.mark.asyncio
async def test_the_case_screens_read_whether_ticketing_is_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """CTEM-19-UI (#1032, #5258): the behaviours alone answer, no credential and no remote call."""
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    row = _row(org, {"integration": "", "project": ""})
    db = cast(AsyncSession, FakeSession())

    async def _current(db: object, organization_id: object = None) -> object:
        return row

    async def _none(db: object, organization_id: object = None) -> None:
        return None

    monkeypatch.setattr(oc, "current_version", _none)
    assert await tk.ticketing_target(db) == {
        "connected": False,
        "reason": tk.NOT_CONNECTED,
        "settings": tk.SETTINGS_PATH,
    }
    monkeypatch.setattr(oc, "current_version", _current)
    assert (await tk.ticketing_target(db))["connected"] is False
    _row(org, {"integration": "jira-1", "project": "ITS"})
    assert await tk.ticketing_target(db) == {"connected": True, "settings": tk.SETTINGS_PATH}


@pytest.mark.asyncio
async def test_an_event_from_another_integration_or_an_unknown_key_moves_nothing(monkeypatch):
    from app.services.organization import profile as oc

    org = uuid.uuid4()
    case = _case(organization_id=org)
    await tk.ensure_ticket(FakeSession(), case, FakeAdapter(), SYNC, integration="jira-1", now=NOW)
    row = _row(org, {"integration": "jira-1", "project": "ITS"})

    async def _current(db, organization_id=None):
        return row

    monkeypatch.setattr(oc, "current_version", _current)
    db = _SyncSession([case])
    assert (
        await tk.apply_inbound_status(db, provider="jira", integration_id="jira-2", key="ITS-1", status_name="Done")
        is None
    )
    assert (
        await tk.apply_inbound_status(db, provider="jira", integration_id="jira-1", key="ITS-9", status_name="Done")
        is None
    )
    assert tk.managed_ticket(case)["status"] == "open"


@pytest.mark.asyncio
async def test_a_jira_delivery_without_a_status_or_with_a_failure_never_raises(monkeypatch):
    assert await jira_tk.apply_delivery("jira-1", {"issue": {"key": "ITS-1", "fields": {}}}) is None
    assert await jira_tk.apply_delivery("jira-1", {"no": "issue"}) is None

    async def _boom(db, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(tk, "apply_inbound_status", _boom)
    delivery = {"issue": {"key": "ITS-1", "fields": {"status": {"name": "Done", "statusCategory": {"key": "done"}}}}}
    assert await jira_tk.apply_delivery("jira-1", delivery) is None


def test_retest_event_is_declared_platform_wide():
    from app.services import platform_events

    assert tk.CASE_RETEST_REQUESTED in platform_events.PLATFORM_EVENTS
    # A case event: heard only by readers of the case (#933), never platform-wide.
    assert tk.CASE_RETEST_REQUESTED in platform_events.VIEWER_CHECKED_EVENTS
    assert tk.CASE_RETEST_REQUESTED not in platform_events.PLATFORM_WIDE_EVENTS


def test_sync_settings_default_and_parse_from_a_saved_profile():
    target = TicketBehaviorFields.model_validate({"integration": "abc", "project": "ITS"})
    assert target.sync.done_starts_retest is True
    # #5149: a saved create_on (any value) is dropped on read, never refused.
    saved = TicketBehaviorFields.model_validate(
        {"integration": "abc", "project": "ITS", "sync": {"create_on": "always"}}
    )
    assert saved.sync == target.sync
    with pytest.raises(ValueError):
        TicketBehaviorFields.model_validate({"integration": "abc", "project": "ITS", "sync": {"on_reopen": "always"}})


def test_every_fix_has_a_stable_code_the_ui_words() -> None:
    # The UI words the fix from its code (case-ticket.tsx FIX_LABELS), never from the English sentence.
    assert tk.TicketingError("x").fix_code == "check_integration"
    assert tk.TicketingError("x", fix="y", fix_code="map_jira_status").fix_code == "map_jira_status"
    assert tk.TicketingError("x", fix_code="unknown").fix_code == "check_integration"
    assert contract.fix_codes() == {
        "check_integration",
        "reconnect_jira",
        "map_jira_status",
        "choose_servicenow_table",
        "check_servicenow_credentials",
        "relink_case",
        "fix_ticketing_project",
        "grant_jira_create_permission",
        "fix_ticketing_field",
    }


def test_a_jira_failure_names_its_own_fix_2887() -> None:
    # A missing project, a missing permission and a lost connection are three different fixes.
    assert jira_tk.jira_failure(404, "Issue does not exist").fix_code == "fix_ticketing_project"
    assert jira_tk.jira_failure(400, "valid project is required").fix_code == "fix_ticketing_project"
    assert jira_tk.jira_failure(403, "You do not have permission").fix_code == "grant_jira_create_permission"
    assert jira_tk.jira_failure(401, "Unauthorized").fix_code == "reconnect_jira"
    assert jira_tk.jira_failure(None, "connection refused").fix_code == "reconnect_jira"
    assert jira_tk.jira_failure(400, "Field 'summary' is required").fix_code == "reconnect_jira"


class _Resp:
    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        import json

        self.status_code = status
        self.is_success = 200 <= status < 300
        self._body = body or {}
        self.content = json.dumps(self._body).encode()

    def json(self) -> dict[str, Any]:
        return self._body


def _jira_answers(monkeypatch: pytest.MonkeyPatch, answers: dict[str, _Resp | None]) -> list[str]:
    """Patch the Jira request helper: each path suffix answers its response (None: transport failure)."""
    from app.integrations.providers.jira import _common as jira

    calls: list[str] = []

    async def request(method: str, url: str, action: str, **kw: Any):
        calls.append(url)
        for suffix, resp in answers.items():
            if suffix in url:
                if resp is None:
                    return None, "Jira unreachable"
                if not resp.is_success:
                    return resp, f"Jira {resp.status_code}: {resp.json()}"
                return resp, None
        return _Resp(200, {}), None

    monkeypatch.setattr(jira, "jira_request", request)
    return calls


async def test_a_sync_create_on_a_missing_project_records_the_project_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    _jira_answers(monkeypatch, {"/issue": _Resp(400, {"errors": {"project": "valid project is required"}})})
    adapter = jira_tk.JiraAdapter("https://acme.atlassian.net", {}, "NOPE")
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.create(tk.draft_of(_case(), SYNC, provider="jira"))
    assert raised.value.fix_code == "fix_ticketing_project"
    _jira_answers(monkeypatch, {"/issue": _Resp(404)})
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.create(tk.draft_of(_case(), SYNC, provider="jira"))
    assert raised.value.fix_code == "fix_ticketing_project"
    _jira_answers(monkeypatch, {"/issue": _Resp(403)})
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.create(tk.draft_of(_case(), SYNC, provider="jira"))
    assert raised.value.fix_code == "grant_jira_create_permission"
    _jira_answers(monkeypatch, {"/issue": _Resp(401)})
    with pytest.raises(tk.TicketingError) as raised:
        await adapter.create(tk.draft_of(_case(), SYNC, provider="jira"))
    assert raised.value.fix_code == "reconnect_jira"


def _permissions(**held: bool) -> _Resp:
    return _Resp(200, {"permissions": {name: {"havePermission": value} for name, value in held.items()}})


async def test_the_jira_target_check_reads_the_project_and_the_create_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = jira_tk.JiraAdapter("https://acme.atlassian.net", {}, "ITS")
    calls = _jira_answers(
        monkeypatch,
        {
            "/project/ITS": _Resp(200, {"key": "ITS"}),
            "/mypermissions": _permissions(BROWSE_PROJECTS=True, CREATE_ISSUES=True),
        },
    )
    assert (await adapter.check_target()).ok is True
    assert any("/project/ITS" in url for url in calls)

    _jira_answers(monkeypatch, {"/project/ITS": _Resp(404)})
    missing = await adapter.check_target()
    assert missing.ok is False and missing.fix_code == "fix_ticketing_project"

    _jira_answers(
        monkeypatch,
        {"/project/ITS": _Resp(200), "/mypermissions": _permissions(BROWSE_PROJECTS=True, CREATE_ISSUES=False)},
    )
    denied = await adapter.check_target()
    assert denied.ok is False and denied.fix_code == "grant_jira_create_permission"
    assert "CREATE_ISSUES" in denied.problem

    # A lost credential or an unreachable Jira is nothing to judge: never a refusal.
    _jira_answers(monkeypatch, {"/project/ITS": _Resp(401)})
    assert (await adapter.check_target()).ok is None
    _jira_answers(monkeypatch, {"/project/ITS": None})
    assert (await adapter.check_target()).ok is None


async def test_the_save_refuses_a_missing_jira_project_and_keeps_a_valid_one(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = TicketBehaviorFields(integration=str(uuid.uuid4()), project="NOPE")

    async def judged(ok: bool | None, fix_code: str = ""):
        async def check(db, prof):
            return tk.TargetCheck(ok=ok, problem="the project NOPE does not exist", fix_code=fix_code)

        monkeypatch.setattr(tk, "check_target", check)
        return await tk.target_problem(_IntegrationSession("jira"), profile)

    problem = await judged(False, "fix_ticketing_project")
    # The 422 detail names the field and the fix code the form draws on it (UX B1), never only English.
    assert problem and problem["field"] == "project" and problem["code"] == "fix_ticketing_project"
    assert problem["project"] == "NOPE" and problem["message"].startswith("project:")
    denied = await judged(False, "grant_jira_create_permission")
    assert denied and denied["code"] == "grant_jira_create_permission"
    assert await judged(True) is None
    # Jira unreachable or the credential lost: the save goes through.
    assert await judged(None) is None


async def test_the_servicenow_target_check_reads_the_assignment_group(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.servicenow import _common as sn

    rows: list[dict[str, str]] = []

    async def request(method: str, url: str, action: str, **kw: Any):
        assert "sys_user_group" in url
        return _Resp(200, {"result": rows}), None

    monkeypatch.setattr(sn, "sn_request", request)
    adapter = sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident", group="Network team")
    missing = await adapter.check_target()
    assert missing.ok is False and missing.fix_code == "fix_ticketing_project"
    rows.append({"sys_id": "abc"})
    assert (await adapter.check_target()).ok is True
    assert (await sn_tk.ServiceNowAdapter("https://sn.example", {}, "incident").check_target()).ok is True


# #4904: the ticketing eligibility policy, enforced before an agent's create opens a ticket.


def _patch_case() -> CtemCase:
    return _case(remediation_kind="patch", title="Patch CVE-2026-1 on Google Chrome", product_label="Google Chrome")


def _members(*rows: tuple[str, str]) -> dict[str, Any]:
    """A patch case's asset answer: one member per (name, asset id), none read on the fix."""
    assets = [{"name": n, "asset_id": a, "status": "below_fixed", "affected": True} for n, a in rows]
    return {"assets": assets, "asset_count": len(assets), "version_source": "none"}


def _policy_world(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], facts: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fakes the case's own members and the inventory facts; answers the asset answers read, in order."""
    from app.services.ctem.assets import case_versions as versions

    pages: list[dict[str, Any]] = []

    async def members(_db: Any, _case: Any) -> list[dict[str, Any]]:
        return [{"assets": [r["name"]], "open": True} for r in answer["assets"]]

    async def page(_db: Any, _case: Any, _issues: Any) -> dict[str, Any]:
        copy = {**answer, "assets": [dict(r) for r in answer["assets"]]}
        pages.append(copy)
        return copy

    async def read_facts(_db: Any, _org: Any, ids: Any) -> dict[str, dict[str, Any]]:
        return {i: facts[i] for i in ids if i in facts}

    monkeypatch.setattr(versions, "signal_member_issues", members)
    monkeypatch.setattr(versions, "assets_for_case", page)
    monkeypatch.setattr(versions, "eligibility_facts", read_facts)
    return pages


def _seen(days: int) -> dict[str, Any]:
    return {"last_seen": NOW - timedelta(days=days), "owner_enabled": None, "managed": None}


FOUR = _members(("PC-1", "a1"), ("PC-2", "a2"), ("PC-3", "a3"), ("PC-4", "a4"))


@pytest.mark.asyncio
async def test_policy_stale_members_are_left_off_the_ticket_and_stay_members(monkeypatch: pytest.MonkeyPatch):
    facts = {"a1": _seen(1), "a2": _seen(2), "a3": _seen(15), "a4": _seen(15)}
    pages = _policy_world(monkeypatch, FOUR, facts)
    adapter, case = FakeAdapter(), _patch_case()
    sync = TicketingSync(max_asset_age_days=7)
    outcome = await tk.sync_case(FakeSession(), case, adapter, sync, integration="i", create=True, now=NOW)
    assert outcome.action == "created" and adapter.created == 1
    assert _assets_listed("PC-1, PC-2") in outcome.description
    assert "PC-3" not in outcome.description and "PC-4" not in outcome.description
    # The case's asset answer keeps the four members, two set apart stale.
    last = pages[-1]
    assert len(last["assets"]) == 4 and last["policy_apart_count"] == 2
    assert {r["name"]: r.get("policy_apart") for r in last["assets"]} == {
        "PC-1": None,
        "PC-2": None,
        "PC-3": "stale",
        "PC-4": "stale",
    }


@pytest.mark.asyncio
async def test_policy_disabled_owner_is_set_apart_and_an_unreadable_owner_keeps_the_member(
    monkeypatch: pytest.MonkeyPatch,
):
    facts = {
        "a1": {"last_seen": NOW, "owner_enabled": False, "managed": None},
        "a2": {"last_seen": NOW, "owner_enabled": None, "managed": None},
        "a3": {"last_seen": NOW, "owner_enabled": True, "managed": None},
    }
    _policy_world(monkeypatch, FOUR, facts)
    adapter = FakeAdapter()
    sync = TicketingSync(require_enabled_owner=True)
    outcome = await tk.sync_case(FakeSession(), _patch_case(), adapter, sync, integration="i", create=True, now=NOW)
    assert outcome.action == "created"
    assert _assets_listed("PC-2, PC-3, PC-4") in outcome.description


def test_policy_reason_reads_each_rule_and_keeps_what_is_not_known():
    from app.services.ctem.assets import case_versions as versions

    every = TicketingSync(max_asset_age_days=7, require_enabled_owner=True, require_managed=True)
    assert versions.policy_reason(_seen(8), every, NOW) == versions.POLICY_STALE
    assert versions.policy_reason(_seen(6), every, NOW) is None
    assert versions.policy_reason({"managed": False}, every, NOW) == versions.POLICY_UNMANAGED
    assert versions.policy_reason({"owner_enabled": False}, every, NOW) == versions.POLICY_OWNER_DISABLED
    assert versions.policy_reason({}, every, NOW) is None
    assert versions.policy_reason(None, every, NOW) is None
    assert versions.policy_reason({"managed": False, "owner_enabled": False}, SYNC, NOW) is None
    assert not versions.policy_active(SYNC) and versions.policy_active(every)
    assert versions.managed_of({"ownership": {"value": "personal"}}) is False
    assert versions.managed_of({"managed": {"value": True}}) is True
    assert versions.managed_of({}) is None


@pytest.mark.asyncio
async def test_policy_no_eligible_asset_refuses_an_agent_create_with_no_adapter_call(monkeypatch: pytest.MonkeyPatch):
    _policy_world(monkeypatch, FOUR, {a: _seen(30) for a in ("a1", "a2", "a3", "a4")})
    db, adapter, case = FakeSession(), FakeAdapter(), _patch_case()
    sync = TicketingSync(max_asset_age_days=7)
    outcome = await tk.sync_case(db, case, adapter, sync, integration="i", create=True, now=NOW)
    assert outcome.refused["code"] == tk.REFUSED_POLICY_NO_ASSET and "4 stale" in outcome.refused["reason"]
    assert adapter.created == 0 and not outcome.created and case.tickets == []
    assert not [e for e in db.added if getattr(e, "kind", None) == "ticket"]


@pytest.mark.asyncio
async def test_policy_refuses_an_agent_recreate_and_keeps_the_ticket(monkeypatch: pytest.MonkeyPatch):
    _policy_world(monkeypatch, FOUR, {a: _seen(30) for a in ("a1", "a2", "a3", "a4")})
    adapter, case = FakeAdapter(), _patch_case()
    first = await tk.sync_case(FakeSession(), case, adapter, SYNC, integration="i", create=True, now=NOW)
    assert first.action == "created" and adapter.created == 1
    again = await tk.relink_ticket(
        FakeSession(), case, adapter, TicketingSync(max_asset_age_days=7), integration="i", now=NOW
    )
    assert again.refused["code"] == tk.REFUSED_POLICY_NO_ASSET and adapter.created == 1
    assert tk.managed_ticket(case)["key"] == "ITS-1"


@pytest.mark.asyncio
async def test_a_person_create_over_the_policy_opens_the_ticket_with_a_case_note(monkeypatch: pytest.MonkeyPatch):
    _policy_world(monkeypatch, FOUR, {a: _seen(30) for a in ("a1", "a2", "a3", "a4")})
    db, adapter = FakeSession(), FakeAdapter()
    sync = TicketingSync(max_asset_age_days=7)
    outcome = await tk.sync_case(
        db, _patch_case(), adapter, sync, integration="i", create=True, by_person=True, now=NOW
    )
    assert outcome.action == "created" and adapter.created == 1
    notes = [e for e in db.added if getattr(e, "reason", None) == tk.POLICY_OVERRIDE_REASON]
    assert len(notes) == 1 and tk.REFUSED_POLICY_NO_ASSET in notes[0].to_value


@pytest.mark.asyncio
async def test_policy_no_steps_refuses_an_agent_create_without_steps():
    adapter, case = FakeAdapter(), _case()
    sync = TicketingSync(require_steps=True)
    outcome = await tk.sync_case(FakeSession(), case, adapter, sync, integration="i", create=True, now=NOW)
    assert outcome.refused["code"] == tk.REFUSED_POLICY_NO_STEPS and adapter.created == 0
    blank = await tk.sync_case(FakeSession(), case, adapter, sync, integration="i", create=True, steps=["  "], now=NOW)
    assert blank.refused["code"] == tk.REFUSED_POLICY_NO_STEPS and adapter.created == 0
    done = await tk.sync_case(
        FakeSession(), case, adapter, sync, integration="i", create=True, steps=["Update Chrome"], now=NOW
    )
    assert done.action == "created" and adapter.created == 1


class _CommitSession(_SyncSession):
    """Answers the cases by id order from a cursor (#5415) and records what each commit kept."""

    def __init__(self, cases: list[CtemCase]) -> None:
        super().__init__(sorted(cases, key=lambda c: c.id))
        self.commits: list[dict[uuid.UUID, str | None]] = []
        self.statements: list[Any] = []

    async def execute(self, statement):
        self.statements.append(statement)
        params = statement.compile().params
        bound = next((v for k, v in params.items() if k.startswith("id_")), None)
        text = str(statement)
        if bound is None:
            chosen = list(self.cases)
        elif "ctem_cases.id >" in text:
            chosen = [c for c in self.cases if c.id > bound]
        else:
            chosen = [c for c in self.cases if c.id <= bound]
        return type("R", (), {"scalars": lambda self: type("S", (), {"all": lambda s: list(chosen)})()})()

    async def commit(self) -> None:
        self.commits.append({c.id: (tk.managed_ticket(c) or {}).get("status") for c in self.cases})


def _ticketed(org: uuid.UUID, key: str) -> CtemCase:
    return _case(
        organization_id=org,
        tickets=[
            {
                "integration": "i",
                "key": key,
                "status": "open",
                "at": NOW.isoformat(),
                "sync": {"state": "in_sync", "since": NOW.isoformat(), "provider": "jira", "correlation": key},
            }
        ],
    )


def _cursor_world(monkeypatch: pytest.MonkeyPatch, org: uuid.UUID, adapter: FakeAdapter) -> dict[str, Any]:
    from app.services.organization import profile as oc

    row = _row(org, {"integration": "i", "project": "ITS"})
    store: dict[str, Any] = {"cursor": None}

    async def _current(db, organization_id=None):
        return row

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    async def _read():
        return store["cursor"]

    async def _write(case_id):
        store["cursor"] = case_id

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tk, "adapter_for", _adapter)
    monkeypatch.setattr(tk, "read_sync_cursor", _read)
    monkeypatch.setattr(tk, "write_sync_cursor", _write)
    return store


@pytest.mark.asyncio
async def test_a_pass_cut_at_its_deadline_keeps_the_pulls_already_committed(monkeypatch: pytest.MonkeyPatch):
    """#5415: each case commits as it is synced; the pass stops before its deadline and counts the rest deferred."""
    org = uuid.uuid4()
    adapter = FakeAdapter()
    cases = [_ticketed(org, f"ITS-{n}") for n in range(1, 5)]
    for case in cases:
        key = case.tickets[0]["key"]
        adapter.tickets[key] = tk.RemoteTicket(key=key, url="u", status="in_progress", external_status="Doing")
    _cursor_world(monkeypatch, org, adapter)
    db = _CommitSession(cases)
    clock = iter([0.0, 0.0, 10.0, 10.0, 10.0])
    monkeypatch.setattr(tk, "_monotonic", lambda: next(clock))

    counts = await ticket_sync.sync_cases(db, now=NOW + timedelta(minutes=5), deadline=5.0, commit_each=True)

    assert counts["pulled"] == 2 and counts["deferred"] == 2
    assert len(db.commits) == 2
    first, second = db.cases[0].id, db.cases[1].id
    # The pulls of the two processed cases are in the committed state; the rest was never touched.
    assert db.commits[-1][first] == "in_progress" and db.commits[-1][second] == "in_progress"
    assert all(tk.managed_ticket(c)["status"] == "open" for c in db.cases[2:])


@pytest.mark.asyncio
async def test_the_next_pass_resumes_after_the_last_case_committed(monkeypatch: pytest.MonkeyPatch):
    """#5415: no starvation: a pass cut after two cases leaves the cursor there, the next starts at the third."""
    org = uuid.uuid4()
    adapter = FakeAdapter()
    cases = [_ticketed(org, f"ITS-{n}") for n in range(1, 5)]
    for case in cases:
        key = case.tickets[0]["key"]
        adapter.tickets[key] = tk.RemoteTicket(key=key, url="u", status="done", external_status="Done")
    store = _cursor_world(monkeypatch, org, adapter)
    db = _CommitSession(cases)
    ordered = [c.id for c in db.cases]
    clock = iter([0.0, 0.0, 10.0])
    monkeypatch.setattr(tk, "_monotonic", lambda: next(clock, 0.0))

    await ticket_sync.sync_cases(db, now=NOW, deadline=5.0, commit_each=True)
    assert store["cursor"] == ordered[1]

    monkeypatch.setattr(tk, "_monotonic", lambda: 0.0)
    pulled: list[str] = []
    read = adapter.read_status

    async def _tracking(key: str):
        pulled.append(key)
        return await read(key)

    monkeypatch.setattr(adapter, "read_status", _tracking)
    await ticket_sync.sync_cases(db, now=NOW, deadline=5.0, commit_each=True)
    keys = {c.id: c.tickets[0]["key"] for c in db.cases}
    # The third and fourth cases first, then the walk wraps to the first two.
    assert pulled[:2] == [keys[ordered[2]], keys[ordered[3]]]
    assert store["cursor"] == ordered[1]


@pytest.mark.asyncio
async def test_without_commit_each_the_caller_commits_and_no_cursor_is_read(monkeypatch: pytest.MonkeyPatch):
    """The Mobilization tool and the tests keep the contract: the caller commits, the walk starts at the first case."""
    org = uuid.uuid4()
    adapter = FakeAdapter()
    case = _ticketed(org, "ITS-1")
    adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="open", external_status="To Do")
    store = _cursor_world(monkeypatch, org, adapter)
    store["cursor"] = uuid.UUID(int=2**128 - 1)
    db = _CommitSession([case])
    counts = await ticket_sync.sync_cases(db, now=NOW)
    assert counts["pulled"] == 1 and db.commits == []


def test_a_ticket_not_pulled_for_several_cadences_reads_out_of_date():
    """#5415: with a lap of one pass, an open case never says in sync on a status unread for three cadences."""
    case = _ticketed(uuid.uuid4(), "ITS-1")
    limit = tk.read_overdue_after(None, NOW)
    fresh = tk.with_read_age(case, now=NOW + limit - timedelta(seconds=1), lap=None)
    assert fresh[0]["sync"]["state"] == "in_sync" and "read_overdue" not in fresh[0]["sync"]
    late = tk.with_read_age(case, now=NOW + limit + timedelta(seconds=1), lap=None)
    assert late[0]["sync"]["state"] == "out_of_date" and late[0]["sync"]["read_overdue"] is True
    # #6227: read age is never called stale (that word is ticket_follow_up's).
    assert "stale" not in late[0]["sync"]
    assert late[0]["sync"]["since"] == NOW.isoformat()
    # The stored record is never changed by the read.
    assert case.tickets[0]["sync"]["state"] == "in_sync"
    case.state = "resolved"
    assert tk.with_read_age(case, now=NOW + timedelta(days=3), lap=None)[0]["sync"]["state"] == "in_sync"


@pytest.mark.asyncio
async def test_policy_unset_reads_no_eligibility_fact(monkeypatch: pytest.MonkeyPatch):
    from app.services.ctem.assets import case_versions as versions

    _policy_world(monkeypatch, FOUR, {})

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no policy: the inventory facts are never read")

    monkeypatch.setattr(versions, "eligibility_facts", never)
    adapter = FakeAdapter()
    outcome = await tk.sync_case(FakeSession(), _patch_case(), adapter, SYNC, integration="i", create=True, now=NOW)
    assert outcome.action == "created" and _assets_listed("PC-1, PC-2, PC-3, PC-4") in outcome.description
