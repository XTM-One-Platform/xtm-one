"""CTEM case agent tools (#11545, slice S2): who is offered them and the round-trip.

The four tools act through the same store and rules as the API: an agent lists
and reads cases, splits issues into a manual case, changes owner and state with
a reason, is refused accepted risk, and resolves only with evidence.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.models.ctem_case import CASE_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.builtin_tools import CTEM_CASE_TOOL_NAMES, build_ctem_case_tools, offers_ctem_case_tools
from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_merge
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_history
from app.services.inventory.asset_store import id_prefix
from app.tools.base import ToolCall

ORG = uuid.uuid4()
AGENT = str(uuid.uuid4())
NOW = datetime.now(UTC)
ISSUE = SourceIssue(source="opencti", external_id="vuln--1", name="CVE-2026-1", cvss=9.8)


def _case(**kw) -> CtemCase:
    base = {
        "id": uuid.uuid4(),
        "organization_id": ORG,
        "vertical": "cyber",
        "title": "Upgrade Apache Tomcat to 9.0.98",
        "remediation_kind": "upgrade",
        "keys": ["upgrade:apache/tomcat@9.0.98"],
        "pinned_issues": [],
        "state": "new",
        "state_since": NOW,
    }
    base.update(kw)
    return CtemCase(**base)


class _Db:
    def __init__(self):
        self.commits = 0
        self.added: list = []

    async def commit(self):
        self.commits += 1

    async def flush(self):
        return None

    async def refresh(self, _row: object, **_options: object) -> None:
        return None

    def add(self, row):
        self.added.append(row)

    async def get(self, _model, _id):
        return SimpleNamespace(ctem_vertical=None)

    async def execute(self, _query: object) -> SimpleNamespace:
        # A close reads the case's open items and timers (#2494): none in this fake session.
        # No decision a person cancelled or answered (#4312): first() reads none.
        return SimpleNamespace(scalars=lambda: [], first=lambda: None)

    async def scalars(self, _query: object) -> list:
        # An agent's not_relevant close reads the case's scoping notes, relevance and gate events (#6415): none here.
        return []


@pytest.fixture
def env(monkeypatch):
    """The acting user sees vuln--1; any other user sees nothing of the shared case."""
    seen = SimpleNamespace(db=_Db(), user_id=uuid.uuid4())
    seen.case = _case()
    rows = [CtemCaseIssue(case_id=seen.case.id, source="opencti", external_id="vuln--1", open=True)]
    seen.created = {}

    @asynccontextmanager
    async def _session():
        yield seen.db

    async def _primary(_db):
        return SimpleNamespace(id=ORG)

    async def _list(_db, *, organization_id, vertical):
        assert organization_id == ORG
        return [(seen.case, rows)]

    async def _get(_db: object, case_id: object, *, organization_id: object, **_options: object) -> object:
        if organization_id != ORG:
            return None
        if case_id in seen.created:
            return seen.created[case_id], rows, []
        if case_id != seen.case.id:
            return None
        events = [r for r in seen.db.added if isinstance(r, CtemCaseEvent)]
        return seen.case, rows, events

    async def _create(_db, **kw):
        seen.create_kw = kw
        if not set(kw["member_ids"]) <= kw["visible"]:
            raise rules.CaseRuleError("not an open issue of a case")
        case = _case(title=kw["title"], remediation_kind="manual", keys=[], pinned_issues=list(kw["member_ids"]))
        seen.created[case.id] = case
        return case

    async def _viewer(_db, user_id, vertical, *, fresh=False, members=None, stale_ok=False):
        if str(user_id) == str(seen.user_id):
            return view_of.ViewerView(issues={ISSUE.member_id: ISSUE}, open_ids={ISSUE.member_id})
        return view_of.ViewerView()

    monkeypatch.setattr("app.core.database.async_session", _session)
    monkeypatch.setattr("app.services.organizations.get_primary", _primary)
    monkeypatch.setattr(store, "list_cases", _list)
    monkeypatch.setattr(store, "get_case", _get)
    monkeypatch.setattr(store, "create_manual_case", _create)

    # No case of these tests was merged away (#2289): the merge lookups answer none.
    async def _merged_into(_db: object, case_id: object, *, organization_id: object) -> object:
        return seen.merged.get(case_id)

    async def _merged_with_prefix(_db: object, prefix: str, *, organization_id: object, limit: int = 2) -> list[object]:
        text = id_prefix(prefix)
        return [m for m in seen.merged.values() if text and str(m.case_id).startswith(text)][:limit]

    seen.merged = {}
    monkeypatch.setattr(store, "merged_into", _merged_into)
    monkeypatch.setattr(store, "merged_with_prefix", _merged_with_prefix)

    async def _events(_db: object, case_ids: list[object]) -> dict[object, list[object]]:
        return {cid: [] for cid in case_ids}

    # The list's asset count and the read's version history read the case events (#1694).
    monkeypatch.setattr(case_history, "events_of", _events)
    monkeypatch.setattr(view_of, "viewer_view", _viewer)

    async def _never_deleted(_db: object, _case_id: object) -> None:
        return None

    # No delete audit row in this fake session (#2328): a miss stays "No case".
    monkeypatch.setattr("app.services.ctem.cases.case_delete.deleted_case_answer", _never_deleted)

    # The acting person holds a CTEM decide right (#2441: no right refuses every case tool).
    from app.services.ctem.core import access as ctem_access

    seen.ctem_level = "decide"

    async def _level(_db: object, _user: object) -> str | None:
        return seen.ctem_level

    monkeypatch.setattr(ctem_access, "level", _level)

    # A write's case events (ctem_case.owner_changed on a reassignment, #4053) are recorded, never
    # published: the publisher drops demo cases through its own PostgreSQL session (#3475).
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events

    seen.published = []

    async def _publish(pending: pending_events.PendingEvents | None) -> int:
        items = list(pending.items) if pending else []
        seen.published.extend(name for name, _data, _id in items)
        return len(items)

    monkeypatch.setattr(case_publish, "publish_pending", _publish)

    def _tools(user_id: str):
        defs, executor = build_ctem_case_tools(user_id=user_id, agent_id=AGENT)

        async def call(name: str, **args) -> str:
            result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=args))
            return result.content if isinstance(result.content, str) else str(result.content)

        return defs, call

    seen.defs, seen.call = _tools(str(seen.user_id))
    seen.tools_for = _tools
    return seen


def test_only_the_ctem_remediation_agents_are_offered_the_tools(monkeypatch):
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    assert offers_ctem_case_tools("ctem-remediation-coordinator", is_builtin=True)
    assert offers_ctem_case_tools("ctem-mobilization-analyst", is_builtin=True)
    assert offers_ctem_case_tools("ctem-vuln-prioritization-orchestrator", is_builtin=True)
    assert offers_ctem_case_tools("ctem-threat-response-orchestrator", is_builtin=True)
    assert not offers_ctem_case_tools("ctem-remediation-coordinator", is_builtin=False)
    assert not offers_ctem_case_tools("ctem-assistant", is_builtin=True)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert not offers_ctem_case_tools("ctem-remediation-coordinator", is_builtin=True)


def test_the_case_tools_are_defined(env: SimpleNamespace) -> None:
    assert tuple(d.name for d in env.defs) == CTEM_CASE_TOOL_NAMES


async def test_list_answers_the_cases_and_every_state_count(env):
    body = json.loads(await env.call("list_ctem_cases", state="new", limit=500))
    assert body["counts"] == {state: int(state == "new") for state in CASE_STATES}
    assert body["cases"][0]["title"] == "Upgrade Apache Tomcat to 9.0.98"
    assert body["cases"][0]["max_cvss"] == 9.8


async def test_an_agent_of_a_user_who_sees_no_issue_neither_lists_reads_nor_changes_the_case(env):
    """#11613: the tools render through the acting user's own source read."""
    _, other = env.tools_for(str(uuid.uuid4()))
    listed = json.loads(await other("list_ctem_cases"))
    assert listed["cases"] == [] and set(listed["counts"].values()) == {0}
    assert "No case" in await other("get_ctem_case", case_id=str(env.case.id))
    assert "No case" in await other("update_ctem_case", case_id=str(env.case.id), state="remediating")
    assert env.case.state == "new" and env.db.commits == 0


