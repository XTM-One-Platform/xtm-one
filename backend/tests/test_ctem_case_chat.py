# SPDX-License-Identifier: Apache-2.0

"""Chat about a case (#4629): who it opens with, and the case block of a turn."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.services import ctem_case_chat as case_chat


class _Result:
    def __init__(self, scalar: Any = None, first: Any = None) -> None:
        self._scalar = scalar
        self._first = first

    def scalar(self) -> Any:
        return self._scalar

    def first(self) -> Any:
        return self._first


def _db(*results: _Result) -> Any:
    db = SimpleNamespace()
    db.execute = AsyncMock(side_effect=list(results))
    return db


USER = SimpleNamespace(id=uuid.uuid4())
FLEET = str(uuid.uuid4())
OWNER = {"slug": "ctem-loop", "name": "CTEM loop", "active": True, "fleet_id": FLEET}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, {**OWNER, "active": False}, {**OWNER, "fleet_id": None}])
async def test_no_active_owning_fleet_answers_no_owner(owner: dict[str, Any] | None) -> None:
    target = await case_chat.chat_target(_db(), USER, owner)
    assert target.reason == case_chat.NO_OWNER
    assert target.as_dict()["available"] is False


@pytest.mark.asyncio
async def test_fleet_without_orchestrator() -> None:
    target = await case_chat.chat_target(_db(_Result(scalar=None)), USER, OWNER)
    assert target.reason == case_chat.NO_ORCHESTRATOR
    assert target.fleet_id == FLEET


@pytest.mark.asyncio
async def test_orchestrator_the_user_cannot_see() -> None:
    with patch("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[])):
        target = await case_chat.chat_target(_db(_Result(scalar=uuid.uuid4()), _Result(first=None)), USER, OWNER)
    assert target.reason == case_chat.AGENT_UNAVAILABLE


@pytest.mark.asyncio
async def test_orchestrator_built_for_assignments_only() -> None:
    agent = SimpleNamespace(id=uuid.uuid4(), name="Orchestrator", disable_chat=True)
    with patch("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[])):
        target = await case_chat.chat_target(_db(_Result(scalar=agent.id), _Result(first=agent)), USER, OWNER)
    assert target.reason == case_chat.CHAT_DISABLED
    assert target.agent_name == "Orchestrator"
    assert target.agent_id is None


@pytest.mark.asyncio
async def test_orchestrator_open_to_chat() -> None:
    agent = SimpleNamespace(id=uuid.uuid4(), name="Orchestrator", disable_chat=False)
    with patch("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[])):
        target = await case_chat.chat_target(_db(_Result(scalar=agent.id), _Result(first=agent)), USER, OWNER)
    assert target.as_dict() == {
        "available": True,
        "reason": None,
        "fleet_id": FLEET,
        "fleet_name": "CTEM loop",
        "agent_id": str(agent.id),
        "agent_name": "Orchestrator",
    }


@pytest.mark.asyncio
async def test_unbound_conversation_has_no_case_block() -> None:
    assert await case_chat.load_case_chat_context(_db(), user_id=USER.id, case_id=None) is None


def test_case_block_names_the_case_and_points_at_get_ctem_case() -> None:
    case_id = uuid.uuid4()
    ctx = case_chat.CaseChatContext(
        case_id=case_id,
        case={
            "title": "Measure 441 assets",
            "state": "waiting_decision",
            "priority": "P2",
            "due_at": "2026-12-03T13:33:00Z",
            "open_issue_count": 441,
            "asset_count": 441,
        },
    )
    block = ctx.prompt()
    assert "[CTEM case]" in block
    assert f"case_id: {case_id}" in block
    assert '"Measure 441 assets"' in block
    assert "get_ctem_case" in block
    # The case chat answers in the turn the user watches, never through a background task (#4773).
    assert "Answer in this chat turn yourself" in block
    assert "Never start a background task" in block
    assert "- State: waiting_decision" in block
    assert "- Open issues the user sees: 441" in block
    # An absent field is left out, never written as None.
    assert "None" not in block
    assert ctx.tool_ids == ()
