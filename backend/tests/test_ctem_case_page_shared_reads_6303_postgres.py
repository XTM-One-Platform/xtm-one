# SPDX-License-Identifier: Apache-2.0

"""#6303 on PostgreSQL: the case page reads once what its parts share, and shows the same as each part read alone."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.builtin_agents import CTEM_CASE_ASSIGNMENT_NAME, CTEM_LOOP_CASE_FLEET
from app.models.assignment import Assignment, AssignmentRun
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.domain_settings import CasesSettings
from app.models.fleet import Fleet
from app.models.organization_profile import OrganizationProfileRecord
from app.models.work_item import WorkItem
from app.services import work_item as work_item_service
from app.services.ctem.cases import case_routing
from app.services.ctem.decisions import gate_order
from app.services.ctem.scoping import case_history
from app.services.organization import profile as org_context
from tests import test_ctem_case_page_round_trips_6303_postgres as page
from tests.ctem_case_page_world import fixed_id, like_production
from tests.scratch_database import ScratchDatabase

pytestmark = pytest.mark.integration

redis = page.redis


@pytest.fixture
async def seeded() -> AsyncIterator[tuple[ScratchDatabase, dict[str, Any]]]:
    async with page._database() as db:
        async with db.sessions() as session:
            world = await like_production(session, await page._world(session, "patch", 1), page.NOW)
        yield db, world


async def test_each_viewer_sees_their_own_decisions_and_names(seeded: tuple[ScratchDatabase, dict[str, Any]]) -> None:
    db, world = seeded
    admin, _ = await page._open(db, world)
    viewer, _ = await page._open(db, world, who="viewer")
    # Filed for the administrator alone: no right is widened by a shared read.
    assert [d["work_item_id"] for d in admin["other_decisions"]] == [str(fixed_id("other-item"))]
    assert viewer["other_decisions"] == []
    named = {who: {e["actor_name"] for e in body["history"]} for who, body in (("admin", admin), ("viewer", viewer))}
    assert named["admin"] - named["viewer"] == {"Private agent"}
    for body in (admin, viewer):
        assert {"Scoping analyst", "Admin"} <= {e["actor_name"] for e in body["history"]}
        assert [e["from_name"] for e in body["history"] if e["kind"] == "owner"] == ["Endpoint team"]
        assert {d["family"] for d in body["case_decisions"]} == {"detection_gap", "rule_change"}
        assert {g["key"]: g["work_item_id"] for g in body["gates"]}["ctem.analyst_review"] == str(
            fixed_id("gate-item")
        )
        assert body["ticketing"]["connected"] is True
        assert body["owner_fleet"]["slug"] == CTEM_LOOP_CASE_FLEET
        assert body["scoping"]["relevance"]["pir"]["name"] == "Ransomware on endpoints"
        assert body["check"] == {"last": None, "unavailable": None}
        sample = next(s for s in body["validation_scopes"]["scopes"] if s["kind"] == "sample")
        assert [(g["name"], g["asset_count"]) for g in sample["groups"]] == [("Windows sample", 3)]


async def test_the_next_open_shows_what_was_just_changed(seeded: tuple[ScratchDatabase, dict[str, Any]]) -> None:
    db, world = seeded
    await page._open(db, world, who="viewer")
    async with db.sessions() as session:
        await session.execute(update(Fleet).values(is_archived=True))
        await session.execute(update(WorkItem).where(WorkItem.id == fixed_id("gap")).values(status="done"))
        session.add(
            CtemCaseEvent(
                case_id=world["case"],
                at=datetime.now(UTC),
                actor=str(world["viewer"]),
                kind="note",
                reason="Seen on site.",
            )
        )
        await session.commit()
    body, _ = await page._open(db, world, who="viewer")
    assert body["owner_fleet"]["active"] is False
    assert [d["family"] for d in body["case_decisions"]] == ["rule_change"]
    assert ("Vic Viewer", "Seen on site.") in {(e["actor_name"], e["reason"]) for e in body["history"]}


async def test_one_statement_lists_what_one_listing_per_prefix_did(
    seeded: tuple[ScratchDatabase, dict[str, Any]],
) -> None:
    db, world = seeded
    limits = {gate_order.PRODUCTION_CHANGE_RULE_PREFIX: 2, "ctem:evidence:": 5, "openaev:detection-desk:gap:": 5}
    async with db.sessions() as session:
        for n in range(4):
            session.add(
                WorkItem(
                    title=f"Rule {n}",
                    correlation_key=f"{gate_order.PRODUCTION_CHANGE_RULE_PREFIX}{n}",
                    is_company_managed=True,
                    status="done" if n == 3 else "open",
                    created_at=page.NOW + timedelta(minutes=n),
                )
            )
        await session.commit()
    for who in ("admin", "viewer"):
        user_id = str(world[who])
        readable = await work_item_service.readable_workspaces_of(user_id)
        listed = await work_item_service.list_open_by_prefix(
            user_id=user_id, limits=limits, readable_workspaces=readable
        )
        apart = [
            item["id"]
            for prefix, limit in limits.items()
            for item in await work_item_service.list_work_items(
                user_id=user_id, correlation_key_prefix=prefix, open_only=True, limit=limit
            )
        ]
        assert sorted(i["id"] for i in listed) == sorted(apart)
        assert len([i for i in listed if i["title"].startswith("Rule ")]) == 2
        assert (str(fixed_id("other-item")) in apart) is (who == "admin")
        rows = await gate_order.case_decisions(str(world["case"]), user_id=user_id)
        assert all(row["waiting"] for row in rows)


async def test_a_setting_read_alone_is_the_one_of_the_whole_profile(
    seeded: tuple[ScratchDatabase, dict[str, Any]],
) -> None:
    db, world = seeded
    names = ("validation_sample_groups", "case_decision_fallback", "prioritization_policy", "posture_target")
    saved = f"group:{uuid.uuid4()}"
    async with db.sessions() as session:

        async def same() -> Any:
            row = await org_context.current_version(session, world["org"])
            whole = await org_context.settings_profile(session, row)
            alone = await org_context.fields_profile(session, world["org"], names)
            assert alone is not None
            assert [getattr(alone, n) for n in names] == [getattr(whole, n) for n in names]
            return alone

        assert (await same()).case_decision_fallback == f"group:{world['team']}"
        # A field its table does not hold is answered by the profile as saved.
        await session.execute(update(CasesSettings).values(settings={}))
        await session.execute(update(OrganizationProfileRecord).values(profile={"case_decision_fallback": saved}))
        session.expire_all()
        assert (await same()).case_decision_fallback == saved
        assert await org_context.fields_profile(session, uuid.uuid4(), names) is None


#: The asks made (minutes ago), and what the page says of the catch-up.
_ASKED = {
    "never asked: in the backlog": ([], "catch_up"),
    "asked a moment ago": ([5], None),
    "asked long ago: asked again": ([60 * 24 * 30], "catch_up"),
    "every ask spent": ([60 * 24 * 30] * case_routing.MAX_ASKS, "catch_up_spent"),
}


@pytest.mark.parametrize("runs", [False, True])
@pytest.mark.parametrize("name", sorted(_ASKED))
async def test_the_catch_up_of_one_case_is_the_one_of_the_list(
    seeded: tuple[ScratchDatabase, dict[str, Any]], name: str, runs: bool
) -> None:
    db, world = seeded
    asks, expected = _ASKED[name]
    async with db.sessions() as session:
        await session.execute(
            CtemCaseEvent.__table__.delete().where(CtemCaseEvent.kind == case_routing.OWNER_REQUESTED)
        )
        # The case's own open items answer an ask: this case has none.
        await session.execute(update(WorkItem).values(status="done"))
        for minutes in asks:
            session.add(
                CtemCaseEvent(
                    case_id=world["case"],
                    at=datetime.now(UTC) - timedelta(minutes=minutes),
                    actor="system",
                    kind=case_routing.OWNER_REQUESTED,
                    to_value=CTEM_LOOP_CASE_FLEET,
                )
            )
        if runs:
            automation = (
                await session.execute(Assignment.__table__.select().where(Assignment.name == CTEM_CASE_ASSIGNMENT_NAME))
            ).first()
            assert automation is not None
            session.add(
                AssignmentRun(
                    agent_id=automation.agent_id,
                    assignment_id=automation.id,
                    status="running",
                    trigger_context={"object_id": str(world["case"])},
                )
            )
        await session.commit()
        case = await session.get(CtemCase, world["case"])
        assert case is not None
        history = (await case_history.events_of(session, [case.id]))[case.id]
        fleets = await case_routing.case_fleets(session)
        found = await case_routing.catch_up_of_case(session, case, history, fleets)
        page._cold_worker()
        row: dict[str, Any] = {"id": str(case.id), "state": case.state}
        await case_routing.with_catch_up(session, [row])
    assert found == {key: value for key, value in row.items() if key not in ("id", "state")}
    assert set(found) == (set() if runs or expected is None else {expected})
