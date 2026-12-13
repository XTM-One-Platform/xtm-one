"""Roles and capabilities (#4093): the reader, the refusals, the tool guard.

The database is a stand-in: these tests pin who asks what and what they
answer; the SQL runs in ``test_capabilities_postgres.py``.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import capabilities as caps


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Db:
    """A session answering each ``execute`` from a queue and counting them."""

    def __init__(self, *answers):
        self._answers = list(answers)
        self.executed = 0
        self.commits = 0

    async def execute(self, _statement):
        self.executed += 1
        return _Rows(self._answers.pop(0) if self._answers else [])

    async def commit(self):
        self.commits += 1

    def begin_nested(self):
        class _Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


@pytest.fixture(autouse=True)
def _fresh_cache():
    caps.invalidate_cache()
    yield
    caps.invalidate_cache()


def _person(admin: bool = False):
    return SimpleNamespace(id=uuid.uuid4(), is_admin=admin)


ALL = list(caps.CAPABILITIES)
CHAT_ONLY = ["chat.use"]


@pytest.mark.asyncio
async def test_unrestricted_platform_reads_no_group():
    """Every role at every capability (the migration's state): one roles read, no groups read."""
    db = _Db([(ALL, False), (ALL, True)])
    held = await caps.capabilities_of(db, _person())
    assert held == caps.ALL_GENERAL
    assert db.executed == 1
    # Cached: a second person costs nothing.
    assert await caps.capabilities_of(db, _person()) == caps.ALL_GENERAL
    assert db.executed == 1


@pytest.mark.asyncio
async def test_no_role_row_keeps_todays_behaviour():
    """A database the seed has not reached: nobody is narrowed."""
    db = _Db([])
    assert await caps.capabilities_of(db, _person()) == caps.ALL_GENERAL


@pytest.mark.asyncio
async def test_administrator_holds_everything_without_a_read():
    db = _Db()
    assert await caps.capabilities_of(db, _person(admin=True)) == caps.ALL_GENERAL
    assert db.executed == 0


@pytest.mark.asyncio
async def test_union_of_group_roles():
    db = _Db([(ALL, True), (CHAT_ONLY, False)], [(["chat.use"], None), (["agents.create", "unknown.cap"], None)])
    held = await caps.capabilities_of(db, _person())
    assert held == frozenset({"chat.use", "agents.create"})


@pytest.mark.asyncio
async def test_no_group_role_gets_the_platform_default():
    db = _Db([(CHAT_ONLY, True), (ALL, False)], [])
    assert await caps.capabilities_of(db, _person()) == frozenset(CHAT_ONLY)


@pytest.mark.asyncio
async def test_empty_role_stays_restrictive_for_the_general_family():
    """A role saved with no capability gives its members nothing (#5157 review), not the default."""
    db = _Db([(ALL, True), ([], False)], [([], None)])
    assert await caps.capabilities_of(db, _person()) == frozenset()


@pytest.mark.asyncio
async def test_empty_role_grants_no_ctem_capability():
    db = _Db([(list(caps.GENERAL_CAPABILITIES), True), ([], False)], [([], None)])
    assert await caps.ctem_capabilities_of(db, uuid.uuid4()) == frozenset()


@pytest.mark.asyncio
async def test_ctem_only_role_narrows_no_general_capability():
    """The CTEM Viewer role every account carries is skipped by the general family."""
    viewer = [caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW]
    db = _Db([(list(caps.GENERAL_CAPABILITIES), True), (viewer, False)])
    assert await caps.capabilities_of(db, _person()) == caps.ALL_GENERAL
    assert db.executed == 1


@pytest.mark.asyncio
async def test_ctem_only_role_beside_a_narrow_role_keeps_the_default():
    viewer = [caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW]
    db = _Db([(CHAT_ONLY, True), (viewer, False)], [(viewer, None)])
    assert await caps.capabilities_of(db, _person()) == frozenset(CHAT_ONLY)


# The Default role and the "All users" group (#5243).
DEFAULT = caps.BUILTIN_ROLE_CAPABILITIES[caps.DEFAULT_KEY]
OPERATOR = caps.BUILTIN_ROLE_CAPABILITIES[caps.CTEM_OPERATOR_KEY]
ALL_USERS = caps.DEFAULT_MEMBERS_KEY


def test_the_default_role_views_ctem_and_never_decides():
    assert set(DEFAULT) == set(caps.GENERAL_CAPABILITIES) | {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}
    assert caps.CTEM_CASES_DECIDE not in DEFAULT
    assert caps.BUILTIN_ROLES[caps.DEFAULT_KEY][2] is True


def test_a_plain_member_gets_every_general_capability_and_both_views():
    roles = [(frozenset(DEFAULT), True)]
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_GENERAL) == caps.ALL_GENERAL
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_CTEM) == {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}


def test_an_operator_in_all_users_also_decides():
    roles = [(frozenset(DEFAULT), True), (frozenset(OPERATOR), False)]
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_CTEM) == caps.ALL_CTEM
    # The operator role carries no general capability: the general family falls back to All users.
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_GENERAL) == caps.ALL_GENERAL


