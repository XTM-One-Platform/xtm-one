# SPDX-License-Identifier: Apache-2.0

"""#6983 on PostgreSQL: a team ticket lists the devices of its case, and a corrected list never moves a ticket.

The inventory, its owners, the signals and the members are the real ones, read by ``case_asset_facts`` and the routed
sync; only the tracker is a fake.
"""

from __future__ import annotations

import csv
import uuid
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from app.models.ctem_case import CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.group import Group
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.services.ctem.assets import identifier_index
from app.services.ctem.core import case_tickets
from app.services.ctem.ticketing import links
from app.services.ctem.ticketing import ticket_behaviors as tb
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.inventory import asset_store
from tests.test_ctem_case_host_join_6596_postgres import NOW, _alone
from tests.test_ctem_same_name_devices_6688_postgres import HOST, World, world
from tests.test_ctem_ticket_leave_shared_6692 import Tracker

__all__ = ["_alone", "world"]
pytestmark = pytest.mark.integration

BASE = "https://xtm.example"
#: Past the damping of a move.
LATER = NOW + tk.MOVE_DAMPING + timedelta(hours=1)
FORMER = [f"laptop-old-{n}" for n in range(6)]


class Desk:
    """The Default and two teams, a tracker each, over the case of a :class:`World`."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.trackers = {"default": Tracker("ITS"), "x": Tracker("X"), "y": Tracker("Y")}
        self.teams: dict[str, uuid.UUID] = {}
        self.writes: list[str] = []

    @property
    def behaviors(self) -> tb.TicketBehaviors:
        def one(slug: str) -> tb.Behavior:
            default = slug == tb.DEFAULT_ID
            return tb.Behavior(
                id=slug,
                row_id=uuid.uuid4(),
                name=slug.title(),
                is_default=default,
                owner_group="" if default else str(self.teams[slug]),
                integration=f"int-{slug}",
                project=slug.upper(),
            )

        return tb.TicketBehaviors(default_behavior=one(tb.DEFAULT_ID), teams=(one("x"), one("y")))

    async def owned(self, name: str, *devices: str, team: str = "") -> str:
        """An asset of *team*, or of nobody."""
        asset_id = await self.world.asset(name, *devices)
        await self.give(asset_id, team)
        return asset_id

    async def give(self, asset_id: str, team: str) -> None:
        session = self.world.session
        key = await session.scalar(
            select(OrganizationAsset.canonical_key).where(OrganizationAsset.id == uuid.UUID(asset_id))
        )
        owner = select(OrganizationAssetOwner).where(OrganizationAssetOwner.subject_key == key)
        row = (await session.scalars(owner)).one()
        row.owner_user_id, row.owner_group_id = None, self.teams.get(team)
        await session.commit()

    async def close(self, *signals: CtemSignal) -> None:
        wanted = [str(s.id) for s in signals]
        await self.world.session.execute(
            update(CtemCaseIssue).where(CtemCaseIssue.external_id.in_(wanted)).values(open=False)
        )
        await self.world.session.commit()

    async def facts(self) -> list[tt.AssetFacts]:
        return await tt.case_asset_facts(self.world.session, self.world.case)

    async def sync(self, *, create: bool = False, now: Any = LATER, **kw: Any) -> tk.SyncOutcome:
        out = await tk.sync_case_routed(
            self.world.session,
            self.world.case,
            self.behaviors,
            create=create,
            by_person=create,
            base_url=BASE,
            now=now,
            **kw,
        )
        await self.world.session.commit()
        return out

    async def opened_before(self, target: str, *names: str) -> str:
        """A ticket the releases before #6983 opened on *target*, listing *names* as written on the signals."""
        behavior = self.behaviors.by_id(target)
        assert behavior is not None
        lines, _csv = tt.assets_block([tt.AssetFacts(n) for n in names], base_url=BASE)
        await tk.ensure_ticket(
            self.world.session,
            self.world.case,
            cast(Any, self.trackers[target]),
            behavior.sync,
            integration=behavior.integration,
            base_url=BASE,
            now=NOW,
            target=target,
            asset_lines=lines,
        )
        case = self.world.case
        case.tickets = [
            {**t, "sync": {k: v for k, v in t["sync"].items() if k != "stands_for"}} for t in case.tickets or []
        ]
        await self.world.session.commit()
        ticket = tk.managed_ticket(case, target)
        assert ticket is not None
        return str(ticket["key"])

    def held(self) -> dict[str, str]:
        return {case_tickets.ticket_target(t): str(t["status"]) for t in tk.managed_tickets(self.world.case)}

    def body(self, target: str) -> str:
        return next(iter(self.trackers[target].issues.values())).body

    def untouched(self) -> bool:
        """No ticket has a comment, and none was cancelled."""
        issues = [i for t in self.trackers.values() for i in t.issues.values()]
        return not any(i.comments or i.status == "cancelled" for i in issues)