async def test_an_agent_cannot_name_an_owner_who_sees_none_of_the_issues(env):
    answer = await env.call(
        "update_ctem_case", case_id=str(env.case.id), state="remediating", owner_user_id=str(uuid.uuid4())
    )
    assert answer.startswith("Refused: the owner must be able to see") and env.db.commits == 0


async def test_without_an_acting_user_there_is_no_case(env):
    _, anonymous = env.tools_for("")
    assert "no cases" in await anonymous("list_ctem_cases")
    assert "No case" in await anonymous("get_ctem_case", case_id=str(env.case.id))


async def test_get_shows_where_the_issues_came_from(env):
    body = json.loads(await env.call("get_ctem_case", case_id=str(env.case.id)))
    assert (body["issues"][0]["source"], body["issues"][0]["external_id"]) == ("opencti", "vuln--1")
    assert "No case" in await env.call("get_ctem_case", case_id=str(uuid.uuid4()))


async def test_an_agent_starts_a_case_and_the_event_names_it(env):
    owner = str(env.user_id)
    body = json.loads(
        await env.call("update_ctem_case", case_id=str(env.case.id), state="remediating", owner_user_id=owner)
    )
    assert body["updated"]["state"] == "remediating" and body["updated"]["owner_user_id"] == owner
    events = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "state"]
    assert events and events[0].actor == AGENT and env.db.commits == 1


@pytest.mark.parametrize(
    ("at", "note", "named"),
    [
        (datetime(2026, 12, 22, 7, 49, 36, tzinfo=UTC), "Launch queued for 08:06 UTC", ["08:06 UTC"]),
        (datetime(2026, 12, 17, 17, 1, 46, tzinfo=UTC), "read between 16:53Z and 17:05Z", ["17:05Z"]),
    ],
)
async def test_a_time_after_the_write_is_named_in_the_answer_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, at: datetime, note: str, named: list[str]
) -> None:
    """#6496: the agent gets the fact; the case history keeps its note and no platform correction."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return at

    monkeypatch.setattr(tools_module, "datetime", _Clock)
    body = json.loads(await env.call("update_ctem_case", case_id=str(env.case.id), note=note))
    notes = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "note"]
    assert [(r.actor, r.reason) for r in notes] == [(AGENT, note)]
    assert body["updated"]["time_after_write"] == named
    assert "A planned time is fine" in body["updated"]["time_note"]


async def test_an_agent_never_accepts_risk(env):
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        state="accepted_risk",
        owner_user_id=str(env.user_id),
        reason="compensating control",
    )
    assert answer.startswith("Refused: only a person accepts risk")
    assert env.case.state == "new" and env.db.commits == 0


async def test_resolving_needs_evidence(env):
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), state="resolved")
    assert answer.startswith("Refused: resolving a case needs evidence")
    body = json.loads(
        await env.call("update_ctem_case", case_id=str(env.case.id), state="resolved", evidence="CHG-1234 deployed")
    )
    assert body["updated"]["state"] == "resolved"


async def test_an_answer_on_a_closed_case_is_refused_and_moves_nothing(env: SimpleNamespace) -> None:
    """#2494: a gate answered after a person closed the case runs nothing the decision covered."""
    env.case.state = "accepted_risk"
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        gate={"key": "ctem.validation.non_readonly", "outcome": "answered", "by": "Jane", "option": "approve"},
    )
    assert answer.startswith("Refused: case") and "closed (accepted_risk)" in answer
    assert env.case.state == "accepted_risk" and env.db.commits == 0 and env.db.added == []


