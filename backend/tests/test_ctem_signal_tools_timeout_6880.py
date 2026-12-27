# SPDX-License-Identifier: Apache-2.0

"""#6880: a statement timeout of the signal tools is named, with how to narrow the call; any other error stays generic."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.core.config import settings
from app.services import ctem_signals as signals
from app.services import organizations
from app.services.builtin_tools.ctem_admin import COUNT_TIMED_OUT, COUNT_TOOL, build_ctem_admin_tools
from app.services.builtin_tools.ctem_signals import LIST_TIMED_OUT, build_ctem_signal_tools


class QueryCanceledError(Exception):
    """Named as asyncpg's: ``is_statement_timeout`` reads the class name."""


class _Db:
    async def get(self, _model: Any, _key: Any) -> Any:
        return SimpleNamespace(is_admin=True)

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


def _failing(error: Exception) -> Any:
    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    return _raise


def _list_tool() -> Any:
    _defs, executor = build_ctem_signal_tools(user_id=str(uuid.uuid4()))
    return executor.handler("list_ctem_signals")


def _count_tool() -> Any:
    _defs, executor = build_ctem_admin_tools(user_id=str(uuid.uuid4()))
    return executor.handler(COUNT_TOOL)


async def test_a_timeout_names_itself_and_the_filters_that_narrow_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = QueryCanceledError("canceling statement due to statement timeout")
    monkeypatch.setattr(signals, "list_signals", _failing(timeout))
    monkeypatch.setattr(signals, "count_signals", _failing(timeout))
    assert await _list_tool()(cve="CVE-2021-44228") == LIST_TIMED_OUT
    assert await _count_tool()(reason_code="asset_not_seen") == COUNT_TIMED_OUT
    for message in (LIST_TIMED_OUT, COUNT_TIMED_OUT):
        assert "timed out" in message and "narrow it with state, trigger_path, source_provider" in message


async def test_any_other_error_keeps_the_generic_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signals, "list_signals", _failing(RuntimeError("boom")))
    monkeypatch.setattr(signals, "count_signals", _failing(RuntimeError("boom")))
    assert (await _list_tool()()).startswith("Error: the signals could not be read right now")
    assert (await _count_tool()()).startswith("Error: the signals could not be counted right now")
