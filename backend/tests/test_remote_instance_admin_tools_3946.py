"""An administrator's agent of another instance tests an integration and runs a CTEM pass (#3946).

Recorded data only: the session and the user are stubs. The proposal review tools were removed with #5187.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.builtin_tools import ctem as ctem_tools
from app.services.builtin_tools.integration_connection_test import (
    TEST_INTEGRATION_TOOL,
    build_integration_connection_test_tool,
)


class _Db:
    def __init__(self, user: Any) -> None:
        self.user = user

    async def get(self, _model: Any, _key: Any, **_kw: Any) -> Any:
        return self.user

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


def _handler(executor: Any, name: str) -> Any:
    handler = executor.handler(name)
    assert handler is not None
    return handler


async def test_the_connection_test_runs_the_route_for_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import integrations
    from app.core import database

    person = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    seen: list[tuple[str, Any]] = []

    async def _route(integration_id: str, *, user: Any, db: Any) -> dict[str, str]:
        seen.append((integration_id, user))
        return {"status": "ok", "message": "Connected"}

    monkeypatch.setattr(database, "async_session", lambda: _Db(person))
    monkeypatch.setattr(integrations, "test_integration", _route)
    defs, executor = build_integration_connection_test_tool(user_id=str(person.id))

    assert [d.name for d in defs] == [TEST_INTEGRATION_TOOL]
    answer = json.loads(await _handler(executor, TEST_INTEGRATION_TOOL)(integration_id=" abc "))
    assert answer["status"] == "ok" and seen == [("abc", person)]


def test_the_ctem_pass_tools_are_offered_in_xtm_one_mode_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    # The administrator check is ctem_admin._admin's, at the call (test_ctem_admin_tools_2830).
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False))
    offered = ctem_tools.ctem_mcp_admin_tools(str(uuid.uuid4()))
    assert offered is not None
    defs, executor = offered
    assert sorted(d.name for d in defs) == sorted(ctem_tools.CTEM_MCP_ADMIN_TOOLS)
    assert executor.handler("purge_ctem_signals") is None, "no other administrator function is reachable"


def test_no_ctem_pass_tools_in_copilot_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True))
    assert ctem_tools.ctem_mcp_admin_tools(str(uuid.uuid4())) is None