async def test_the_tool_closing_a_case_cancels_its_open_work(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2494: update_ctem_case into a closed state cancels through the shared helper, as the agent."""
    from app.services.ctem.cases import case_delete as ctem_case_delete

    calls: list[dict[str, Any]] = []

    async def _cancel(_db: object, case: Any, **kw: Any) -> tuple[list[Any], list[Any]]:
        calls.append({"case": case.id, **kw})
        return [], []

    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    body = json.loads(
        await env.call("update_ctem_case", case_id=str(env.case.id), state="resolved", evidence="CHG-1234 deployed")
    )
    assert body["updated"]["state"] == "resolved"
    assert [c["case"] for c in calls] == [env.case.id]
    assert calls[0]["keep_held"] is True and "moved to resolved" in calls[0]["item_result"]


async def test_create_splits_issues_into_a_manual_case(env):
    body = json.loads(
        await env.call("create_ctem_case", title="Tomcat on the DMZ hosts", issue_ids=["opencti:vuln--1"], reason="x")
    )
    assert body["created"]["remediation_kind"] == "manual"
    assert env.create_kw["member_ids"] == ["opencti:vuln--1"] and env.create_kw["actor"] == AGENT
    assert env.create_kw["visible"] == {"opencti:vuln--1"}
    assert env.db.commits == 1


async def test_create_refuses_an_issue_the_acting_user_cannot_see(env):
    answer = await env.call("create_ctem_case", title="Steal", issue_ids=["opencti:vuln--2"])
    assert answer.startswith("Refused: not an open issue of a case") and env.db.commits == 0


async def test_bad_arguments_are_answered_without_a_write(env):
    assert "first 8+ characters" in await env.call("update_ctem_case", case_id="nope")
    assert "Unknown state" in await env.call("update_ctem_case", case_id=str(env.case.id), state="closed")
    assert "due_at must be" in await env.call("update_ctem_case", case_id=str(env.case.id), due_at="tomorrow")
    assert env.db.commits == 0


def test_module_is_wired_to_the_tool_names():
    slugs = set(tools_module.CTEM_CASE_AGENT_SLUGS)
    assert slugs == {
        "ctem-remediation-coordinator",
        "ctem-mobilization-analyst",
        "ctem-vuln-prioritization-orchestrator",
        "ctem-threat-response-orchestrator",
    }


# ── #891: the validation and ticket references an agent writes on a case ──


async def test_a_passing_retest_resolves_the_case_and_raises_resolved(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import case_publish, case_topics
    from app.services.ctem.scoping import pending_events

    published: list[str] = []

    async def _publish(pending: pending_events.PendingEvents) -> None:
        published.extend(name for name, _data, _id in pending.items)

    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="simulation-42",
            result="passed",
            evidence_type="remediation",
        )
    )
    assert body["updated"]["state"] == "resolved"
    assert env.case.validations[-1]["ref"] == "simulation-42" and env.case.validations[-1]["kind"] == "retest"
    assert case_topics.CASE_RESOLVED in published and env.db.commits == 1
    kinds = {r.kind for r in env.db.added if isinstance(r, CtemCaseEvent)}
    assert {"validation", "state"} <= kinds


async def test_the_agents_conclusive_is_stored_as_given_and_no_class_is_derived(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1810: the agent's conclusive is stored as given; safe_mode and inject_class are no longer arguments."""
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events

    async def _publish(_pending: pending_events.PendingEvents) -> None:
        return None

    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="inject-7",
            result="not_exposed",
            conclusive=False,
        )
    )
    assert body["updated"]["state"] == "new" and "inconclusive" in body["inconclusive"]
    entry = env.case.validations[-1]
    assert entry["conclusive"] is False
    assert "safe_mode" not in entry and "inject_class" not in entry and "warning" not in body


async def test_a_requested_id_with_no_template_is_never_recorded_negative(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events

    async def _publish(_pending: pending_events.PendingEvents) -> None:
        return None

    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="inject-8",
            result="not_exposed",
            not_tested=["CVE-2026-2"],
        )
    )
    assert body["updated"]["state"] == "new" and body["not_tested"] == ["CVE-2026-2"]
    entry = env.case.validations[-1]
    assert entry["conclusive"] is False and "not tested" in entry["note"]


async def test_a_validation_without_its_reference_is_refused(env: SimpleNamespace) -> None:
    answer = await env.call(
        "record_ctem_case_validation", case_id=str(env.case.id), provider="openaev", ref="", result="passed"
    )
    assert answer.startswith("Refused:") and env.db.commits == 0
    assert "No case" in await env.call(
        "record_ctem_case_validation", case_id=str(uuid.uuid4()), provider="openaev", ref="x", result="passed"
    )


async def test_a_ticket_reference_is_written_once_and_updated_in_place(env: SimpleNamespace) -> None:
    first = json.loads(
        await env.call(
            "record_ctem_case_ticket",
            case_id=str(env.case.id),
            integration="jira",
            key="ITS-12",
            url="https://j/ITS-12",
        )
    )
    assert first["updated"]["state"] == "remediating"  # a ticket in flight: the remediation is under way (#1503)
    await env.call("record_ctem_case_ticket", case_id=str(env.case.id), integration="jira", key="ITS-12", status="done")
    assert len(env.case.tickets) == 1
    assert (env.case.tickets[0]["status"], env.case.tickets[0]["url"]) == ("done", "https://j/ITS-12")
    # The same write again changes nothing and writes no event.
    before = len(env.db.added)
    await env.call("record_ctem_case_ticket", case_id=str(env.case.id), integration="jira", key="ITS-12", status="done")
    assert len(env.db.added) == before
    assert (await env.call("record_ctem_case_ticket", case_id=str(env.case.id), integration="jira", key="")).startswith(
        "Refused:"
    )
    assert (
        await env.call("record_ctem_case_ticket", case_id=str(env.case.id), integration="jira", key="A", status="x")
    ).startswith("Refused:")


