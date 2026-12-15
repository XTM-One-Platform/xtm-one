"""Trace tools read through a shared agent never reach further than its Chats tab.

A trace holds the conversation it records, and an agent's trace tools read
every user's conversations with it. So a chat turn wires them, whatever
carries them, only for someone who may read the agent's chats
(``traces.may_read_agent_traces``), and a supervision allow-list reads a
target only for a caller who may read that target's chats. Every caller is a
non-admin (rule 19).

A turn that acts for no person gets them only as a sandbox case of an
evaluation with no owning user, Platform Health's evaluation of a sandbox copy
(``helpers.in_ownerless_evaluation``, ``health.identity.in_sandbox_turn``); a
person inside such a case is still gated as one.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import app.services.builtin_tools.traces as traces_module
import pytest
from app.tools.base import ToolCall
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio


def _user():
    return SimpleNamespace(id=uuid.uuid4(), role="user", is_admin=False, email="u@example.com")


def _agent(*, owner=None, company_managed=False, carries=(), tier=None, grantee=None):
    shared = [str(grantee.id)] if grantee is not None and tier else None
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=owner,
        is_company_managed=company_managed,
        builtin_tool_ids=list(carries),
        builtin_allowed_tools=None,
        shared_user_ids=shared,
        shared_user_permissions={str(grantee.id): tier} if shared else None,
        shared_group_ids=None,
        shared_group_permissions=None,
        trace_supervision_target_agent_ids=None,
    )


# ---------------------------------------------------------------------------
# A suite the agent carries itself
# ---------------------------------------------------------------------------


async def _turn(user, agent, turn):
    from app.services.agent_chat import _turn_trace_tool_ids

    return await _turn_trace_tool_ids(object(), user, agent, turn, user_group_ids=[])


@pytest.mark.parametrize("suite", ["inspect_my_traces", "inspect_agent_traces"])
async def test_a_carried_suite_is_not_wired_for_a_company_agent_s_chatter(suite):
    agent = _agent(company_managed=True, owner=uuid.uuid4(), carries=[suite])
    assert await _turn(_user(), agent, [suite]) == set()


@pytest.mark.parametrize("tier", ["read_only", "config"])
async def test_a_carried_suite_is_not_wired_for_a_grantee_without_chat_access(tier):
    user = _user()
    agent = _agent(owner=uuid.uuid4(), carries=["inspect_my_traces"], tier=tier, grantee=user)
    assert await _turn(user, agent, ["inspect_my_traces"]) == set()


async def test_a_carried_suite_is_wired_for_whoever_may_read_the_agent_s_chats():
    owner = _user()
    owned = _agent(owner=owner.id, carries=["inspect_my_traces"])
    assert await _turn(owner, owned, ["inspect_my_traces"]) == {"inspect_my_traces"}
    grantee = _user()
    shared = _agent(owner=uuid.uuid4(), carries=["inspect_my_traces"], tier="config_with_chats", grantee=grantee)
    assert await _turn(grantee, shared, ["inspect_my_traces"]) == {"inspect_my_traces"}


async def test_an_anonymous_caller_gets_no_carried_suite():
    agent = _agent(owner=uuid.uuid4(), carries=["inspect_my_traces"])
    assert await _turn(None, agent, ["inspect_my_traces"]) == set()


# ---------------------------------------------------------------------------
# A turn that acts for no person
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _ownerless(*, case: str | None = "sandbox", evaluation: bool = True):
    """An evaluation with no owning user (*evaluation*), its turn bound to a
    sandbox session of mode *case* (``None``: no session)."""
    from app.api.v1 import helpers
    from app.services.health.sandbox.session import (SandboxSession,
                                                     sandbox_session)

    with contextlib.ExitStack() as stack:
        if evaluation:
            stack.enter_context(helpers.keeping_company_managed_tier(helpers.OWNERLESS_EVALUATION))
        if case is not None:
            stack.enter_context(sandbox_session(SandboxSession(mode=case)))
        yield


@pytest.mark.parametrize(
    ("carried", "wired"),
    [
        (["inspect_my_traces"], {"inspect_my_traces"}),
        (["inspect_my_traces", "inspect_agent_traces"], {"inspect_my_traces", "inspect_agent_traces"}),
        (["agent_builder"], {"inspect_my_traces", "inspect_agent_traces"}),
    ],
)
async def test_an_ownerless_evaluation_s_sandbox_case_gets_the_suites_its_agent_carries(carried, wired):
    agent = _agent(company_managed=True, carries=carried)
    with _ownerless():
        assert await _turn(None, agent, carried) == wired
    assert await _turn(None, agent, carried) == set()


@pytest.mark.parametrize(
    ("case", "evaluation"),
    [
        # An ownerless evaluation of an agent that is no copy: nothing answers a call.
        (None, True),
        # A Platform Health dry run reads live, and a live read has no account.
        ("dry_run", True),
        # A sandbox case that is no ownerless evaluation's.
        ("sandbox", False),
    ],
)
async def test_a_no_person_turn_where_no_recording_answers_gets_no_carried_suite(case, evaluation):
    agent = _agent(company_managed=True, carries=["inspect_my_traces"])
    with _ownerless(case=case, evaluation=evaluation):
        assert await _turn(None, agent, ["inspect_my_traces"]) == set()


async def test_no_other_work_without_a_person_gets_a_carried_suite():
    from app.api.v1 import helpers

    agent = _agent(company_managed=True, carries=["inspect_my_traces"])
    with helpers.keeping_company_managed_tier(helpers.MCP_GLOBAL_KEY):
        assert await _turn(None, agent, ["inspect_my_traces"]) == set()

    @helpers.company_managed_run_scoped
    async def _company_run():
        helpers.mark_company_managed_run(SimpleNamespace(is_company_managed=True), SimpleNamespace(user_id=None))
        assert helpers.in_company_managed_run()
        return await _turn(None, agent, ["inspect_my_traces"])

    assert await _company_run() == set()


@pytest.mark.parametrize("tier", ["read_only", "config"])
async def test_a_person_in_an_ownerless_evaluation_is_still_gated(tier):
    grantee = _user()
    shared = _agent(owner=uuid.uuid4(), carries=["inspect_my_traces"], tier=tier, grantee=grantee)
    company = _agent(company_managed=True, owner=uuid.uuid4(), carries=["inspect_my_traces"])
    with _ownerless():
        assert await _turn(grantee, shared, ["inspect_my_traces"]) == set()
        assert await _turn(_user(), company, ["inspect_my_traces"]) == set()


async def test_a_partner_task_inside_an_ownerless_evaluation_gets_none(monkeypatch):
    import app.a2a.partner_scope as partner_scope

    monkeypatch.setattr(partner_scope, "in_partner_task", lambda: True)
    agent = _agent(company_managed=True, carries=["inspect_my_traces"])
    with _ownerless():
        assert await _turn(None, agent, ["inspect_my_traces"]) == set()


# ---------------------------------------------------------------------------
# A supervision allow-list, read
# ---------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _DB:
    """Answers the targets' load with the given agents."""

    def __init__(self, agents):
        self.agents = list(agents)

    async def execute(self, _stmt):
        return _Rows(self.agents)