@pytest.fixture
async def desk(world: World, monkeypatch: pytest.MonkeyPatch) -> Desk:
    made = Desk(world)
    for slug in ("x", "y"):
        team = Group(name=f"Team {slug.upper()}")
        world.session.add(team)
        await world.session.flush()
        made.teams[slug] = team.id
    # Nobody owns the case: a device with no owner goes to the Default.
    world.case.owner_group_id = None
    await world.session.commit()

    async def adapter_for(_db: Any, *, target: Any = None, repository: str = "") -> Any:
        return made.trackers[target.id]

    monkeypatch.setattr(tk, "adapter_for", adapter_for)
    return made


async def _renamed_laptop(desk: Desk, team: str = "x") -> str:
    """One laptop of *team* whose signals carry its name and six former ones."""
    laptop = await desk.owned("laptop", "d1", team=team)
    for name in ("laptop", *FORMER):
        await desk.world.join("d1", name)
    return laptop


def _names(facts: list[tt.AssetFacts]) -> list[str]:
    return sorted(f.name for f in tt.listed(facts))


# --- The list ------------------------------------------------------------------------------------


async def test_a_renamed_device_is_one_entry_with_its_owner_and_its_link(desk: Desk) -> None:
    laptop = await _renamed_laptop(desk)
    facts = await desk.facts()
    assert [(f.name, f.asset_id, f.owner_label) for f in facts] == [("laptop", laptop, "Team X")]
    assert [r.target.id for r in tt.route(desk.behaviors, facts)] == ["x"]
    lines, _csv = tt.assets_block(facts, base_url=BASE)
    assert lines[-1] == f"- **Team X** (1): [laptop]({links.asset_url(BASE, laptop)})"


async def test_a_former_name_with_no_device_id_is_routed_to_the_team_of_its_device(desk: Desk) -> None:
    laptop = await desk.owned("laptop", "d1", team="x")
    session = desk.world.session
    source = (await session.scalars(select(OrganizationAssetSource))).one()
    source.identifiers = {"hostname": ["laptop", "laptop-before"]}
    signal = await desk.world.join("d1", "laptop-before")
    signal.source_external_id, signal.evidence = None, {"assets": ["laptop-before"]}
    await session.commit()
    facts = await desk.facts()
    assert [(f.asset_id, f.owner_label) for f in facts] == [(laptop, "Team X")]


@pytest.mark.parametrize("teams", [("x", "x"), ("x", "y")])
async def test_two_devices_of_one_name_are_two_entries_each_with_its_link(desk: Desk, teams: tuple[str, str]) -> None:
    ids = [await desk.owned(HOST, f"d{n}", team=team) for n, team in enumerate(teams)]
    for n in range(2):
        await desk.world.join(f"d{n}")
    facts = await desk.facts()
    assert {f.asset_id for f in facts} == set(ids)
    text = "\n".join(tt.assets_block(facts, base_url=BASE)[0])
    assert all(text.count(links.asset_url(BASE, asset_id)) == 1 for asset_id in ids)
    assert len(list(csv.reader(tt.assets_csv(facts).splitlines()))) == 3


async def test_a_shared_name_nothing_settles_is_listed_once_without_a_link(desk: Desk) -> None:
    await desk.owned(HOST, "d1", team="x")
    await desk.owned(HOST, "d2", team="y")
    signal = await desk.world.join("d1")
    signal.source_external_id, signal.evidence = None, {"assets": [HOST]}
    await desk.world.session.commit()
    for _read in range(3):
        assert [(f.name, f.asset_id, f.owner_label) for f in await desk.facts()] == [(HOST, "", "")]


async def test_a_coverage_case_lists_its_open_devices_and_routes_on_all(desk: Desk) -> None:
    signals = []
    for n in range(29):
        await desk.owned(f"host-{n:02}", f"d{n}", team="x")
        signals.append(await desk.world.join(f"d{n}", f"host-{n:02}"))
    desk.world.case.remediation_kind = "restore_coverage"
    desk.world.case.keys = ["restore_coverage:cause/xtm_one/no_sensor"]
    await desk.close(*signals[2:])
    facts = await desk.facts()
    assert len(facts) == 29 and _names(facts) == ["host-00", "host-01"]