async def test_the_ticket_sync_tool_goes_through_the_layer(env: SimpleNamespace, monkeypatch) -> None:
    """#917 slice 4: sync_ctem_case_ticket calls ctem_ticketing.sync_one for the case the user sees."""
    from app.services.ctem.cases import case_publish, remediation_preconditions
    from app.services.ctem.ticketing import ticketing as ctem_ticketing

    seen: dict = {}
    priorities: list[object] = []

    async def _sync_one(
        db,
        case,
        *,
        create=False,
        events=None,
        base_url="",
        now=None,
        by_person=False,
        preconditions=(),
        steps=(),
        shown_priority="",
        rewrite_with=(),
    ):
        # #5645: the tool passes the priority the case shows, always as a string.
        priorities.append(shown_priority)
        seen.update(case=case.id, create=create, by_person=by_person, preconditions=list(preconditions))
        if steps:
            seen["steps"] = list(steps)
        if rewrite_with:
            seen["rewrite_with"] = list(rewrite_with)
        if outcome[0]:
            return {"connected": True, **outcome[0], "notes": []}
        return {"connected": True, "action": "created" if create else "pulled", "created": bool(create), "notes": []}

    outcome: list[dict[str, Any]] = [{}]

    async def _preconditions(_db, _case_id) -> list[str]:
        return ["check the repository holds no secrets"]

    async def _publish(_pending) -> None:
        return None

    answered: list[bool] = [False]
    approved: list[tuple[list[str], str]] = [([], "")]

    async def _standing(_db: Any, _case_id: Any) -> ctem_ticketing.MobilizeStanding:
        return ctem_ticketing.MobilizeStanding(answered[0], *approved[0])

    monkeypatch.setattr(ctem_ticketing, "sync_one", _sync_one)
    monkeypatch.setattr(ctem_ticketing, "mobilize_standing", _standing)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _preconditions)
    monkeypatch.setattr(case_publish, "publish_pending", _publish)
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True))
    assert body["connected"] is True and "steps_source" not in body
    # #2947: the chosen option's preconditions travel to the ticket the create opens.
    assert seen == {
        "case": env.case.id,
        "create": True,
        "by_person": False,
        "preconditions": ["check the repository holds no secrets"],
    }
    assert priorities and all(isinstance(p, str) for p in priorities)
    # #2901, #6637: a person approved at the case's Mobilize gate, so the create is theirs.
    answered[0] = True
    await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True)
    assert seen["by_person"] is True
    # #4801, #6005: the steps given travel to the ticket a create opens, the answer naming their source.
    body = json.loads(
        await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True, steps=["1. Upgrade", "Reboot"])
    )
    assert seen.pop("steps") == ["Upgrade", "Reboot"] and body["steps_source"] == ctem_ticketing.STEPS_FROM_ARGUMENT
    # #6005: a flat payload list ties no step to an option: the caller's narrower list wins over it.
    approved[0] = (["Step 1", "Option B only: change the device policy"], ctem_ticketing.STEPS_FROM_PAYLOAD)
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True, steps=["Step 1"]))
    assert seen.pop("steps") == ["Step 1"] and body["steps_source"] == ctem_ticketing.STEPS_FROM_ARGUMENT
    # With no steps given, the flat list is the plan.
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True))
    assert len(seen.pop("steps")) == 2 and body["steps_source"] == ctem_ticketing.STEPS_FROM_PAYLOAD
    # The answered option's own steps win over the caller's.
    approved[0] = (["Apply the approved patch"], ctem_ticketing.STEPS_FROM_OPTION)
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True, steps=["other"]))
    assert (
        seen.pop("steps") == ["Apply the approved patch"] and body["steps_source"] == ctem_ticketing.STEPS_FROM_OPTION
    )
    # #6005 review: no steps_source when no ticket was written (the existing ticket answered again, a refusal).
    outcome[0] = {"action": "pulled", "created": False}
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True, steps=["x"]))
    assert "steps_source" not in body
    seen.pop("steps", None)
    outcome[0] = {"action": "created", "created": True, "refused": "daily cap reached"}
    body = json.loads(await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), create=True, steps=["x"]))
    assert "steps_source" not in body
    seen.pop("steps", None)
    outcome[0] = {}
    # A sync with steps asks the open ticket's steps section to be rewritten; it opens nothing.
    await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), steps=["other"])
    assert "steps" not in seen and seen.pop("rewrite_with") == ["other"]
    await env.call("sync_ctem_case_ticket", case_id=str(env.case.id))
    assert "rewrite_with" not in seen
    assert "No case" in await env.call("sync_ctem_case_ticket", case_id=str(uuid.uuid4()))
    _, other = env.tools_for(str(uuid.uuid4()))
    assert "No case" in await other("sync_ctem_case_ticket", case_id=str(env.case.id))


async def test_the_ticket_sync_tool_moves_and_adopts_through_the_layer(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#5541: move_to and adopt_url reach sync_one, each alone; mixed with another action it is refused."""
    from app.services.ctem.cases import case_publish, remediation_preconditions
    from app.services.ctem.ticketing import ticketing as ctem_ticketing

    seen: list[dict[str, Any]] = []

    async def _sync_one(db: Any, case: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append({k: kwargs.get(k) for k in ("move_to", "adopt_url", "create")})
        return {"connected": True, "action": "moved", "notes": []}

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _empty(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _no(*_a: Any, **_k: Any) -> ctem_ticketing.MobilizeStanding:
        return ctem_ticketing.MobilizeStanding()

    monkeypatch.setattr(ctem_ticketing, "sync_one", _sync_one)
    monkeypatch.setattr(ctem_ticketing, "mobilize_standing", _no)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _empty)
    monkeypatch.setattr(case_publish, "publish_pending", _none)
    await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), move_to="Platform team")
    url = "https://github.com/acme/platform/issues/4408"
    await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), adopt_url=url)
    assert seen == [
        {"move_to": "Platform team", "adopt_url": None, "create": False},
        {"move_to": None, "adopt_url": url, "create": False},
    ]
    refused = await env.call("sync_ctem_case_ticket", case_id=str(env.case.id), move_to="x", create=True)
    assert refused.startswith("Refused:") and len(seen) == 2


async def test_a_gate_pass_is_written_on_the_case_and_an_unknown_gate_is_refused(env: SimpleNamespace) -> None:
    """CTEM-34 (#916): the loop trace shows every gate, passed automatically or waited."""
    body = json.loads(
        await env.call(
            "update_ctem_case",
            case_id=str(env.case.id),
            gate={"key": "ctem.remediation.decision", "outcome": "passed_automatically", "by": "level low"},
        )
    )
    assert body["updated"]["state"] == "remediating"  # the decision gate passed: remediation decided (#1503)
    gates = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value, g.reason) for g in gates] == [
        ("ctem.remediation.decision", "passed_automatically", "level low")
    ]
    commits = env.db.commits
    refused = await env.call(
        "update_ctem_case", case_id=str(env.case.id), gate={"key": "ticket.create", "outcome": "waited"}
    )
    assert refused.startswith("Refused:") and env.db.commits == commits


