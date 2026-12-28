"""Who may give which access level, on every shareable entity.

Whoever may edit an entity shares it, at their own level or below; its owner
and an admin give any level. The rule lives in the two share writers of
``api/v1/helpers.py``, so every route and tool that shares goes through it.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import helpers
from app.api.v1.helpers import (
    SHARE_ABOVE_OWN_TIER,
    SHARE_GRANTS_OWNER_ONLY,
    _highest_raised_tier,
    refuse_grants_above_own_tier,
    share_grants_held,
)
from app.models.agent import Agent

APP = Path(helpers.__file__).parents[2]
OWNER, EDITOR, READER, MANAGER, MEMBER = (uuid.uuid4() for _ in range(5))
GROUP = str(uuid.uuid4())


def _entity(**over: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "user_id": OWNER,
        "shared_user_ids": [str(EDITOR), str(READER), str(MANAGER)],
        "shared_user_permissions": {str(EDITOR): "config", str(MANAGER): "config_with_chats"},
        "shared_group_ids": [GROUP],
        "shared_group_permissions": {GROUP: "config_with_chats"},
    }
    return SimpleNamespace(**(fields | over))


class _Db:
    """Answers the caller's role; ``asked`` counts the queries."""

    def __init__(self, role: str = "user") -> None:
        self.role = role
        self.asked = 0

    async def execute(self, _stmt: object) -> SimpleNamespace:
        self.asked += 1
        return SimpleNamespace(scalar_one_or_none=lambda: self.role)


@pytest.fixture(autouse=True)
def _groups(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _of(_db: object, user_id: uuid.UUID) -> list[str]:
        return [GROUP] if user_id == MEMBER else []

    monkeypatch.setattr(helpers, "get_user_group_ids", _of)


def test_only_a_stronger_grant_is_a_raise() -> None:
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    stored = ([a, b], {a: "config_with_chats", b: "config"})
    # The same form in another spelling, a lowered tier, a removal: nothing is raised.
    assert _highest_raised_tier(*stored, [b, a], {b: "config", a: "config_with_chats"}) is None
    assert _highest_raised_tier([a.replace("-", "")], {a.upper(): "config"}, [a], {a: "config"}) is None
    assert _highest_raised_tier(*stored, [a], {a: "read_only"}) is None
    assert _highest_raised_tier(*stored, None, None) is None
    # A new grant, whatever its level, and a raised one.
    new = str(uuid.uuid4())
    assert _highest_raised_tier(*stored, [a, b, new], {a: "config_with_chats", b: "config"}) == "read_only"
    assert _highest_raised_tier(*stored, [a, b], {a: "config_with_chats", b: "config_with_chats"}) == (
        "config_with_chats"
    )


@pytest.mark.parametrize("raised", [None, "read_only", "config"])
async def test_an_editor_shares_up_to_their_own_level_without_a_query(raised: str | None) -> None:
    db = _Db()
    await refuse_grants_above_own_tier(db, _entity(), raised, EDITOR)
    assert db.asked == 0


@pytest.mark.parametrize("caller", [EDITOR, READER, None, "anonymous"])
async def test_a_level_above_the_callers_own_is_refused(caller: object) -> None:
    with pytest.raises(HTTPException) as refused:
        await refuse_grants_above_own_tier(_Db(), _entity(), "config_with_chats", caller)
    assert (refused.value.status_code, refused.value.detail) == (403, SHARE_ABOVE_OWN_TIER)


@pytest.mark.parametrize(("caller", "role"), [(OWNER, "user"), (EDITOR, "admin"), (MANAGER, "user"), (MEMBER, "user")])
async def test_the_owner_an_admin_and_a_holder_give_the_strongest_level(caller: uuid.UUID, role: str) -> None:
    await refuse_grants_above_own_tier(_Db(role), _entity(), "config_with_chats", caller)


async def test_the_callers_level_is_the_one_held_before_the_write() -> None:
    entity = _entity()
    before = share_grants_held(entity)
    entity.shared_group_ids = entity.shared_group_permissions = None
    await refuse_grants_above_own_tier(_Db(), entity, "config_with_chats", MEMBER, grants_before=before)
    with pytest.raises(HTTPException):
        await refuse_grants_above_own_tier(_Db(), entity, "config_with_chats", MEMBER)


async def test_an_agent_keeps_its_own_words() -> None:
    agent = Agent(user_id=OWNER, shared_user_ids=[str(EDITOR)], shared_user_permissions={str(EDITOR): "config"})
    with pytest.raises(HTTPException) as refused:
        await refuse_grants_above_own_tier(_Db(), agent, "config_with_chats", EDITOR)
    assert refused.value.detail == SHARE_GRANTS_OWNER_ONLY


def test_every_share_update_names_its_caller() -> None:
    """A new route or tool that forgets it would refuse the owner's strongest grant."""
    missing: list[str] = []
    seen = 0
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "_share_fields(" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in ("apply_user_share_fields", "apply_group_share_fields"):
                continue
            given = {keyword.arg: keyword.value for keyword in node.keywords}
            partial = given.get("partial")
            if isinstance(partial, ast.Constant) and partial.value is False:
                continue
            seen += 1
            if "acting_user_id" not in given:
                missing.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert seen > 30
    assert missing == []


def test_the_second_step_of_a_share_update_reads_the_grants_held_before_the_first() -> None:
    """Without them, moving one's own access from a group to a person, or back, is refused."""
    writers = ("apply_user_share_fields", "apply_group_share_fields", "_apply_group_sharing")
    missing: list[str] = []
    seen = 0
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "_share_fields(" not in source:
            continue
        for function in ast.walk(ast.parse(source)):
            if not isinstance(function, ast.AsyncFunctionDef):
                continue
            steps: list[tuple[int, set[str | None]]] = []
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in writers:
                    given = {keyword.arg for keyword in node.keywords}
                    if "acting_user_id" in given:
                        steps.append((node.lineno, given))
            for line, given in sorted(steps, key=lambda step: step[0])[1:]:
                seen += 1
                if "grants_before" not in given:
                    missing.append(f"{path.relative_to(APP)}:{line}")
    assert seen > 15
    assert missing == []