class _SessionCtx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *_exc):
        return False


def _trace(agent_id):
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=agent_id,
        assignment_run_id=None,
        source="chat",
        name="chat",
        model="m",
        status="ok",
        started_at=now - timedelta(minutes=5),
        ended_at=now - timedelta(minutes=4),
        duration_ms=60_000.0,
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        total_cost=None,
        error_message=None,
        input="someone else's question",
        output="someone else's answer",
        metadata_json=None,
    )


class _Store:
    def __init__(self, traces):
        self.by_id = {t.id: t for t in traces}

    async def get_trace_detail(self, _db, **kwargs):
        trace = self.by_id.get(kwargs["trace_id"])
        if trace is None:
            raise HTTPException(status_code=404, detail="Trace not found")
        return trace, None, None, None

    async def get_trace_spans(self, **_kwargs):
        return []


def _install(monkeypatch, user, target, traces=()):
    fetched: list[dict] = []
    searched: list[dict] = []
    db = _DB([target])
    monkeypatch.setattr(traces_module, "async_session", lambda: _SessionCtx(db))
    monkeypatch.setattr(traces_module, "build_trace_read_store", lambda: _Store(traces))
    monkeypatch.setattr(traces_module, "_health_refuses_other_agents", lambda: False)
    monkeypatch.setattr(traces_module, "_own_live_run", lambda _agent: None)

    async def _context(_db, _uid):
        return user, []

    async def _fetch(_db, **kwargs):
        fetched.append(kwargs)
        return json.dumps({"traces": []})

    async def _audit(_db, _user, **_kwargs):
        return None

    async def _none_gone(_db, _ids):
        return set()

    async def _no_own_run(_db, _value, *, own_agent_id):
        return None, None

    async def _run_roots(_db, value, *, viewer, group_ids, agent_ids):
        searched.append({"agent_ids": agent_ids})
        return []

    monkeypatch.setattr(traces_module, "_load_user_context", _context)
    monkeypatch.setattr(traces_module, "_fetch_traces", _fetch)
    monkeypatch.setattr(traces_module, "_audit_trace_read", _audit)
    monkeypatch.setattr(traces_module, "_agents_gone", _none_gone)
    monkeypatch.setattr(traces_module, "_own_trace_of_run", _no_own_run)
    monkeypatch.setattr(traces_module, "_supervised_run_root_traces", _run_roots)
    return fetched, searched


def _executor(user, target):
    _defs, executor = traces_module.build_trace_tools(
        db=object(),
        user_id=str(user.id),
        agent_id=str(uuid.uuid4()),
        supervision_target_agent_ids=[str(target.id)],
        allow_cross_agent=True,
    )
    return executor


async def _call(executor, name, **arguments):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