@pytest.mark.parametrize(
    ("gate", "prefix"),
    [
        ("ctem.analyst_review", "ctem:review:"),
        ("ctem.validation.non_readonly", "ctem:validation:"),
        ("ctem.validation.non_readonly", "ctem:f2:validate:"),
        ("ctem.remediation.decision", "ctem:remediation:"),
        ("ctem.mobilize", "ctem:f1:case-mobilize:"),
        ("ctem.mobilize", "ctem:f2:mobilize:"),
        ("ctem.accept_risk", "ctem:accept-risk:"),
        ("ctem.production_change", "ctem:production-change:"),
        ("ctem.close_without_retest", "ctem:close-without-retest:"),
        ("ctem.scoping.not_relevant", "ctem:scoping-not-relevant:"),
    ],
)
async def test_a_waited_gate_needs_its_open_decision_item(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, gate: str, prefix: str
) -> None:
    """#1954: a gate reaches waited only through its decision; without one the write is refused, nothing written."""
    from app.services.ctem.cases import open_gates

    open_keys: set[str] = set()

    async def _open(_db: object, case_id: str) -> set[str]:
        assert case_id == str(env.case.id)
        return set(open_keys)

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _open)
    if gate == "ctem.close_without_retest":
        # #2798: the end-of-loop close is refused on a case still in scoping.
        env.case.state = "validating"
    commits = env.db.commits
    refused = await env.call(
        "update_ctem_case", case_id=str(env.case.id), state="analyzing", gate={"key": gate, "outcome": "waited"}
    )
    assert refused.startswith("Refused:") and "create_work_item" in refused
    assert env.db.commits == commits and env.db.added == []
    # Another gate's decision is not this gate's decision.
    open_keys.add(f"ctem:other:{uuid.uuid4()}")
    assert (
        await env.call("update_ctem_case", case_id=str(env.case.id), gate={"key": gate, "outcome": "waited"})
    ).startswith("Refused:")
    open_keys.add(prefix + str(env.case.id))
    body = json.loads(
        await env.call("update_ctem_case", case_id=str(env.case.id), gate={"key": gate, "outcome": "waited"})
    )
    assert "updated" in body
    written = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in written] == [(gate, "waited")]


@pytest.mark.parametrize("outcome", ["waited", "passed_automatically"])
async def test_close_without_retest_is_refused_on_a_case_still_in_scoping(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """#2798: a case in scoping closes through ctem.scoping.not_relevant; nothing is written."""
    from app.services.ctem.cases import open_gates

    async def _open(_db: object, case_id: str) -> set[str]:
        return {f"ctem:close-without-retest:{case_id}"}

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _open)
    commits = env.db.commits
    refused = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        gate={"key": "ctem.close_without_retest", "outcome": outcome},
    )
    assert refused.startswith("Refused:") and "ctem.scoping.not_relevant" in refused
    assert env.db.commits == commits and env.db.added == []


async def test_a_pass_or_an_answer_needs_no_decision_item(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1954: only waited rests on a decision item; a pass or an answer is written as before."""
    from app.services.ctem.cases import open_gates

    async def _never(_db: object, _case_id: str) -> set[str]:
        raise AssertionError("read only for a waited gate")

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _never)
    for outcome in ("passed_automatically", "answered"):
        body = json.loads(
            await env.call(
                "update_ctem_case", case_id=str(env.case.id), gate={"key": "ctem.analyst_review", "outcome": outcome}
            )
        )
        assert "updated" in body


async def test_a_move_to_waiting_decision_needs_an_open_decision_of_the_case(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2782: an agent's bare move to waiting_decision rests on an open ctem:<x>:<case id> decision."""
    from app.services.ctem.cases import open_gates

    open_keys: set[str] = set()

    async def _open(_db: object, case_id: str) -> set[str]:
        assert case_id == str(env.case.id)
        return set(open_keys)

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _open)
    commits = env.db.commits
    refused = await env.call(
        "update_ctem_case", case_id=str(env.case.id), state="waiting_decision", reason="needs the asset owner"
    )
    assert refused.startswith("Refused:") and "create_work_item" in refused and "nothing was written" in refused
    assert env.db.commits == commits and env.db.added == []
    # Another case's decision does not count.
    open_keys.add(f"ctem:evidence:{uuid.uuid4()}")
    assert (
        await env.call("update_ctem_case", case_id=str(env.case.id), state="waiting_decision", reason="x")
    ).startswith("Refused:")
    open_keys.add(f"ctem:evidence:{env.case.id}")
    body = json.loads(
        await env.call("update_ctem_case", case_id=str(env.case.id), state="waiting_decision", reason="x")
    )
    assert "updated" in body


async def test_a_note_that_waits_for_a_person_is_written_and_warns_without_a_card(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#7190: the note is stored as the agent wrote it; the answer says no decision card is open."""
    from app.services.ctem.cases import open_gates

    open_keys: set[str] = set()

    async def _open(_db: object, _case_id: str) -> set[str]:
        return set(open_keys)

    monkeypatch.setattr(open_gates, "open_gate_item_keys", _open)
    note = "The upgrade plan is ready; this waits for a person."
    body = json.loads(await env.call("update_ctem_case", case_id=str(env.case.id), note=note))
    assert "note" in body["updated"]["changed"]
    assert any(getattr(row, "reason", None) == note for row in env.db.added)
    assert "no decision card" in body["updated"]["warning"]
    open_keys.add(f"ctem:mobilize:{env.case.id}")
    body = json.loads(await env.call("update_ctem_case", case_id=str(env.case.id), note=note))
    assert "warning" not in body["updated"]


_FIGURE_SOURCES = {"cost": "plan", "expected_loss_before": "what-if", "expected_loss_after": "what-if"}
#: The case facts every remediation call passes (#4793).
SUMMARY = (
    "A passive scan by the attack surface source on Monday found HTTP/2 enabled on the public gateway; "
    "the validation scenario reproduced the rapid reset and the gateway stopped answering. Decide now: "
    "the gateway carries the customer portal."
)
_REMEDIATION_OPTIONS = [
    {
        "key": "A",
        "label": "Disable HTTP/2",
        "cost": 6000,
        "expected_loss_before": 500,
        "expected_loss_after": 50,
        "sources": _FIGURE_SOURCES,
    },
    {
        "key": "B",
        "label": "Upgrade",
        "cost": 45000,
        "expected_loss_before": 500,
        "expected_loss_after": 10,
        "sources": _FIGURE_SOURCES,
    },
]


def _remediation_env(
    monkeypatch: pytest.MonkeyPatch, *, pin: str | None, threshold: float | None, opencrq: bool = True
) -> list[dict[str, Any]]:
    """CTEM-17: the fleet catalog, the profile threshold, OpenCRQ access and the work item writer, faked.

    The case has no owning fleet here, so the gate reads the caller's home fleet (#3611).
    """
    from app.services import fleet_autonomy, fleet_runs
    from app.services import work_item as work_item_module
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq
    from app.services.organization import profile as organization_context

    fleet_id = uuid.uuid4()

    async def _homes(_db: object, _agents: object) -> dict[uuid.UUID, SimpleNamespace]:
        return {uuid.UUID(AGENT): SimpleNamespace(fleet_id=fleet_id)}

    async def _autonomy(_db: object, _fleet: object) -> tuple[str, list[dict[str, str]]]:
        gate: dict[str, str] = {"key": "ctem.remediation.decision", "impact": "high"}
        if pin:
            gate["pin"] = pin
        return "low", [gate]

    async def _connection(_db: object, _user: object) -> tuple[str, dict[str, str]] | str:
        return ("https://crq", {}) if opencrq else "no access"

    async def _version(_db: object, _org: object = None) -> SimpleNamespace:
        return SimpleNamespace(profile={"risk_appetite": {"approval_threshold": threshold}})

    created: list[dict[str, Any]] = []

    async def _create(**kw: Any) -> dict[str, str]:
        created.append(kw)
        return {"id": "item-1"}

    async def _no_owner(_db: object, _case: object) -> dict[str, Any]:
        return {"slug": "ctem-loop", "name": "CTEM loop", "active": False, "fleet_id": None}

    monkeypatch.setattr(ctem_case_routing, "owner_view", _no_owner)
    monkeypatch.setattr(fleet_runs, "home_fleet_defaults_of", _homes)
    monkeypatch.setattr(fleet_autonomy, "fleet_autonomy_for_run", _autonomy)
    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", _connection)
    monkeypatch.setattr(organization_context, "current_version", _version)
    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    return created


async def test_the_remediation_decision_is_decided_by_policy_out_of_the_box(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = _remediation_env(monkeypatch, pin=None, threshold=None)
    body = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="A",
        )
    )
    assert body["decided"] is True and body["option"] == "A" and created == []
    gates = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in gates] == [("ctem.remediation.decision", "passed_automatically")]
    assert env.db.commits == 1


