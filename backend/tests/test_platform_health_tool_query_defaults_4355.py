# SPDX-License-Identifier: Apache-2.0

"""#4355: get_platform_health calls the findings route in process with a plain value for every Query parameter.

A route function called outside FastAPI keeps its ``Query(...)`` defaults: ``tenant`` reached
``set(tenant)`` as a ``Query`` object and the tool answered its generic error (TypeError).
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.params import Depends as DependsParam
from fastapi.params import Param

from app.api.v1 import platform_health_findings
from app.services.builtin_tools import health_orchestrator


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def _query_params() -> set[str]:
    signature = inspect.signature(platform_health_findings.list_health_findings)
    return {name for name, p in signature.parameters.items() if isinstance(p.default, Param)}


@pytest.mark.asyncio
async def test_get_platform_health_passes_every_query_parameter_a_plain_value(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    user = SimpleNamespace(is_admin=False)

    async def caller(_db: Any, _user_id: Any) -> tuple[None, Any]:
        return None, user

    async def overview(**_kw: Any) -> Any:
        return SimpleNamespace(scope="managed", overall=100, modules=[])

    async def findings(**kwargs: Any) -> Any:
        seen.update(kwargs)
        # The route body's own read of the tenant filter: a Query object raised TypeError here.
        if kwargs.get("tenant"):
            set(kwargs["tenant"])
        return SimpleNamespace(total=0, items=[])

    import app.core.database as database

    monkeypatch.setattr(health_orchestrator, "_caller", caller)
    monkeypatch.setattr(platform_health_findings, "health_overview", overview)
    monkeypatch.setattr(platform_health_findings, "list_health_findings", findings)
    monkeypatch.setattr(database, "async_session", lambda: _Session())

    _definitions, executor = health_orchestrator.build_health_orchestrator_tools("00000000-0000-0000-0000-000000000001")
    answer = await executor._handlers["get_platform_health"]()

    assert "Platform Health page" in answer
    missing = _query_params() - set(seen)
    assert not missing, f"Query parameters left to their FastAPI default: {sorted(missing)}"
    assert not [k for k, v in seen.items() if isinstance(v, Param | DependsParam)]
    assert seen["tenant"] is None
