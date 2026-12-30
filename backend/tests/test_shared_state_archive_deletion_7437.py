"""#7437: an answer that archives shared state items says when they are deleted.

The hourly sweep deletes archived items after the archive retention. The write
that archived them said only where they went, so an archive read as a safe place
for unfixed gaps. The delay said is the one the sweep uses: an administrator's
value, else the environment default, and nothing at 0, which keeps them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import app.services.shared_state as shared_state_service
from app.core.config import settings
from app.services import fleet_health_signals as signals
from app.services.builtin_tools import build_shared_state_tools
from app.tools.base import ToolCall

DELETES = "the archive deletes object items"

SetRetention = Callable[..., None]
Write = Callable[..., Awaitable[str]]


class _Db:
    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture
def retention(monkeypatch: pytest.MonkeyPatch) -> SetRetention:
    """Set the environment default and the administrator's stored value (None: none stored)."""

    def _set(env: int, stored: int | None = None) -> None:
        async def _peek(_db: object) -> SimpleNamespace:
            row = None if stored is None else {"shared_state_archive_days": stored}
            return SimpleNamespace(coordination_retention=row)

        monkeypatch.setattr(settings, "shared_state_archive_retention_days", env)
        monkeypatch.setattr("app.core.database.async_session", _Db)
        monkeypatch.setattr("app.api.v1.platform_settings_helpers.peek_platform_settings", _peek)

    return _set


@pytest.fixture
def write(monkeypatch: pytest.MonkeyPatch) -> Write:
    """Call set_shared_state over a stored value of three runs, the source write rolling when it has a policy."""

    async def _get(**kwargs: Any) -> dict[str, Any]:
        return {"key": kwargs["key"], "value": {"runs": [{"n": 1, "x": "a"}, {"n": 2}, {"n": 3}], "old": {"a": 1}}}

    async def _upsert(**kwargs: Any) -> dict[str, Any]:
        policy = kwargs.get("retention")
        rolled = {"rolled": {"runs": 2}, "rolled_to": policy.get("archive_key")} if policy else {}
        return {"key": kwargs["key"], "value": {}, "notes": [], "retention": policy, **rolled}

    monkeypatch.setattr(shared_state_service, "get_state", _get)
    monkeypatch.setattr(shared_state_service, "upsert_state", _upsert)
    _, executor = build_shared_state_tools(AsyncMock(), str(uuid.uuid4()), str(uuid.uuid4()))

    async def _write(**arguments: Any) -> str:
        call = ToolCall(id="t", name="set_shared_state", arguments={"key": "metrics", **arguments})
        result = await executor.execute_tool(call)
        assert not result.is_error, result.content
        return str(result.content)

    return _write


ARCHIVING = [
    pytest.param({"keep_last_json": '{"runs": 1}', "archive_key": "arc"}, "Archived 2 item(s) whole", id="keep_last"),
    pytest.param({"remove_json": '{"runs": [{"n": 1}]}', "archive_key": "arc"}, "Archived 1 item(s)", id="remove"),
    pytest.param(
        {"update_json": '{"runs": {"match": {"n": 1}, "unset": ["x"]}}', "archive_key": "arc"},
        "Archived 1 item(s)",
        id="unset",
    ),
    pytest.param({"unset_keys": ["old"], "archive_key": "arc"}, "Archived 1 key(s)", id="unset_keys"),
    pytest.param(
        {"append_json": '{"runs": [{"n": 4}]}', "retention_json": json.dumps({"keep_last": 2, "archive_key": "arc"})},
        "rolled by retention to `arc`",
        id="retention",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("arguments", "said"), ARCHIVING)
async def test_every_archiving_answer_says_after_how_many_days_it_deletes(
    retention: SetRetention, write: Write, arguments: dict[str, Any], said: str
) -> None:
    retention(9)
    line = next(row for row in (await write(**arguments)).splitlines() if said in row)
    assert f"{DELETES} 9 day(s) after they are archived" in line


@pytest.mark.asyncio
@pytest.mark.parametrize(("arguments", "said"), ARCHIVING)
async def test_nothing_is_said_when_archived_items_are_kept(
    retention: SetRetention, write: Write, arguments: dict[str, Any], said: str
) -> None:
    retention(0)
    content = await write(**arguments)
    assert said in content and DELETES not in content


@pytest.mark.asyncio
async def test_the_delay_said_is_the_administrators_when_one_is_set(retention: SetRetention, write: Write) -> None:
    retention(9, stored=45)
    assert f"{DELETES} 45 day(s)" in await write(keep_last_json='{"runs": 1}', archive_key="arc")
    retention(9, stored=0)
    assert DELETES not in await write(keep_last_json='{"runs": 1}', archive_key="arc")


@pytest.mark.asyncio
async def test_a_roll_with_no_archive_names_no_archive_deletion(retention: SetRetention, write: Write) -> None:
    retention(9)
    content = await write(append_json='{"runs": [{"n": 4}]}', retention_json='{"keep_last": 2}', confirm_trim=True)
    assert "and dropped (no archive_key)" in content and DELETES not in content


def test_the_oversize_advice_archives_finished_items_only_and_says_they_are_deleted() -> None:
    advice = signals.FINDING_ADVICE["oversize_state"]
    assert "finished items only" in advice and "archive_when" in advice
    assert "Archived items are deleted" in advice and "shared_state_archive_retention_days" in advice
    assert "14" not in advice, "the delay is a setting: a number here would be wrong on some platforms"