@pytest.mark.parametrize(
    "target_of",
    [
        # A company-managed agent everyone may chat with: its chats are admins'.
        lambda user: _agent(owner=uuid.uuid4(), company_managed=True),
        # A personal agent shared without chat access.
        lambda user: _agent(owner=uuid.uuid4(), tier="config", grantee=user),
    ],
)
async def test_a_supervision_target_whose_chats_the_caller_may_not_read_stays_closed(monkeypatch, target_of):
    user = _user()
    target = target_of(user)
    trace = _trace(target.id)
    fetched, searched = _install(monkeypatch, user, target, [trace])
    executor = _executor(user, target)

    listing = await _call(executor, "inspect_agent_traces", target_agent_id=str(target.id))
    across = await _call(executor, "inspect_agent_traces")
    payload = await _call(executor, "get_trace_payload", trace_id=str(trace.id))
    by_run = await _call(executor, "get_trace_payload", trace_id=str(uuid.uuid4()))

    assert "not allowed to inspect traces for this agent" in str(listing.content)
    assert "requires admin privileges" in str(across.content)
    assert "not allowed to read payloads for this trace" in str(payload.content)
    assert "someone else's" not in str(payload.content)
    assert "trace not found" in str(by_run.content)
    assert fetched == [] and searched == []


async def test_a_supervision_target_whose_chats_the_caller_may_read_is_inspected(monkeypatch):
    user = _user()
    target = _agent(owner=uuid.uuid4(), tier="config_with_chats", grantee=user)
    trace = _trace(target.id)
    fetched, _searched = _install(monkeypatch, user, target, [trace])
    executor = _executor(user, target)

    await _call(executor, "inspect_agent_traces", target_agent_id=str(target.id))
    payload = await _call(executor, "get_trace_payload", trace_id=str(trace.id))

    assert [f["agent_ids"] for f in fetched] == [[str(target.id)]]
    assert "someone else's answer" in str(payload.content)


async def test_the_check_reads_the_rule_of_the_chats_tab():
    user = _user()
    readable = _agent(owner=user.id)
    company = _agent(owner=uuid.uuid4(), company_managed=True)
    db = _DB([readable, company])
    ids = [str(readable.id), str(company.id), "not-a-uuid"]
    assert await traces_module.agents_whose_traces_user_may_read(db, user, ids, []) == {str(readable.id)}
    assert await traces_module.agents_whose_traces_user_may_read(db, None, ids, []) == set()


# ---------------------------------------------------------------------------
# An assignment run, as the user it acts as
# ---------------------------------------------------------------------------


class _RunDB:
    """Loads the run's acting user, the one row the wiring reads."""

    def __init__(self, user):
        self.user = user

    async def get(self, _model, ident):
        return self.user if self.user is not None and ident == self.user.id else None


async def _run_tools(monkeypatch, acting_user, agent, carried):
    from app.api.v1 import helpers
    from app.services.assignment_engine import _add_run_trace_tools
    from app.tools.base import CompositeToolExecutor

    async def _no_groups(_db, _uid):
        return []

    monkeypatch.setattr(helpers, "get_user_group_ids", _no_groups)
    composite = CompositeToolExecutor()
    await _add_run_trace_tools(
        composite, _RunDB(acting_user), agent, list(carried), acting_user.id if acting_user else None
    )
    return set(composite.tool_names)


@pytest.mark.parametrize("carried", [["inspect_my_traces", "inspect_agent_traces"], ["agent_builder"]])
@pytest.mark.parametrize("tier", ["read_only", "config"])
async def test_a_run_a_grantee_without_chat_access_triggers_wires_no_trace_suite(monkeypatch, carried, tier):
    # A manual trigger acts as whoever clicked, and any viewer may click.
    viewer = _user()
    agent = _agent(owner=uuid.uuid4(), carries=carried, tier=tier, grantee=viewer)
    assert await _run_tools(monkeypatch, viewer, agent, carried) == set()


async def test_a_run_of_a_company_agent_wires_no_trace_suite_for_its_non_admin_trigger(monkeypatch):
    viewer = _user()
    agent = _agent(owner=uuid.uuid4(), company_managed=True, carries=["inspect_my_traces"])
    assert await _run_tools(monkeypatch, viewer, agent, ["inspect_my_traces"]) == set()


async def test_a_run_wires_the_suites_for_whoever_may_read_the_agent_s_chats(monkeypatch):
    owner = _user()
    agent = _agent(owner=owner.id, carries=["inspect_my_traces"])
    wired = await _run_tools(monkeypatch, owner, agent, ["inspect_my_traces"])
    assert wired == {"inspect_my_traces", traces_module.TRACE_PAYLOAD_TOOL_NAME}

    grantee = _user()
    shared = _agent(owner=uuid.uuid4(), carries=["agent_builder"], tier="config_with_chats", grantee=grantee)
    wired = await _run_tools(monkeypatch, grantee, shared, ["agent_builder"])
    assert wired == set(traces_module.TRACE_SUITE_IDS) | {traces_module.TRACE_PAYLOAD_TOOL_NAME}


async def test_a_run_with_no_acting_user_wires_no_trace_suite(monkeypatch):
    agent = _agent(owner=uuid.uuid4(), carries=["inspect_my_traces"])
    assert await _run_tools(monkeypatch, None, agent, ["inspect_my_traces"]) == set()