async def test_a_patch_case_lists_as_many_devices_as_its_page_counts(desk: Desk) -> None:
    await _renamed_laptop(desk)
    for n in range(2):
        await desk.owned(HOST, f"m{n}", team="y")
        await desk.world.join(f"m{n}")
    await desk.close(await desk.world.join("unknown-device", "not-in-inventory"))
    page = await desk.world.page()
    assert len(tt.listed(await desk.facts())) == page["asset_count"] == 4


async def test_a_product_member_with_unknown_assets_does_not_freeze_the_list(desk: Desk) -> None:
    await desk.owned("srv", "d1", team="x")
    await desk.world.join("d1", "srv")
    desk.world.session.add(CtemCaseIssue(case_id=desk.world.case_id, source="openaev", external_id="f-1", open=True))
    await desk.world.session.commit()
    assert _names(await desk.facts()) == ["srv"]


async def test_the_repository_of_a_code_finding_is_kept(desk: Desk) -> None:
    signal = await desk.world.join("d1", "acme-app")
    signal.evidence = {**signal.evidence, "repository": "acme/app"}
    await desk.world.session.commit()
    routed = tt.route(desk.behaviors, await desk.facts())
    assert [tt.repository_of(r) for r in routed] == ["acme/app"]


# --- The tickets a case already has --------------------------------------------------------------


async def test_a_corrected_name_keeps_the_default_ticket_beside_the_teams(desk: Desk) -> None:
    """Point 1a: the Default ticket was opened for former names alone, and every device is team X's."""
    await _renamed_laptop(desk)
    await desk.opened_before("default", *FORMER)
    await desk.opened_before("x", "laptop")
    before = desk.body("default")
    for n in range(3):
        await desk.sync(now=LATER + timedelta(days=n))
    await desk.sync(create=True, now=LATER + timedelta(days=4))
    assert desk.held() == {"default": "open", "x": "open"} and desk.untouched()
    assert desk.body("default") == before
    assert [len(t.issues) for t in desk.trackers.values()] == [1, 1, 0]
    # It is still followed to its closure.
    desk.trackers["default"].issues["ITS-1"].status = "done"
    await desk.sync(now=LATER + timedelta(days=5))
    assert desk.held()["default"] == "done"


async def test_a_corrected_name_opens_no_second_ticket_and_the_first_is_followed(desk: Desk) -> None:
    """Point 1b: the Default ticket is the only one, and every device is now team X's."""
    laptop = await _renamed_laptop(desk)
    await desk.opened_before("default", *FORMER)
    await desk.sync()
    await desk.sync(create=True, now=LATER + timedelta(days=1))
    assert desk.held() == {"default": "open"} and desk.untouched()
    assert not desk.trackers["x"].issues
    # Its description lists the one device, linked, under its owner.
    assert f"- **Team X** (1): [laptop]({links.asset_url(BASE, laptop)})" in desk.body("default")
    assert not any(name in desk.body("default") for name in FORMER)
    desk.trackers["default"].issues["ITS-1"].status = "done"
    out = await desk.sync(now=LATER + timedelta(days=2))
    assert desk.held() == {"default": "done"} and out.retest_requested


async def test_an_owner_that_changes_after_the_correction_still_moves_the_ticket(desk: Desk) -> None:
    laptop = await _renamed_laptop(desk)
    await desk.opened_before("default", *FORMER)
    await desk.sync()
    await desk.give(laptop, "y")
    kept = await desk.sync(now=LATER + timedelta(days=1))
    assert any("ITS-1 kept: no ticket yet on y" in n for n in kept.notes)
    await desk.sync(create=True, now=LATER + timedelta(days=2))
    assert desk.held() == {"y": "open"}
    assert desk.trackers["default"].issues["ITS-1"].status == "cancelled"


async def test_an_owner_that_changed_before_the_first_pass_moves_the_ticket(desk: Desk) -> None:
    """The name was always right: only the owner explains the difference."""
    server = await desk.owned("srv", "d1", team="x")
    await desk.world.join("d1", "srv")
    await desk.opened_before("x", "srv")
    await desk.give(server, "y")
    await desk.sync(create=True)
    assert desk.held() == {"y": "open"}
    assert desk.trackers["x"].issues["X-1"].status == "cancelled"


