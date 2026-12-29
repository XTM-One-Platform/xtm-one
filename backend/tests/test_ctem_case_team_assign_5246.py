# SPDX-License-Identifier: Apache-2.0
"""A person gives a CTEM case to a team or a person by hand (#5246), one owner only (#5271).

The Assign owner and Accept risk dialogs (single and bulk) send ``owner_group_id`` or
``owner_user_id``. A team owns the case alone: no person is stored next to it, and a team with no
active manager or member is refused; the issues check runs on its active managers and members (one
who sees the case's issues is enough). A person owns the case alone: the team is cleared.
``ctem_case.owner_changed`` carries ``from_team`` / ``to_team``; ``from_owner`` / ``to_owner`` is
``None`` for a team owner.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.api.v1 import ctem_cases as api_module
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import case_topics
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import team_members
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_owner import Session
from tests.test_ctem_cases_api import VISIBLE, _view, api  # noqa: F401 (the shared API fixture)
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case
from tests.test_ctem_recompute_close_cancels_work_3560 import _Db

TEAM_ID = uuid.uuid4()
TEAM = owner_of.Team(TEAM_ID, "CTEM Operators")


def _raised(events: pending_events.PendingEvents) -> list[dict[str, Any]]:
    return [data for name, data, _id in events.items if name == case_topics.CASE_OWNER_CHANGED]


# --- the shared resolver ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_of_needs_an_active_manager_or_member() -> None:
    manager, member = uuid.uuid4(), uuid.uuid4()
    assert await owner_of.team_of(cast("Any", Session([(TEAM_ID, "CTEM Operators", manager)], [])), TEAM_ID) == TEAM
    assert await owner_of.team_of(cast("Any", Session([], [(TEAM_ID, "CTEM Operators", member)])), TEAM_ID) == TEAM
    assert await owner_of.team_of(cast("Any", Session([], [])), TEAM_ID) is None


@pytest.mark.asyncio
async def test_team_member_ids_are_the_managers_then_the_members_once() -> None:
    manager, member = uuid.uuid4(), uuid.uuid4()
    rows = ([(TEAM_ID, "T", manager)], [(TEAM_ID, "T", member), (TEAM_ID, "T", manager)])
    assert await team_members.team_member_ids(cast("Any", Session(*rows)), TEAM_ID) == [manager, member]


def test_a_person_owner_event_is_the_bare_person_basis() -> None:
    bare = SimpleNamespace(kind="owner", actor="someone", reason=None, evidence=None)
    assert owner_of.owner_details([bare])["owner_basis"] == {"kind": "person"}


# --- the store write and the event ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_team_given_by_hand_owns_the_case_alone_and_raises_the_change() -> None:
    old = uuid.uuid4()
    case = _case(state="remediating", owner_user_id=old)
    db, events = _Db(), pending_events.PendingEvents()
    await store.update_case(
        cast("Any", db), case, actor="someone", actor_kind="user", team=TEAM, set_team=True, events=events, now=NOW
    )
    assert (case.owner_user_id, case.owner_group_id) == (None, TEAM_ID)
    (data,) = _raised(events)
    assert (data["from_owner"], data["to_owner"]) == (str(old), None)
    assert (data["from_team"], data["to_team"]) == (None, str(TEAM_ID))
    owner_events = [r for r in db.added if getattr(r, "kind", None) == "owner"]
    assert (owner_events[-1].from_value, owner_events[-1].to_value) == (str(old), f"group:{TEAM_ID}")


@pytest.mark.asyncio
async def test_a_team_given_again_writes_no_owner_event() -> None:
    """#5363: the owner a reader sees did not change (the same team): no "X -> X" History row."""
    case = _case(state="remediating", owner_user_id=uuid.uuid4(), owner_group_id=TEAM_ID)
    db = _Db()
    await store.update_case(
        cast("Any", db),
        case,
        actor="someone",
        actor_kind="user",
        team=TEAM,
        set_team=True,
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert (case.owner_user_id, case.owner_group_id) == (None, TEAM_ID)
    assert [r for r in db.added if getattr(r, "kind", None) == "owner"] == []


@pytest.mark.asyncio
async def test_a_person_takes_a_team_case_alone() -> None:
    person = uuid.uuid4()
    case = _case(state="remediating", owner_group_id=TEAM_ID)
    events = pending_events.PendingEvents()
    await store.update_case(
        cast("Any", _Db()), case, actor="someone", actor_kind="user", owner_user_id=person, events=events, now=NOW
    )
    assert (case.owner_user_id, case.owner_group_id) == (person, None)
    (data,) = _raised(events)
    assert (data["from_team"], data["to_team"]) == (str(TEAM_ID), None)


@pytest.mark.asyncio
async def test_a_change_that_keeps_the_owner_keeps_the_team() -> None:
    case = _case(state="remediating", owner_group_id=TEAM_ID)
    events = pending_events.PendingEvents()
    await store.update_case(
        cast("Any", _Db()), case, actor="someone", actor_kind="user", note="looked at it", events=events, now=NOW
    )
    assert (case.owner_user_id, case.owner_group_id) == (None, TEAM_ID)
    assert _raised(events) == []


def test_a_fleet_change_carries_no_team_keys() -> None:
    case = _case(state="remediating")
    events = pending_events.PendingEvents()
    assert case_topics.queue_owner_changed(
        events, case, from_owner="a", to_owner="b", owner_kind=case_topics.OWNER_KIND_FLEET, at=NOW
    )
    (data,) = _raised(events)
    assert "from_team" not in data and "to_team" not in data


# --- the API ----------------------------------------------------------------------------


@pytest.fixture
def teams(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The platform groups the API resolves: group id -> Team (absent: no active member), and members."""
    seen: dict[str, Any] = {"teams": {}, "members": {}}

    async def _team_of(_db: object, group_id: uuid.UUID) -> owner_of.Team | None:
        return seen["teams"].get(group_id)

    async def _members(_db: object, group_id: uuid.UUID) -> list[uuid.UUID]:
        return list(seen["members"].get(group_id, []))

    monkeypatch.setattr(owner_of, "team_of", _team_of)
    monkeypatch.setattr(team_members, "team_member_ids", _members)
    return seen


async def test_a_team_assign_owns_the_case_alone(api, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [uuid.uuid4(), api.user.id]
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["owner_user_id"], body["owner_group_id"]) == (None, str(TEAM_ID))
    assert api.published.count(case_topics.CASE_OWNER_CHANGED) == 1


async def test_a_team_none_of_whose_members_sees_an_issue_is_refused(api, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [uuid.uuid4()]
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 422
    assert response.json()["detail"] == api_module.TEAM_BLIND_MESSAGE
    assert api.case.owner_group_id is None and api.db.commits == 0


async def test_a_team_with_no_active_member_is_refused(api, teams):  # noqa: F811
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 422
    assert response.json()["detail"] == api_module.NO_ACTIVE_MEMBER_MESSAGE
    assert api.db.commits == 0


async def test_a_person_and_a_team_together_are_refused(api, teams):  # noqa: F811
    async with api.client as client:
        response = await client.patch(
            f"/api/v1/ctem-cases/{api.case.id}",
            json={"owner_group_id": str(TEAM_ID), "owner_user_id": str(api.user.id)},
        )
    assert response.status_code == 422
    assert api.db.commits == 0


async def test_a_person_picked_on_a_team_case_clears_the_team(api, teams):  # noqa: F811
    api.case.owner_user_id, api.case.owner_group_id = None, TEAM_ID
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [api.user.id]
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_user_id": str(api.user.id)})
    assert response.status_code == 200, response.text
    assert (api.case.owner_user_id, api.case.owner_group_id) == (api.user.id, None)


async def test_a_bulk_team_assign_writes_each_case_and_names_the_ones_refused(api, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = TEAM
    teams["members"][TEAM_ID] = [api.user.id]
    unknown = uuid.uuid4()
    async with api.client as client:
        response = await client.post(
            "/api/v1/ctem-cases/bulk",
            json={"case_ids": [str(api.case.id), str(unknown)], "owner_group_id": str(TEAM_ID)},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["updated"] == [str(api.case.id)]
    assert body["failed"] == [{"id": str(unknown), "reason": "Case not found"}]
    assert (api.case.owner_user_id, api.case.owner_group_id) == (None, TEAM_ID)


def test_the_view_helper_is_the_one_the_api_fixture_uses() -> None:
    # Guards the import above: the fixture's caller sees VISIBLE, so a team the caller belongs to passes.
    assert _view(VISIBLE).open_ids == {VISIBLE.member_id}
    assert view_of.ViewerView is not None
