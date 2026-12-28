"""What the real tool-build loop hands a provider's builder, for one binding."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services import integration_tools


async def built_kwargs(
    monkeypatch: pytest.MonkeyPatch, provider: str, *, auth_type: str = "oauth", **context: Any
) -> tuple[dict[str, Any], str]:
    """The keywords *provider*'s builder got in a run with *context*, and the integration's id."""
    integration_id = str(uuid.uuid4())
    row = SimpleNamespace(id=uuid.UUID(integration_id), name="I", description=None, auth_type=auth_type)

    class _Db:
        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

    monkeypatch.setattr(integration_tools, "_parallel_refresh_expiring_tokens", AsyncMock(return_value=({}, set())))
    monkeypatch.setattr(integration_tools, "_get_token", AsyncMock(return_value="https://host.example||test-token"))
    monkeypatch.setattr(integration_tools, "platforms_reached_internally", AsyncMock(return_value={}))
    seen: list[dict[str, Any]] = []

    def _record(_token: Any, _executor: Any, **kwargs: Any) -> list[Any]:
        seen.append(kwargs)
        return []

    monkeypatch.setitem(integration_tools.PROVIDER_TOOLS, provider, _record)
    db: Any = _Db()
    await integration_tools.build_integration_tools(
        db,
        integration_tools.ToolBindings(
            {provider: [integration_id]}, basis=integration_tools.BindingBasis.CALLER_CHECKED, reason="test"
        ),
        context={"source": "test", **context},
    )
    [kwargs] = seen
    return kwargs, integration_id