async def test_the_ticket_kept_during_an_owner_change_is_still_read(desk: Desk) -> None:
    """It was not before #6983: the ticket waiting for the new team's had its Done unseen."""
    server = await desk.owned("srv", "d1", team="x")
    await desk.world.join("d1", "srv")
    await desk.sync(create=True, now=NOW)
    await desk.give(server, "y")
    desk.trackers["x"].issues["X-1"].status = "done"
    out = await desk.sync()
    assert desk.held() == {"x": "done"} and out.retest_requested


async def test_a_team_whose_devices_all_recovered_keeps_its_ticket(desk: Desk) -> None:
    signals = {}
    for n, team in enumerate("xy"):
        await desk.owned(f"host-{team}", f"d{n}", team=team)
        signals[team] = await desk.world.join(f"d{n}", f"host-{team}")
    desk.world.case.remediation_kind = "restore_coverage"
    desk.world.case.keys = ["restore_coverage:cause/xtm_one/no_sensor"]
    await desk.sync(create=True, now=NOW)
    assert desk.held() == {"x": "open", "y": "open"}
    before = desk.body("x")
    await desk.close(signals["x"])
    await desk.sync()
    assert desk.held() == {"x": "open", "y": "open"} and desk.untouched()
    assert desk.body("x") == before and "host-y" not in before
    # With no open device left at all, both are followed to their closure.
    await desk.close(signals["y"])
    for team in "xy":
        desk.trackers[team].issues[f"{team.upper()}-1"].status = "done"
    await desk.sync(now=LATER + timedelta(days=1))
    assert desk.held() == {"x": "done", "y": "done"}


async def test_a_pinned_ticket_lists_the_devices_the_title_counts_and_never_moves(desk: Desk) -> None:
    signals = []
    for n, team in enumerate("xy"):
        await desk.owned(f"host-{team}", f"d{n}", team=team)
        signals.append(await desk.world.join(f"d{n}", f"host-{team}"))
    desk.world.case.remediation_kind = "restore_coverage"
    desk.world.case.keys = ["restore_coverage:cause/xtm_one/no_sensor"]
    await desk.opened_before("default", "host-x", "host-y")
    tk._pin(desk.world.case, "default")
    await desk.close(signals[0])
    await desk.sync(create=True)
    assert desk.held() == {"default": "open"} and desk.untouched()
    assert "host-y" in desk.body("default") and "host-x" not in desk.body("default")


async def test_the_corrected_list_is_written_once(desk: Desk) -> None:
    await _renamed_laptop(desk)
    await desk.opened_before("x", "laptop", *FORMER)
    tracker = desk.trackers["x"]
    writes: list[str] = []
    rewrite = tracker.rewrite_body

    async def counted(key: str, draft: Any) -> None:
        writes.append(key)
        await rewrite(key, draft)

    tracker.rewrite_body = counted  # type: ignore[method-assign]
    for n in range(4):
        await desk.sync(now=LATER + timedelta(hours=n))
    assert writes == ["X-1"] and FORMER[0] not in desk.body("x")


# --- An inventory that does not answer -----------------------------------------------------------


@pytest.mark.parametrize("what", ["index", "owners"])
async def test_an_unread_inventory_changes_nothing_but_the_status(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    from app.services.inventory import asset_owners

    await _renamed_laptop(desk)
    await desk.opened_before("default", *FORMER)
    await desk.opened_before("x", "laptop")
    bodies = desk.body("default"), desk.body("x")

    async def unreadable(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the inventory does not answer")

    with monkeypatch.context() as patched:
        patched.setattr(
            *((asset_store, "identifier_index") if what == "index" else (asset_owners, "effective_owners")), unreadable
        )
        identifier_index._identifier_memo.clear()
        with pytest.raises(tt.AssetsUnreadError):
            await desk.facts()
        desk.trackers["x"].issues["X-1"].status = "in_progress"
        out = await desk.sync(create=True, hand_steps=["Install build 4.8.1"])
        assert out.code == "assets_unread" and not out.created
        assert desk.held() == {"default": "open", "x": "in_progress"} and desk.untouched()
        assert (desk.body("default"), desk.body("x")) == bodies
        moved = await tk.move_case_ticket(
            desk.world.session, desk.world.case, desk.behaviors, to="Y", now=LATER, by_person=True
        )
        assert moved.code == "assets_unread" and not desk.trackers["y"].issues
    identifier_index._identifier_memo.clear()
    # The steps waited for the pass that reads the devices again.
    await desk.sync(now=LATER + timedelta(hours=1))
    assert "Install build 4.8.1" in desk.body("x")
