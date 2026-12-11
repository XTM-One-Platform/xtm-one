"""Work items a chat message names by title reach the agent by id in a brief (#4884)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import work_item_references as refs
from app.services.chat_framing import message_with_briefs

VISIBLE = uuid.UUID("5bbc4c60-739d-400e-8356-9f735f3994f7")
HIDDEN = uuid.UUID("11111111-2222-4333-8444-555555555555")


def test_parse_keeps_distinct_valid_ids_in_order() -> None:
    raw = [str(VISIBLE), "not-an-id", str(VISIBLE), 12, str(HIDDEN)]
    assert refs.parse_referenced_work_item_ids(raw) == [VISIBLE, HIDDEN]
    assert refs.parse_referenced_work_item_ids(None) == []
    assert refs.parse_referenced_work_item_ids("x") == []


@pytest.mark.asyncio
async def test_brief_names_only_items_the_sender_can_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str | None]] = []

    async def fake_get(work_item_id: str, *, user_id: str | None, reader: Any = None) -> dict[str, str] | None:
        seen.append((work_item_id, user_id))
        if work_item_id == str(VISIBLE):
            return {"id": str(VISIBLE), "status": "blocked", "title": "Waits on PR 12"}
        return None

    from app.services import work_item as work_item_service

    monkeypatch.setattr(work_item_service, "get_work_item", fake_get)
    user = uuid.uuid4()
    brief = await refs.build_work_item_brief(user, [str(VISIBLE), str(HIDDEN)])
    assert brief is not None
    assert str(VISIBLE) in brief
    assert str(HIDDEN) not in brief
    assert "1 work item(s) could not be read" in brief
    assert f'get_work_item(work_item_id="{VISIBLE}")' in brief
    # Read as the sender, never as a reader agent.
    assert seen == [(str(VISIBLE), str(user)), (str(HIDDEN), str(user))]


@pytest.mark.asyncio
async def test_no_ids_no_user_no_brief() -> None:
    assert await refs.build_work_item_brief(uuid.uuid4(), None) is None
    assert await refs.build_work_item_brief(uuid.uuid4(), []) is None
    assert await refs.build_work_item_brief(None, [str(VISIBLE)]) is None


@pytest.mark.asyncio
async def test_a_failed_read_names_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("db down")

    from app.services import work_item as work_item_service

    monkeypatch.setattr(work_item_service, "get_work_item", boom)
    brief = await refs.build_work_item_brief(uuid.uuid4(), [str(VISIBLE)])
    assert brief is not None
    assert str(VISIBLE) not in brief


def test_brief_rides_on_the_message_the_agent_reads_only() -> None:
    visible = 'Explain in plain words where the work item "Waits on PR 12" stands.'
    brief = refs.join_briefs(None, "[Work items this message is about]\n\nid")
    assert brief is not None
    assert message_with_briefs(visible, brief).startswith(visible)
    assert refs.join_briefs(None, None) is None
    assert refs.join_briefs("a", "b") == "a\n\nb"
