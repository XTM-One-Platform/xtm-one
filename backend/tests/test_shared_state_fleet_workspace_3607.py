"""A fleet member's shared state is filed in its home fleet workspace (#3607).

A personal agent that is a home member of a fleet used to create its entries
unfiled, in the scope of whoever the run acted for: a chat run of person A
created the key, a scheduled run acting for person B got "not found" and a
write forked the key into B's scope. New entries are now filed in the home
fleet's workspace (when the caller holds its `config` tier), the key lookup
prefers that filed row and then the caller's own unfiled one (an entry created
before the fix is still found), and the listing flags a personal copy left
beside the filed entry.
"""

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.shared_state as shared_state_service
from app.services.builtin_tools import build_shared_state_tools
from app.services.company_managed_writes import agent_writer
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

NO_DB = cast(AsyncSession, None)
PERSONAL_AGENT = agent_writer(is_company_managed=False)


async def _call(executor: CallableToolExecutor, name: str, /, **arguments: Any) -> ToolResult:
    return await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments))


def _home_fleet(monkeypatch: pytest.MonkeyPatch, workspace: uuid.UUID | None) -> list[Any]:
    seen: list[Any] = []

    async def _read(agent_id: Any) -> Any:
        seen.append(agent_id)
        if workspace is None:
            return None
        return (uuid.uuid4(), "Fleet", (agent_id,), workspace)

    monkeypatch.setattr("app.services.coordination_scope.read_home_fleet", _read)
    return seen


# ── lookup order ──────────────────────────────────────────────────────────────


def _order_by(uid: uuid.UUID | None, prefer: uuid.UUID | None) -> str:
    query = cast(Any, shared_state_service)._visible_state_query(uid, "k", None, PERSONAL_AGENT, prefer)
    return str(query.compile(dialect=cast(Any, postgresql).dialect())).split("ORDER BY", 1)[1]


def test_the_lookup_prefers_the_home_fleet_row_then_the_own_row() -> None:
    order_by = _order_by(uuid.uuid4(), uuid.uuid4())
    assert order_by.index("workspace_id") < order_by.index("user_id"), order_by
    assert "LIMIT" in order_by


def test_without_a_home_fleet_the_lookup_is_unchanged() -> None:
    assert "workspace_id" not in _order_by(uuid.uuid4(), None)


def test_an_anonymous_lookup_also_prefers_the_home_fleet_row() -> None:
    order_by = _order_by(None, uuid.uuid4())
    assert "workspace_id" in order_by and "user_id" not in order_by


# ── where a new row goes ──────────────────────────────────────────────────────


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> "_Result":
        return self

    def first(self) -> Any:
        return self._value