async def test_the_remediation_decision_waits_above_a_set_threshold_as_one_unified_decision(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = _remediation_env(monkeypatch, pin=None, threshold=100)
    body = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="A",
        )
    )
    assert body["decided"] is False and body["decision_item_id"] == "item-1"
    (item,) = created
    assert item["needs_human"] is True and item["ask"]["recommendation"] == "A"
    assert item["correlation_key"] == f"ctem:remediation:{env.case.id}"
    gates = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [g.to_value for g in gates] == ["waited"]
    assert "expected loss 500" in body["reason"]
    trail = [r.reason or "" for r in env.db.added if isinstance(r, CtemCaseEvent)]
    assert trail and all("500" not in t and "cost" not in t and "threshold 100" not in t for t in trail)


async def test_a_decider_without_opencrq_read_gets_no_figures_on_the_waiting_decision(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None, opencrq=False)
    body = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="B",
        )
    )
    assert body["figures_shown"] is False
    assert all("expected loss" not in o["effect"] for o in created[0]["ask"]["options"])


async def test_a_person_answer_is_written_on_the_case(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _remediation_env(monkeypatch, pin="wait", threshold=None)
    body = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="A",
            answered_by="user-1",
            answered_option="B",
        )
    )
    assert body == {"decided": True, "option": "B", "by": "user-1"}
    gates = [r for r in env.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.to_value, g.reason, g.evidence) for g in gates] == [("answered", "user-1", "B")]


