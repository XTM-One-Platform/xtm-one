# SPDX-License-Identifier: Apache-2.0
"""A person gives a CTEM case to a team by hand (#5246), with the routing rule.

The Assign owner and Accept risk dialogs (single and bulk) send ``owner_group_id``: the case is
then owned by that platform group, led by its first active manager, else its first active member
(``ctem_case_owner.team_of``, the rule a routed team uses). The issues check runs on that lead; a
team with no active member is refused. A person picked by hand keeps the case's team when they
are an active manager or member of it, and takes the case alone otherwise.
``ctem_case.owner_changed`` carries ``from_team`` / ``to_team``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.api.v1 import ctem_cases as api_module
from app.services import ctem_case_loop as loop
from app.services import ctem_case_owner as owner_of
from app.services import ctem_cases_store as store
from app.services import ctem_cases_view as view_of
from tests.test_ctem_case_owner import Session
from tests.test_ctem_cases_api import VISIBLE, _view, api  # noqa: F401 (the shared API fixture)
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case
from tests.test_ctem_recompute_close_cancels_work_3560 import _Db

TEAM_ID = uuid.uuid4()


def _raised(events: loop.PendingEvents) -> list[dict[str, Any]]:
    return [data for name, data, _id in events.items if name == loop.CASE_OWNER_CHANGED]


# --- the shared resolver ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_of_takes_the_first_active_manager_before_a_member() -> None:
    lead, member = uuid.uuid4(), uuid.uuid4()
    db = Session([(TEAM_ID, "CTEM Operators", lead)], [(TEAM_ID, "CTEM Operators", member)])
    assert await owner_of.team_of(cast("Any", db), TEAM_ID) == owner_of.Team(TEAM_ID, "CTEM Operators", lead)


@pytest.mark.asyncio
async def test_team_of_takes_the_first_member_without_a_manager_and_none_without_anyone() -> None:
    member = uuid.uuid4()
    db = Session([], [(TEAM_ID, "CTEM Operators", member)])
    team = await owner_of.team_of(cast("Any", db), TEAM_ID)
    assert team is not None and team.lead == member
    assert await owner_of.team_of(cast("Any", Session([], [])), TEAM_ID) is None


@pytest.mark.asyncio
async def test_in_team_reads_managers_and_members() -> None:
    manager, member, outsider = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = ([(TEAM_ID, "T", manager)], [(TEAM_ID, "T", member)])
    assert await owner_of.in_team(cast("Any", Session(*rows)), TEAM_ID, member)
    assert await owner_of.in_team(cast("Any", Session(*rows)), TEAM_ID, manager)
    assert not await owner_of.in_team(cast("Any", Session(*rows)), TEAM_ID, outsider)


def test_a_manual_team_is_read_back_as_a_person_basis_with_its_team() -> None:
    team = owner_of.Team(TEAM_ID, "CTEM Operators", uuid.uuid4())
    event = SimpleNamespace(kind="owner", actor=str(uuid.uuid4()), reason=None, evidence=owner_of.manual_evidence(team))
    basis = owner_of.owner_details([event])["owner_basis"]
    assert basis == {"kind": "person", "team": {"id": str(TEAM_ID), "name": "CTEM Operators"}}
    assert owner_of.manual_evidence(None) is None
    # A person alone is still the bare person basis.
    bare = SimpleNamespace(kind="owner", actor="someone", reason=None, evidence=None)
    assert owner_of.owner_details([bare])["owner_basis"] == {"kind": "person"}


# --- the store write and the event ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_team_given_by_hand_sets_team_and_lead_and_raises_both() -> None:
    old, lead = uuid.uuid4(), uuid.uuid4()
    team = owner_of.Team(TEAM_ID, "CTEM Operators", lead)
    case = _case(state="remediating", owner_user_id=old)
    db, events = _Db(), loop.PendingEvents()
    await store.update_case(
        cast("Any", db),
        case,
        actor="someone",
        actor_kind="user",
        owner_user_id=lead,
        team=team,
        set_team=True,
        events=events,
        now=NOW,
    )
    assert (case.owner_user_id, case.owner_group_id) == (lead, TEAM_ID)
    (data,) = _raised(events)
    assert (data["from_owner"], data["to_owner"]) == (str(old), str(lead))
    assert (data["from_team"], data["to_team"]) == (None, str(TEAM_ID))
    owner_events = [r for r in db.added if getattr(r, "kind", None) == "owner"]
    assert json.loads(owner_events[-1].evidence)["basis"]["team"]["name"] == "CTEM Operators"


@pytest.mark.asyncio
async def test_a_team_with_the_same_lead_is_still_a_change() -> None:
    lead = uuid.uuid4()
    case = _case(state="remediating", owner_user_id=lead)
    events = loop.PendingEvents()
    await store.update_case(
        cast("Any", _Db()),
        case,
        actor="someone",
        actor_kind="user",
        owner_user_id=lead,
        team=owner_of.Team(TEAM_ID, "CTEM Operators", lead),
        set_team=True,
        events=events,
        now=NOW,
    )
    assert case.owner_group_id == TEAM_ID
    (data,) = _raised(events)
    assert (data["from_owner"], data["to_owner"], data["to_team"]) == (str(lead), str(lead), str(TEAM_ID))


@pytest.mark.asyncio
async def test_a_person_outside_the_team_takes_the_case_alone() -> None:
    lead, outsider = uuid.uuid4(), uuid.uuid4()
    case = _case(state="remediating", owner_user_id=lead, owner_group_id=TEAM_ID)
    events = loop.PendingEvents()
    await store.update_case(
        cast("Any", _Db()), case, actor="someone", actor_kind="user", owner_user_id=outsider, events=events, now=NOW
    )
    assert (case.owner_user_id, case.owner_group_id) == (outsider, None)
    (data,) = _raised(events)
    assert (data["from_team"], data["to_team"]) == (str(TEAM_ID), None)


@pytest.mark.asyncio
async def test_a_change_that_keeps_the_owner_keeps_the_team() -> None:
    lead = uuid.uuid4()
    case = _case(state="remediating", owner_user_id=lead, owner_group_id=TEAM_ID)
    events = loop.PendingEvents()
    await store.update_case(
        cast("Any", _Db()), case, actor="someone", actor_kind="user", note="looked at it", events=events, now=NOW
    )
    assert (case.owner_user_id, case.owner_group_id) == (lead, TEAM_ID)
    assert _raised(events) == []


def test_a_fleet_change_carries_no_team_keys() -> None:
    case = _case(state="remediating")
    events = loop.PendingEvents()
    assert loop.queue_owner_changed(
        events, case, from_owner="a", to_owner="b", owner_kind=loop.OWNER_KIND_FLEET, at=NOW
    )
    (data,) = _raised(events)
    assert "from_team" not in data and "to_team" not in data


# --- the API ----------------------------------------------------------------------------


@pytest.fixture
def teams(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The platform groups the API resolves: group id -> Team (None: no active member), and members."""
    seen: dict[str, Any] = {"teams": {}, "members": {}}

    async def _team_of(_db: object, group_id: uuid.UUID) -> owner_of.Team | None:
        return seen["teams"].get(group_id)

    async def _in_team(_db: object, group_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        return user_id in seen["members"].get(group_id, set())

    monkeypatch.setattr(owner_of, "team_of", _team_of)
    monkeypatch.setattr(owner_of, "in_team", _in_team)
    return seen


async def test_a_team_assign_owns_the_case_with_its_lead(api, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = owner_of.Team(TEAM_ID, "CTEM Operators", api.user.id)
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["owner_user_id"], body["owner_group_id"]) == (str(api.user.id), str(TEAM_ID))
    assert body["owner_basis"] == {"kind": "person", "team": {"id": str(TEAM_ID), "name": "CTEM Operators"}}
    assert api.published.count(loop.CASE_OWNER_CHANGED) == 1


async def test_a_team_whose_lead_sees_no_issue_is_refused(api, teams):  # noqa: F811
    blind = uuid.uuid4()
    teams["teams"][TEAM_ID] = owner_of.Team(TEAM_ID, "CTEM Operators", blind)
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 422
    assert "see this case's issues" in response.json()["detail"]
    assert api.case.owner_user_id is None and api.db.commits == 0


async def test_a_team_with_no_active_member_is_refused(api, teams):  # noqa: F811
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_group_id": str(TEAM_ID)})
    assert response.status_code == 422
    assert response.json()["detail"] == api_module.NO_TEAM_LEAD_MESSAGE
    assert api.db.commits == 0


async def test_a_person_and_a_team_together_are_refused(api, teams):  # noqa: F811
    async with api.client as client:
        response = await client.patch(
            f"/api/v1/ctem-cases/{api.case.id}",
            json={"owner_group_id": str(TEAM_ID), "owner_user_id": str(api.user.id)},
        )
    assert response.status_code == 422
    assert api.db.commits == 0


async def test_a_member_of_the_case_team_keeps_the_team(api, teams):  # noqa: F811
    lead = uuid.uuid4()
    api.case.owner_user_id, api.case.owner_group_id = lead, TEAM_ID
    teams["teams"][TEAM_ID] = owner_of.Team(TEAM_ID, "CTEM Operators", lead)
    teams["members"][TEAM_ID] = {lead, api.user.id}
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_user_id": str(api.user.id)})
    assert response.status_code == 200, response.text
    assert (api.case.owner_user_id, api.case.owner_group_id) == (api.user.id, TEAM_ID)


async def test_a_person_outside_the_case_team_clears_it(api, teams):  # noqa: F811
    lead = uuid.uuid4()
    api.case.owner_user_id, api.case.owner_group_id = lead, TEAM_ID
    teams["teams"][TEAM_ID] = owner_of.Team(TEAM_ID, "CTEM Operators", lead)
    teams["members"][TEAM_ID] = {lead}
    async with api.client as client:
        response = await client.patch(f"/api/v1/ctem-cases/{api.case.id}", json={"owner_user_id": str(api.user.id)})
    assert response.status_code == 200, response.text
    assert (api.case.owner_user_id, api.case.owner_group_id) == (api.user.id, None)


async def test_a_bulk_team_assign_writes_each_case_and_names_the_ones_refused(api, teams):  # noqa: F811
    teams["teams"][TEAM_ID] = owner_of.Team(TEAM_ID, "CTEM Operators", api.user.id)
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
    assert (api.case.owner_user_id, api.case.owner_group_id) == (api.user.id, TEAM_ID)


def test_the_view_helper_is_the_one_the_api_fixture_uses() -> None:
    # Guards the import above: the fixture's caller sees VISIBLE, so a team led by the caller passes.
    assert _view(VISIBLE).open_ids == {VISIBLE.member_id}
    assert view_of.ViewerView is not None
