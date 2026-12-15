# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#2911: the platform tools MCP server serves the CTEM reads, and only them.

An agent of another instance reads a CTEM case or its signals through
``/mcp/xtm`` instead of asking a CTEM agent over A2A. The reads are offered in
XTM One mode to a caller with a CTEM right; no CTEM write is ever offered, and
a read-only API key keeps the reads.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.api.v1 import mcp_xtm
from app.core.config import settings
from app.services import ctem_access
from app.services.builtin_tools import ctem as ctem_group
from app.services.builtin_tools.ctem import (CTEM_MCP_READ_TOOLS,
                                             ctem_mcp_read_tools)
from app.services.tool_classification import infer_tool_type


def _mode(monkeypatch: pytest.MonkeyPatch, *, copilot: bool) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: copilot), raising=False)


def _level(monkeypatch: pytest.MonkeyPatch, found: str | None) -> None:
    async def _read(_db: object, _user: object) -> str | None:
        return found

    monkeypatch.setattr(ctem_access, "level", _read)


def _person() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=False, role="user")


def test_the_reads_are_reads_and_part_of_the_read_only_key_list() -> None:
    assert {infer_tool_type(name) for name in CTEM_MCP_READ_TOOLS} == {"read"}
    assert set(CTEM_MCP_READ_TOOLS) <= mcp_xtm.XTM_MCP_READ_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize("right", ["admin", "decide", "view"])
async def test_a_caller_with_a_ctem_right_gets_the_reads_and_no_write(
    monkeypatch: pytest.MonkeyPatch, right: str
) -> None:
    _mode(monkeypatch, copilot=False)
    _level(monkeypatch, right)

    found = await ctem_mcp_read_tools(object(), _person())

    assert found is not None
    definitions, executor = found
    assert sorted(d.name for d in definitions) == sorted(CTEM_MCP_READ_TOOLS)
    every = {d.name for d in ctem_group.build_ctem_tools(user_id=str(uuid.uuid4()), agent_id="")[0]}
    for name in every:
        reachable = executor.handler(name) is not None
        assert reachable is (name in CTEM_MCP_READ_TOOLS), name


@pytest.mark.asyncio
async def test_no_right_gets_no_ctem_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, copilot=False)
    _level(monkeypatch, None)

    assert await ctem_mcp_read_tools(object(), _person()) is None


@pytest.mark.asyncio
async def test_copilot_mode_serves_no_ctem_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _mode(monkeypatch, copilot=True)
    _level(monkeypatch, "admin")

    assert await ctem_mcp_read_tools(object(), _person()) is None
