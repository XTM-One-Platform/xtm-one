# SPDX-License-Identifier: Apache-2.0
"""The agent case tools give a CTEM case to a team (#5399), as the API does since #5271.

``update_ctem_case`` and ``bulk_update_ctem_cases`` take ``owner_group_id``: a team owns the case
alone (the person cleared) and raises ``ctem_case.owner_changed``; a person and a team together are
refused before any write; the id's kind is read before any visibility check, so a team passed as a
person is named as such; a team none of whose members sees the case's issues keeps the API's
refusal. ``find_ctem_case_owner`` finds the team by name for an operator who is no administrator:
the tools run as the acting person, whatever their role, with no admin gate.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1 import ctem_cases as api_module
from app.services.builtin_tools import ctem_cases as tools_module
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import case_topics
from app.services.ctem.risks import team_members
from tests.test_ctem_case_tools import env  # noqa: F401 (the shared tools fixture)

TEAM_ID = uuid.uuid4()
TEAM = owner_of.Team(TEAM_ID, "Platform Team")


@pytest.fixture
def teams(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: F811
    """The platform groups the tools resolve (group id -> Team, absent: no active member) and their members.

    No id is of the wrong kind unless a test says so (``kinds``: id -> "team" or "person").
    """
    seen: dict[str, Any] = {"teams": {}, "members": {}, "kinds": {}}

    async def _team_of(_db: object, group_id: uuid.UUID) -> owner_of.Team | None:
        return seen["teams"].get(group_id)

    async def _members(_db: object, group_id: uuid.UUID) -> list[uuid.UUID]:
        return list(seen["members"].get(group_id, []))

    async def _kind_error(_db: object, person: uuid.UUID | None, team: uuid.UUID | None) -> str | None:
        if person is not None and seen["kinds"].get(person) == "team":
            return f"{person} is a team: pass it as owner_group_id"
        if team is not None and seen["kinds"].get(team) == "person":
            return f"{team} is a person: pass it as owner_user_id"
        return None

    monkeypatch.setattr(owner_of, "team_of", _team_of)
    monkeypatch.setattr(team_members, "team_member_ids", _members)
    monkeypatch.setattr(tools_module, "owner_kind_error", _kind_error)
    return seen


def _visible_team(teams: dict[str, Any], env: SimpleNamespace) -> None:  # noqa: F811
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [uuid.uuid4(), env.user_id]


async def test_a_team_owns_the_case_alone_and_raises_the_owner_change(env, teams):  # noqa: F811
    env.case.owner_user_id = env.user_id
    _visible_team(teams, env)
    body = json.loads(await env.call("update_ctem_case", case_id=str(env.case.id), owner_group_id=str(TEAM_ID)))
    assert body["updated"]["owner_group_id"] == str(TEAM_ID)
    assert body["updated"]["owner_user_id"] is None
    assert (env.case.owner_user_id, env.case.owner_group_id) == (None, TEAM_ID)
    assert env.published.count(case_topics.CASE_OWNER_CHANGED) == 1


async def test_a_person_and_a_team_together_are_refused_and_nothing_changes(env, teams):  # noqa: F811
    _visible_team(teams, env)
    answer = await env.call(
        "update_ctem_case",
        case_id=str(env.case.id),
        owner_user_id=str(env.user_id),
        owner_group_id=str(TEAM_ID),
    )
    assert answer == f"Refused: {tools_module.OWNER_BOTH_MESSAGE}. Nothing was changed."
    assert env.db.commits == 0 and env.case.owner_group_id is None and env.case.owner_user_id is None


async def test_a_group_id_passed_as_a_person_is_named_a_team(env, teams):  # noqa: F811
    teams["kinds"][TEAM_ID] = "team"
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), owner_user_id=str(TEAM_ID))
    assert answer.startswith(f"Refused: {TEAM_ID} is a team: pass it as owner_group_id"), answer
    assert "must be able to see" not in answer and env.db.commits == 0


async def test_a_user_id_passed_as_a_team_is_named_a_person(env, teams):  # noqa: F811
    teams["kinds"][env.user_id] = "person"
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), owner_group_id=str(env.user_id))
    assert answer.startswith(f"Refused: {env.user_id} is a person: pass it as owner_user_id"), answer
    assert env.db.commits == 0


async def test_a_team_none_of_whose_members_sees_the_issues_keeps_the_visibility_refusal(env, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [uuid.uuid4()]
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), owner_group_id=str(TEAM_ID))
    assert answer.startswith(f"Refused: {api_module.TEAM_BLIND_MESSAGE}"), answer
    assert env.case.owner_group_id is None and env.db.commits == 0


async def test_a_team_with_no_active_member_is_refused(env, teams):  # noqa: F811
    answer = await env.call("update_ctem_case", case_id=str(env.case.id), owner_group_id=str(TEAM_ID))
    assert answer.startswith(f"Refused: {api_module.NO_ACTIVE_MEMBER_MESSAGE}"), answer
    assert env.db.commits == 0


async def test_a_bulk_team_assign_writes_each_case_and_lists_the_failures(env, teams):  # noqa: F811
    _visible_team(teams, env)
    unknown = str(uuid.uuid4())
    body = json.loads(
        await env.call("bulk_update_ctem_cases", case_ids=[str(env.case.id), unknown], owner_group_id=str(TEAM_ID))
    )
    assert body["updated"] == [str(env.case.id)]
    assert [f["id"] for f in body["failed"]] == [unknown]
    assert (env.case.owner_user_id, env.case.owner_group_id) == (None, TEAM_ID)


async def test_a_bulk_with_a_person_and_a_team_is_refused_before_any_case(env, teams):  # noqa: F811
    answer = await env.call(
        "bulk_update_ctem_cases",
        case_ids=[str(env.case.id)],
        owner_user_id=str(env.user_id),
        owner_group_id=str(TEAM_ID),
    )
    assert answer == f"Refused: {tools_module.OWNER_BOTH_MESSAGE}. Nothing was changed."
    assert env.db.commits == 0


async def test_a_non_admin_operator_finds_the_team_by_name_and_gives_it_the_case(env, teams, monkeypatch):  # noqa: F811
    """No admin role and only the CTEM decide right: the search and the assign both run as that person."""
    _visible_team(teams, env)
    env.ctem_level = "decide"
    asked: list[str] = []

    async def _owners(_db: object, query: str) -> dict[str, Any]:
        asked.append(query)
        return {"groups": [{"owner_group_id": str(TEAM_ID), "name": TEAM.name}], "people": []}

    monkeypatch.setattr(tools_module, "find_case_owners", _owners)
    found = json.loads(await env.call("find_ctem_case_owner", query="platform team"))
    assert asked == ["platform team"]
    (team,) = found["groups"]
    body = json.loads(
        await env.call("bulk_update_ctem_cases", case_ids=[str(env.case.id)], owner_group_id=team["owner_group_id"])
    )
    assert body["updated"] == [str(env.case.id)] and env.case.owner_group_id == TEAM_ID


async def test_the_owner_search_needs_two_characters(env):  # noqa: F811
    assert (await env.call("find_ctem_case_owner", query=" p ")).startswith("query must hold at least 2")


def test_the_update_tools_take_a_team_owner_and_say_so(env):  # noqa: F811
    by_name = {d.name: d for d in env.defs}
    for name in ("update_ctem_case", "bulk_update_ctem_cases"):
        assert "owner_group_id" in by_name[name].input_schema["properties"]
    assert "a person or a team" in by_name["update_ctem_case"].description
    assert "team owner" in by_name["bulk_update_ctem_cases"].description
    assert by_name["find_ctem_case_owner"].input_schema["required"] == ["query"]