def test_a_narrowed_member_is_never_widened_by_all_users():
    roles = [(frozenset(DEFAULT), True), (frozenset(CHAT_ONLY), False)]
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_GENERAL) == frozenset(CHAT_ONLY)
    # The narrowed role carries no CTEM capability: the views still come from All users.
    assert caps._resolve(roles, frozenset(DEFAULT), caps.ALL_CTEM) == {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}


def test_a_member_removed_from_all_users_gets_the_platform_default():
    assert caps._resolve([], frozenset(DEFAULT), caps.ALL_CTEM) == {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}


@pytest.mark.asyncio
async def test_the_reader_flags_the_all_users_roles_as_fallback():
    db = _Db([(CHAT_ONLY, False), (DEFAULT, True)], [(DEFAULT, ALL_USERS), (CHAT_ONLY, None)])
    assert await caps.capabilities_of(db, _person()) == frozenset(CHAT_ONLY)


@pytest.mark.asyncio
async def test_ctem_capabilities_of_a_plain_member_are_the_views():
    db = _Db([(DEFAULT, True)], [(DEFAULT, ALL_USERS)])
    assert await caps.ctem_capabilities_of(db, uuid.uuid4()) == {caps.CTEM_SIGNALS_VIEW, caps.CTEM_CASES_VIEW}


@pytest.mark.asyncio
async def test_refusal_names_the_capability(monkeypatch):
    audited = []

    async def _audit(_db, user_id, capability, path):
        audited.append((capability, path))

    monkeypatch.setattr(caps, "_audit_refusal", _audit)
    db = _Db([(CHAT_ONLY, True)], [])
    with pytest.raises(HTTPException) as err:
        await caps.ensure_capability(db, _person(), "agents.create", path="agents.create")
    assert err.value.status_code == 403
    assert err.value.detail["capability"] == "agents.create"
    assert "agents.create" in err.value.detail["message"]
    assert "administrator" in err.value.detail["message"]
    assert audited == [("agents.create", "agents.create")]


def test_clean_and_unknown_capabilities():
    assert caps.clean_capabilities(["chat.use", "nope", "agents.create"]) == ["agents.create", "chat.use"]
    assert caps.unknown_capabilities(["chat.use", "nope"]) == ["nope"]


def test_every_tool_capability_is_known():
    assert set(caps.TOOL_CAPABILITIES.values()) <= caps.ALL_CAPABILITIES


@pytest.mark.asyncio
async def test_tool_guard_refuses_and_lets_through(monkeypatch):
    from app.tools.base import CallableToolExecutor

    calls = []

    async def _create_agent(**kwargs):
        calls.append(kwargs)
        return "created"

    async def _list_agents():
        return "listed"

    executor = CallableToolExecutor()
    executor.register("create_agent", _create_agent)
    executor.register("list_agents", _list_agents)

    async def _refused(user_id, capability, tool_name):
        return caps.refusal_message(capability) if capability == "agents.create" else None

    monkeypatch.setattr(caps, "tool_refusal", _refused)
    caps.guard_tool_capabilities(executor, str(uuid.uuid4()))

    result = await executor.handler("create_agent")(name="x")
    assert result.is_error and result.refused
    assert "agents.create" in result.content
    assert calls == []
    assert await executor.handler("list_agents")() == "listed"


@pytest.mark.asyncio
async def test_tool_refusal_opens_no_session_while_no_role_narrows(monkeypatch):
    """Steady state: a builder tool call costs no session (the builder tools refuse
    bad arguments before opening one, and that contract holds with the guard)."""
    from app.core import database

    def _factory():
        raise AssertionError("the guard opened a database session")

    monkeypatch.setattr(database, "async_session", _factory)
    caps._cache = (False, caps.ALL_CAPABILITIES, float("inf"))
    assert await caps.tool_refusal(str(uuid.uuid4()), "agents.create", "create_agent") is None


@pytest.mark.asyncio
async def test_share_refusal_without_a_bound_person():
    from app.llm import provider_access

    token = provider_access._acting_user.set(None)
    try:
        assert await caps.share_refusal(_Db()) is None
    finally:
        provider_access._acting_user.reset(token)


@pytest.mark.parametrize(
    "module,needle",
    [
        ("app.api.v1.agents", 'require_capability("agents.create")'),
        ("app.api.v1.fleets", 'require_capability("fleets.create")'),
        ("app.api.v1.assignments", 'require_capability("automations.create")'),
        ("app.api.v1.flows", 'require_capability("automations.create")'),
        ("app.api.v1.hooks", 'require_capability("automations.create")'),
        ("app.api.v1.integrations", 'require_capability("integrations.create")'),
        ("app.api.v1.mcp_servers", 'require_capability("integrations.create")'),
        ("app.api.v1.custom_tools", 'require_capability("integrations.create")'),
        ("app.api.v1.knowledge_bases", 'require_capability("knowledge.create")'),
        ("app.api.v1.api_keys", 'require_capability("api.keys")'),
    ],
)
def test_creation_routes_declare_their_capability(module, needle):
    import importlib
    import inspect

    source = inspect.getsource(importlib.import_module(module))
    assert needle in source