class _Session:
    """No existing row: the upsert takes its create path and records the row."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def get(self, _model: Any, _ident: Any) -> None:
        return None

    async def execute(self, _statement: Any) -> _Result:
        return _Result(None)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


def _tiers(monkeypatch: pytest.MonkeyPatch, readable: list[uuid.UUID], writable: list[uuid.UUID]) -> _Session:
    session = _Session()
    monkeypatch.setattr("app.core.database.async_session", lambda: session)

    async def _workspace_tiers(_db: Any, _user_id: Any) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
        return readable, writable

    monkeypatch.setattr(shared_state_service, "_workspace_tiers", _workspace_tiers)
    return session


@pytest.mark.asyncio
async def test_a_new_entry_is_filed_in_the_home_fleet_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    session = _tiers(monkeypatch, [home], [home])
    answer = await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()), key="demo:pipeline", value={"n": 1}, writer=PERSONAL_AGENT, home_workspace_id=home
    )
    assert [row.workspace_id for row in session.added] == [home]
    assert answer["key"] == "demo:pipeline"


@pytest.mark.asyncio
async def test_a_caller_without_the_config_tier_keeps_an_unfiled_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    session = _tiers(monkeypatch, [home], [])
    await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()), key="k", value={"n": 1}, writer=PERSONAL_AGENT, home_workspace_id=home
    )
    assert [row.workspace_id for row in session.added] == [None]


@pytest.mark.asyncio
async def test_a_company_managed_entry_is_never_filed_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    session = _tiers(monkeypatch, [home], [home])
    await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()),
        key="k",
        value={"n": 1},
        is_company_managed=True,
        writer=agent_writer(is_company_managed=True),
        home_workspace_id=home,
    )
    assert [row.workspace_id for row in session.added] == [None]


@pytest.mark.asyncio
async def test_a_filed_entry_rolls_to_its_archive_key_in_the_same_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    session = _tiers(monkeypatch, [home], [home])
    answer = await shared_state_service.upsert_state(
        user_id=str(uuid.uuid4()),
        key="demo:runs",
        writer=PERSONAL_AGENT,
        home_workspace_id=home,
        retention={"keep_last": 1, "archive_key": "demo:runs-archive"},
        value={"runs": [{"n": 0}]},
        append={"runs": [{"n": 1}]},
    )
    assert sorted((row.key, row.workspace_id) for row in session.added) == [
        ("demo:runs", home),
        ("demo:runs-archive", home),
    ]
    assert answer.get("rolled_to") == "demo:runs-archive", answer


# ── the tools pass the home fleet workspace ───────────────────────────────────


@pytest.mark.asyncio
async def test_a_fleet_member_writes_and_reads_through_its_home_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    agent_id = str(uuid.uuid4())
    seen = _home_fleet(monkeypatch, home)
    upserts: list[dict[str, Any]] = []
    gets: list[dict[str, Any]] = []

    async def _upsert(**kwargs: Any) -> dict[str, Any]:
        upserts.append(kwargs)
        return {"key": kwargs["key"], "value": {}, "notes": [], "workspace_id": str(home)}

    async def _get(**kwargs: Any) -> dict[str, Any]:
        gets.append(kwargs)
        return {"key": kwargs["key"], "status": "active", "value": {"n": 1}, "notes": [], "workspace_id": str(home)}

    monkeypatch.setattr(shared_state_service, "upsert_state", _upsert)
    monkeypatch.setattr(shared_state_service, "get_state", _get)
    # Person A's chat turn, then person B's scheduled run of the same agent.
    for person in (str(uuid.uuid4()), str(uuid.uuid4())):
        _, executor = build_shared_state_tools(NO_DB, person, agent_id, run_id=uuid.uuid4())
        assert not (await _call(executor, "set_shared_state", key="demo:pipeline", value_json='{"n": 1}')).is_error
        assert not (await _call(executor, "get_shared_state", key="demo:pipeline")).is_error
    assert [c["home_workspace_id"] for c in upserts] == [home, home]
    assert [c["workspace_id"] for c in upserts] == [None, None]
    assert [c["prefer_workspace_id"] for c in gets] == [home, home]
    # Read once per build, not once per call.
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_a_namespaced_or_company_managed_agent_ignores_the_home_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _home_fleet(monkeypatch, uuid.uuid4())
    upserts: list[dict[str, Any]] = []

    async def _upsert(**kwargs: Any) -> dict[str, Any]:
        upserts.append(kwargs)
        return {"key": kwargs["key"], "value": {}, "notes": []}

    monkeypatch.setattr(shared_state_service, "upsert_state", _upsert)
    ws = uuid.uuid4()
    builds = [
        build_shared_state_tools(NO_DB, str(uuid.uuid4()), str(uuid.uuid4()), company_managed_agent=True),
        build_shared_state_tools(
            NO_DB, str(uuid.uuid4()), str(uuid.uuid4()), key_namespace=f"workspace:{ws}", workspace_id=ws
        ),
    ]
    for _, executor in builds:
        assert not (await _call(executor, "set_shared_state", key="k", value_json='{"n": 1}')).is_error
    assert [c["home_workspace_id"] for c in upserts] == [None, None]
    assert seen == []


@pytest.mark.asyncio
async def test_list_flags_a_personal_copy_beside_the_fleet_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    home = uuid.uuid4()
    user_id = str(uuid.uuid4())
    _home_fleet(monkeypatch, home)

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        base = {"key": "demo:pipeline", "status": "active", "is_company_managed": False, "user_id": user_id}
        return [
            {**base, "id": str(uuid.uuid4()), "workspace_id": str(home)},
            {**base, "id": str(uuid.uuid4()), "workspace_id": None},
        ]

    monkeypatch.setattr(shared_state_service, "list_states", _list)
    scope = SimpleNamespace(label=lambda _what: "Scope: own.", shared_state_clause=lambda: None)

    async def _resolve(*_args: Any) -> Any:
        return scope

    monkeypatch.setattr("app.services.coordination_scope.resolve_coordination_scope", _resolve)
    _, executor = build_shared_state_tools(NO_DB, user_id, str(uuid.uuid4()))
    result = await _call(executor, "list_shared_state")
    rows = [line for line in result.content.splitlines() if line.startswith("- `")]
    filed, personal = rows
    assert "duplicate key" in filed and "duplicate key" in personal
    assert "personal copy" not in filed
    assert "personal copy: the fleet workspace entry wins" in personal
