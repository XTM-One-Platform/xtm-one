"""``inspect_agent_traces(target_agent_id=...)`` takes an 8+ hex id prefix (#4751).

The prefix resolves among the agents the caller may supervise (the readable
allow-list and the calling agent; every agent for an admin): one match is the
full id, several are refused naming them, none is refused. Nothing is read or
audited on a refusal, and a prefix is never widened to another agent.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import app.services.builtin_tools.traces as traces_module
from app.tools.base import ToolCall


class _SessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


def _uuid_starting(prefix: str) -> str:
    return str(uuid.UUID(prefix + uuid.uuid4().hex[len(prefix) :]))


def _install(monkeypatch, *, is_admin: bool = False, live_agents=(), traced_agents=()):
    fetched: list[dict] = []
    audits: list[dict] = []
    looked_up: list[str] = []
    monkeypatch.setattr(traces_module, "async_session", lambda: _SessionCtx())
    monkeypatch.setattr(traces_module, "_health_refuses_other_agents", lambda: False)
    monkeypatch.setattr(traces_module, "agent_tool_admin_bypass", lambda user: bool(user.is_admin))

    async def _user(_db, _uid):
        return SimpleNamespace(id=uuid.uuid4(), email="sup@example.com", is_admin=is_admin), []

    async def _readable(_db, _user, agent_ids, _group_ids=None):
        return {str(uuid.UUID(str(i))) for i in agent_ids}

    async def _none_gone(_db, _ids):
        return set()

    async def _audit(_db, _user, **kwargs):
        audits.append(kwargs)

    async def _fetch(_db, **kwargs):
        fetched.append(kwargs)
        return '{"traces": []}'

    async def _ids_by_prefix(_db, _model, prefix, _clauses=(), *, label=None):
        looked_up.append("agents")
        return [(uuid.UUID(a), "name") for a in sorted(live_agents) if a.startswith(prefix)]

    async def _distinct(_db, _column, prefix, _clauses=()):
        looked_up.append("traces")
        return [(uuid.UUID(a), "") for a in sorted(traced_agents) if a.startswith(prefix)]

    monkeypatch.setattr(traces_module, "_load_user_context", _user)
    monkeypatch.setattr(traces_module, "agents_whose_traces_user_may_read", _readable)
    monkeypatch.setattr(traces_module, "_agents_gone", _none_gone)
    monkeypatch.setattr(traces_module, "_audit_trace_read", _audit)
    monkeypatch.setattr(traces_module, "_fetch_traces", _fetch)
    monkeypatch.setattr(traces_module, "ids_by_prefix", _ids_by_prefix)
    monkeypatch.setattr(traces_module, "distinct_ids_by_prefix", _distinct)
    return fetched, audits, looked_up


def _executor(*, supervised: list[str]):
    _defs, executor = traces_module.build_trace_tools(
        db=object(),
        user_id=str(uuid.uuid4()),
        agent_id=str(uuid.uuid4()),
        supervision_target_agent_ids=supervised,
        allow_cross_agent=True,
    )
    return executor


async def _call(executor, **arguments):
    return await executor.execute_tool(ToolCall(id="c", name="inspect_agent_traces", arguments=arguments))


@pytest.mark.asyncio
async def test_a_unique_prefix_of_a_supervised_agent_reads_what_its_full_id_reads(monkeypatch):
    target, other = _uuid_starting("a1b2c3d4"), _uuid_starting("ffff0000")
    fetched, audits, _ = _install(monkeypatch)
    executor = _executor(supervised=[target, other])

    by_full = await _call(executor, target_agent_id=target, rollup_only=True)
    by_prefix = await _call(executor, target_agent_id="A1B2C3D4", rollup_only=True)

    assert by_full.is_error is False and by_prefix.is_error is False, by_prefix.content
    assert by_prefix.content == by_full.content
    assert [f["agent_ids"] for f in fetched] == [[target], [target]]
    assert [a["entity_id"] for a in audits] == [target, target]


@pytest.mark.asyncio
async def test_an_ambiguous_prefix_is_refused_naming_the_candidates_and_nothing_is_read(monkeypatch):
    first, second = _uuid_starting("abcdef01"), _uuid_starting("abcdef01")
    fetched, audits, _ = _install(monkeypatch)
    executor = _executor(supervised=[first, second])

    result = await _call(executor, target_agent_id="abcdef01")

    assert result.is_error is True
    assert first in result.content and second in result.content
    assert "Nothing was done" in result.content
    assert fetched == [] and audits == []


@pytest.mark.asyncio
async def test_a_prefix_of_no_supervised_agent_is_refused_and_never_widened(monkeypatch):
    target = _uuid_starting("11112222")
    outsider = _uuid_starting("33334444")
    fetched, audits, looked_up = _install(monkeypatch, live_agents=[outsider], traced_agents=[outsider])
    executor = _executor(supervised=[target])

    result = await _call(executor, target_agent_id=outsider[:8])

    assert result.is_error is True
    assert "no agent you can see has an id starting with" in result.content
    assert fetched == [] and audits == []
    # A non-admin's prefix is matched against its own scope, never the agents table.
    assert looked_up == []


@pytest.mark.asyncio
async def test_an_admin_prefix_resolves_any_agent_then_a_deleted_one_by_its_traces(monkeypatch):
    live = _uuid_starting("55556666")
    deleted = _uuid_starting("77778888")
    fetched, _audits, looked_up = _install(monkeypatch, is_admin=True, live_agents=[live], traced_agents=[deleted])
    executor = _executor(supervised=[])

    assert (await _call(executor, target_agent_id=live[:8], rollup_only=True)).is_error is False
    assert (await _call(executor, target_agent_id=deleted[:10], rollup_only=True)).is_error is False
    assert [f["agent_ids"] for f in fetched] == [[live], [deleted]]
    assert looked_up == ["agents", "agents", "traces"]


@pytest.mark.asyncio
async def test_a_full_uuid_and_a_malformed_id_behave_as_before(monkeypatch):
    target = str(uuid.uuid4())
    fetched, _audits, looked_up = _install(monkeypatch)
    executor = _executor(supervised=[target])

    assert (await _call(executor, target_agent_id=target, rollup_only=True)).is_error is False
    assert fetched[0]["agent_ids"] == [target] and looked_up == []

    bad = await _call(executor, target_agent_id="not-an-id")
    assert bad.is_error is True and "must be a valid UUID" in bad.content