async def test_unsourced_figures_are_refused_before_any_gate_or_ticket(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2935 replay: a sourced loss before, an unsourced cost and loss after: refused, nothing written."""
    created = _remediation_env(monkeypatch, pin=None, threshold=2000)
    option = {
        "key": "connect_scanner",
        "label": "Connect a vulnerability scanner",
        "cost": 1600,
        "expected_loss_before": 1702,
        "expected_loss_after": 1500,
        "sources": {"expected_loss_before": "scenario runs"},
    }
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=[option],
        recommendation="connect_scanner",
    )
    assert answer.startswith("Refused: option connect_scanner gives cost, expected_loss_after with no source")
    assert "not_priced_reason" in answer and answer.endswith("Nothing was changed.")
    assert created == [] and env.db.added == [] and env.db.commits == 0


# ── #2930: a failed remediation decision leaves a trace on the case ──


async def test_a_failed_remediation_decision_writes_a_note_on_the_case(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.decisions import remediation_decision as decision_rules

    created = _remediation_env(monkeypatch, pin="wait", threshold=None)

    def _boom(*_args: object, **_kw: object) -> dict[str, Any]:
        raise ValueError("ask.options is read by a person and holds a UUID")

    monkeypatch.setattr(decision_rules, "decision_ask", _boom)
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=_REMEDIATION_OPTIONS,
        recommendation="A",
    )
    assert answer.startswith("Error: the remediation decision could not be recorded")
    assert "a note on the case says the decision is still owed" in answer
    assert f"ctem:remediation:{env.case.id}" in answer
    assert created == []
    events = [r for r in env.db.added if isinstance(r, CtemCaseEvent)]
    assert [e.kind for e in events] == ["note"]
    assert events[0].case_id == env.case.id and events[0].actor == AGENT
    assert "ctem.remediation.decision" in events[0].reason and "holds a UUID" in events[0].reason
    assert env.db.commits == 1


async def test_an_unexpected_failure_is_noted_by_its_class_only(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.decisions import remediation_decision as decision_rules

    _remediation_env(monkeypatch, pin="wait", threshold=None)

    def _boom(*_args: object, **_kw: object) -> dict[str, Any]:
        raise RuntimeError("internal detail")

    monkeypatch.setattr(decision_rules, "decision_ask", _boom)
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=_REMEDIATION_OPTIONS,
        recommendation="A",
    )
    assert "(an unexpected error)" in answer
    (note,) = [r for r in env.db.added if isinstance(r, CtemCaseEvent)]
    assert "an unexpected error" in note.reason and "internal detail" not in note.reason


async def test_a_failure_before_the_case_is_read_writes_nothing(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _broken(_db: object) -> object:
        raise RuntimeError("no organization")

    monkeypatch.setattr("app.services.organizations.get_primary", _broken)
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=_REMEDIATION_OPTIONS,
        recommendation="A",
    )
    assert answer.startswith("Error:") and answer.endswith("nothing was changed.")
    assert env.db.added == [] and env.db.commits == 0


def test_a_decision_filed_by_hand_under_the_remediation_key_shows_waiting_on_the_case_page() -> None:
    """#2930: no gate event on the case, only the item keyed ctem:remediation:<case id>: the page shows it waits."""
    from app.services.ctem.cases import gate_keys
    from app.services.ctem.decisions import case_gate_records as gate_records

    case_id = str(uuid.uuid4())
    assert gate_keys.item_keys(case_id)[f"ctem:remediation:{case_id}"] == "ctem.remediation.decision"
    (record,) = gate_records.resolve(
        [],
        [
            {
                "gate": "ctem.remediation.decision",
                "work_item_id": "item-1",
                "decision": {"status": "open", "created_at": NOW, "ask": {"options": []}},
            }
        ],
    )
    assert record["key"] == "ctem.remediation.decision" and record["status"] == "waiting"
    assert record["work_item_id"] == "item-1"


# ── #2037: a duplicate is merged by the loop, never deleted ──


async def test_an_agent_merges_a_duplicate_into_the_case_it_names(env: SimpleNamespace, monkeypatch) -> None:
    duplicate = _case(title="Upgrade windows to a fixed version", keys=["upgrade:-/windows@latest"])
    env.created[duplicate.id] = duplicate
    calls: list[dict[str, Any]] = []
    covers: list[dict[str, Any]] = []

    async def _merge(_db, **kw):
        calls.append(kw)
        kw["not_covered"] += covers
        return env.case

    monkeypatch.setattr(case_merge, "merge_cases", _merge)
    body = json.loads(
        await env.call("merge_ctem_cases", target_id=str(env.case.id), case_ids=[str(duplicate.id)], reason="same fix")
    )
    assert body["merged"] == [str(duplicate.id)] and body["into"]["id"] == str(env.case.id)
    assert calls[0]["actor"] == AGENT and calls[0]["source_ids"] == [duplicate.id]
    assert calls[0]["target_id"] == env.case.id and calls[0]["reason"] == "same fix"
    assert env.db.commits == 1 and "not_covered" not in body
    # #6726: what an accepted survivor does not cover is named, so the agent knows it is decided on its own.
    covers.append({"name": "CVE-2026-1002", "devices": ["srv-a"]})
    body = json.loads(await env.call("merge_ctem_cases", target_id=str(env.case.id), case_ids=[str(duplicate.id)]))
    assert body["not_covered"]["count"] == 1 and body["not_covered"]["issues"] == covers


async def test_a_merge_of_a_case_the_agent_does_not_see_is_refused(env: SimpleNamespace, monkeypatch) -> None:
    async def _merge(_db, **kw):
        raise AssertionError("no merge on a case the acting person does not see")

    monkeypatch.setattr(case_merge, "merge_cases", _merge)
    unseen = str(uuid.uuid4())
    assert "No case" in await env.call("merge_ctem_cases", target_id=str(env.case.id), case_ids=[unseen])
    _, other = env.tools_for(str(uuid.uuid4()))
    assert "No case" in await other("merge_ctem_cases", target_id=str(env.case.id), case_ids=[unseen])
    assert "first 8+ characters" in await env.call("merge_ctem_cases", target_id=str(env.case.id), case_ids=[])
    assert env.db.commits == 0


async def test_a_merge_rule_refusal_writes_nothing(env: SimpleNamespace, monkeypatch) -> None:
    async def _merge(_db, **kw):
        raise rules.CaseRuleError("the surviving case cannot also be merged into itself")

    monkeypatch.setattr(case_merge, "merge_cases", _merge)
    answer = await env.call("merge_ctem_cases", target_id=str(env.case.id), case_ids=[str(env.case.id)])
    assert answer.startswith("Refused: the surviving case") and env.db.commits == 0


def test_a_case_names_the_simulations_its_derived_items_are_matched_on() -> None:
    """#2389: the delete cascade reads the case's validation references and attack-path hops."""
    from app.services.ctem.cases import case_delete

    case = _case(
        validations=[{"provider": "openaev", "ref": "sim-1"}, {"provider": "openaev", "ref": "sim-1"}, {"ref": ""}],
        attack_path={"hops": [{"simulation": "sim-2"}, {"simulation": None}]},
    )
    assert case_delete.case_simulations(case) == ["sim-1", "sim-2"]
    assert case_delete.case_simulations(_case()) == []


def test_delete_points_to_merge_for_duplicates(env: SimpleNamespace) -> None:
    described = {d.name: d.description for d in env.defs}
    assert "still matching: reopens" in described["delete_ctem_cases"]
    assert "merge duplicates" in described["delete_ctem_cases"]
    assert "never reopens" in described["merge_ctem_cases"]


# ── #4245: the write tools take the 8+ character case-id prefix the read takes ──


@pytest.fixture
def prefixes(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The prefix lookups answer the env's cases and an optional deleted id."""
    env.deleted = []

    async def _with_prefix(_db: object, prefix: str, *, organization_id: object, limit: int = 2) -> list[uuid.UUID]:
        text = id_prefix(prefix)
        ids = sorted([env.case.id, *env.created], key=str)
        return [i for i in ids if text and str(i).startswith(text)][:limit]

    async def _deleted(_db: object, prefix: str, *, limit: int = 5) -> list[uuid.UUID]:
        text = id_prefix(prefix)
        return [d for d in env.deleted if text and str(d).startswith(text)][:limit]

    async def _tombstone(_db: object, case_id: object) -> str | None:
        return f"Case {case_id} was deleted." if case_id in env.deleted else None

    monkeypatch.setattr(store, "case_ids_with_prefix", _with_prefix)
    monkeypatch.setattr("app.services.ctem.cases.case_delete.deleted_with_prefix", _deleted)
    monkeypatch.setattr("app.services.ctem.cases.case_delete.deleted_case_answer", _tombstone)
    return env


def _twin(of: uuid.UUID) -> uuid.UUID:
    """Another case id sharing the first 8 characters of *of*."""
    text = str(of)
    return uuid.UUID(text[:9] + ("0" if text[9] != "0" else "1") + text[10:])


async def test_update_takes_a_unique_prefix_and_answers_the_full_id(prefixes: SimpleNamespace) -> None:
    body = json.loads(
        await prefixes.call("update_ctem_case", case_id=str(prefixes.case.id)[:8], state="analyzing", reason="triage")
    )
    assert body["updated"]["id"] == str(prefixes.case.id)
    assert prefixes.case.state == "analyzing" and prefixes.db.commits == 1


async def test_an_ambiguous_prefix_is_refused_with_its_ids_and_nothing_is_written(prefixes: SimpleNamespace) -> None:
    twin = _case(id=_twin(prefixes.case.id))
    prefixes.created[twin.id] = twin
    answer = await prefixes.call("update_ctem_case", case_id=str(prefixes.case.id)[:8], state="analyzing", reason="r")
    assert "matches several cases" in answer
    assert str(prefixes.case.id) in answer and str(twin.id) in answer
    assert prefixes.case.state == "new" and prefixes.db.commits == 0


@pytest.mark.parametrize("bad", ["abc", "1234567", "zzzzzzzz", "not-an-id"])
async def test_a_short_or_non_hex_id_is_refused_on_read_and_write(prefixes: SimpleNamespace, bad: str) -> None:
    # A case, a merged and a deleted id that start with the short value: its length alone refuses it.
    start = bad if bad in ("abc", "1234567") else "0"
    live, merged, deleted = (uuid.UUID(f"{start:0<8}-0000-4000-8000-00000000000{n}") for n in (1, 2, 3))
    prefixes.case.id = live
    prefixes.merged[merged] = store.MergedCase(case_id=merged, survivor_id=live, at=NOW, actor="agent")
    prefixes.deleted.append(deleted)
    for tool, args in (
        ("get_ctem_case", {}),
        ("update_ctem_case", {"state": "analyzing", "reason": "r"}),
        ("record_ctem_case_ticket", {"integration": "jira", "key": "SEC-1"}),
    ):
        assert "first 8+ characters" in await prefixes.call(tool, case_id=bad, **args), tool
    assert prefixes.db.commits == 0


async def test_a_deleted_case_prefix_is_refused_on_a_write(prefixes: SimpleNamespace) -> None:
    gone = uuid.UUID("ffffffff-0000-4000-8000-000000000001")
    prefixes.deleted.append(gone)
    answer = await prefixes.call("update_ctem_case", case_id="ffffffff", state="analyzing", reason="r")
    assert answer == f"Case {gone} was deleted." and prefixes.db.commits == 0


async def test_a_merged_away_prefix_names_its_survivor_and_writes_nothing(prefixes: SimpleNamespace) -> None:
    merged_id = uuid.UUID("eeeeeeee-0000-4000-8000-000000000001")
    prefixes.merged[merged_id] = store.MergedCase(
        case_id=merged_id, survivor_id=prefixes.case.id, at=NOW, actor="agent"
    )
    answer = await prefixes.call("update_ctem_case", case_id="eeeeeeee", state="analyzing", reason="r")
    assert answer.startswith(f"Case {merged_id} was merged into {prefixes.case.id}")
    assert prefixes.case.state == "new" and prefixes.db.commits == 0
    # The read still follows the merge to the survivor (#2289).
    assert str(prefixes.case.id) in await prefixes.call("get_ctem_case", case_id="eeeeeeee")


async def test_the_ticket_write_takes_a_unique_prefix(prefixes: SimpleNamespace) -> None:
    body = json.loads(
        await prefixes.call(
            "record_ctem_case_ticket", case_id=str(prefixes.case.id)[:8], integration="jira", key="SEC-1"
        )
    )
    assert body["updated"]["id"] == str(prefixes.case.id) and prefixes.db.commits == 1


async def test_bulk_update_resolves_each_prefix_and_fails_the_ambiguous_one(prefixes: SimpleNamespace) -> None:
    body = json.loads(
        await prefixes.call(
            "bulk_update_ctem_cases", case_ids=[str(prefixes.case.id)[:8], "zz"], state="analyzing", reason="r"
        )
    )
    assert body["updated"] == [str(prefixes.case.id)[:8]]
    assert body["failed"][0]["id"] == "zz" and "first 8+ characters" in body["failed"][0]["reason"]


async def test_merge_takes_prefixes_and_refuses_the_whole_call_on_one_ambiguous_id(
    prefixes: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    duplicate = _case(id=uuid.UUID("dddddddd-0000-4000-8000-000000000001"), keys=["upgrade:-/windows@latest"])
    prefixes.created[duplicate.id] = duplicate
    calls: list[dict[str, Any]] = []

    async def _merge(_db: object, **kw: Any) -> CtemCase:
        calls.append(kw)
        return prefixes.case

    monkeypatch.setattr(case_merge, "merge_cases", _merge)
    body = json.loads(
        await prefixes.call("merge_ctem_cases", target_id=str(prefixes.case.id)[:8], case_ids=["dddddddd"])
    )
    assert body["merged"] == [str(duplicate.id)]
    assert calls[0]["target_id"] == prefixes.case.id and calls[0]["source_ids"] == [duplicate.id]

    twin = _case(id=_twin(duplicate.id))
    prefixes.created[twin.id] = twin
    answer = await prefixes.call("merge_ctem_cases", target_id=str(prefixes.case.id), case_ids=["dddddddd"])
    assert "matches several cases" in answer and len(calls) == 1


async def test_delete_and_rescope_resolve_prefixes_before_any_change(
    prefixes: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import case_delete, case_rescope_run

    async def _admin(_model: object, _id: object) -> SimpleNamespace:
        return SimpleNamespace(id=_id, is_admin=True, ctem_vertical=None)

    monkeypatch.setattr(prefixes.db, "get", _admin)
    selected: list[list[uuid.UUID]] = []

    async def _select(_db: object, **kw: Any) -> tuple[list[object], list[str]]:
        selected.append(kw["case_ids"])
        return [], []

    async def _delete(_db: object, cases: list[object], **_kw: Any) -> dict[str, Any]:
        return {"deleted": []}

    rescoped: list[list[uuid.UUID]] = []

    async def _rescope(_db: object, **kw: Any) -> dict[str, Any]:
        rescoped.append(kw["case_ids"])
        return {"rescoped": []}

    monkeypatch.setattr(case_delete, "select_cases", _select)
    monkeypatch.setattr(case_delete, "delete_cases", _delete)
    monkeypatch.setattr(case_delete, "hand_off_released", lambda result: result)
    monkeypatch.setattr(case_rescope_run, "rescope", _rescope)
    short = str(prefixes.case.id)[:8]
    await prefixes.call("delete_ctem_cases", case_ids=[short])
    await prefixes.call("rescope_ctem_cases", case_ids=[short])
    assert selected == [[prefixes.case.id]] and rescoped == [[prefixes.case.id]]

    twin = _case(id=_twin(prefixes.case.id))
    prefixes.created[twin.id] = twin
    assert "matches several cases" in await prefixes.call("delete_ctem_cases", case_ids=[short])
    assert "matches several cases" in await prefixes.call("rescope_ctem_cases", case_ids=[short])
    assert len(selected) == 1 and len(rescoped) == 1
