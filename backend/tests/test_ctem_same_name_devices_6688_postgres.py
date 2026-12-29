# SPDX-License-Identifier: Apache-2.0

"""#6688 on PostgreSQL: devices that share a name, and a device whose name is another's.

Two laptops named alike, one computer enrolled again and a laptop renamed: each signal goes to the inventory asset
of the device id its source gives. The case is read through the API, routed by the sweep, closed by its own pass.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import delete, func, select

from app.api.v1 import ctem_cases as api
from app.core import database
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
)
from app.models.user import User
from app.services import exposure_findings as ef
from app.services.builtin_tools.ctem_cases import UNKNOWN_ASSET_ID, build_ctem_case_tools
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import case_issue_fold as fold
from app.services.ctem.cases import case_open, member_close
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import advisory_members, case_join, opening_pause
from app.services.ctem.scoping.acceptance_fill import fill_cases
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_case_host_join_6596_postgres import CVE, NOW, _alone, _case

__all__ = ["_alone"]
pytestmark = pytest.mark.integration

HOST = "macbook-pro"
#: Two device ids as Defender writes them.
DEVICE, OTHER_DEVICE = "a1" * 20, "b2" * 20


class World:
    """One organization, its administrator and one open case."""

    def __init__(self, session: Any, org: uuid.UUID, admin: uuid.UUID, case: CtemCase) -> None:
        self.session, self.org, self.admin, self.case = session, org, admin, case
        self.case_id = case.id

    async def asset(self, name: str, *devices: str, source: str = "defender", owner: uuid.UUID | None = None) -> str:
        """An inventory asset of *owner* (the administrator) holding the source records *devices*."""
        asset = OrganizationAsset(
            organization_id=self.org, canonical_key=uuid.uuid4().hex, name=name, name_key=name.casefold(), fields={}
        )
        self.session.add(asset)
        self.session.add(
            OrganizationAssetOwner(
                organization_id=self.org,
                subject_kind="asset",
                subject_key=asset.canonical_key,
                owner_user_id=owner or self.admin,
                origin="person",
            )
        )
        await self.session.flush()
        for device in devices:
            self.session.add(
                OrganizationAssetSource(
                    organization_id=self.org,
                    asset_id=asset.id,
                    source=source,
                    external_id=device,
                    identifiers={"hostname": [name]},
                    last_seen_at=NOW,
                )
            )
            self.session.add(
                OrganizationAssetRecord(
                    organization_id=self.org,
                    source=source,
                    external_id=device,
                    asset_id=asset.id,
                    name=name,
                    name_key=name.casefold(),
                )
            )
        await self.session.commit()
        return str(asset.id)

    async def signal(self, device: str, host: str = HOST, *, cve: str = CVE) -> CtemSignal:
        """The signal of the finding of *device*, as the Defender read records it and the gate decides it."""
        signal = CtemSignal(
            id=uuid.uuid4(),
            organization_id=self.org,
            trigger_path="new_vulnerability",
            lens="inside",
            source_provider="defender",
            source_external_id=f"{device}:{cve}:apple/macos",
            subject_kind="vulnerability",
            subject_ref=cve,
            dedupe_key=f"signal-{uuid.uuid4().hex}",
            evidence={"cve_id": cve, "assets": [device, host]},
            state="confirmed",
            decision={"outcome": "case", "reconcile": {"assets": [host]}},
            recorded_via="listener",
            recorded_by="system",
            first_seen_at=NOW,
            last_seen_at=NOW,
            observed_at=NOW,
            seen_count=1,
        )
        self.session.add(signal)
        await self.session.flush()
        return signal

    async def join(self, device: str, host: str = HOST, *, cve: str = CVE) -> CtemSignal:
        """The signal of *device*, joined to the case as the loop joins it."""
        signal = await self.signal(device, host, cve=cve)
        assert await case_open.join_case(self.session, signal, self.case, now=NOW)
        await self.session.commit()
        return signal

    async def finding(
        self,
        device: str,
        host: str = HOST,
        *,
        listed: bool = True,
        version: str = "26.5.1",
        software: tuple[str, str] = ("apple", "macos"),
    ) -> None:
        """The finding of *device*: listed by the source, or fixed (a later complete read lists it no more)."""
        row = ef.FindingRow(
            asset_key=device,
            finding_key=f"{CVE}:apple/macos",
            kind="vulnerability",
            external_id=f"{device}:{CVE}:apple/macos",
            severity="high",
            installed_version=version,
            software_vendor=software[0],
            software_product=software[1],
            title=f"{CVE} on {host}",
            identity_keys=(device, host),
        )
        reads = [{device: [row]}] if listed else [{device: [row]}, {device: []}]
        for at, rows in enumerate(reads):
            done = await ef.record(
                self.session,
                organization_id=self.org,
                provider="defender",
                source_kind="sync",
                integration_id=f"defender-{device}",
                rows=rows,
                now=NOW + timedelta(hours=at),
            )
            assert done.errors == 0
        await self.session.commit()

    async def issues(self) -> dict[str, bool]:
        """Per member signal, whether its issue is open."""
        self.session.expire_all()
        found = await self.session.execute(
            select(CtemCaseIssue.external_id, CtemCaseIssue.open).where(CtemCaseIssue.case_id == self.case_id)
        )
        return {external_id: is_open for external_id, is_open in found.all()}

    async def page(self) -> dict[str, Any]:
        """The case as its page reads it, once the sweep routed and titled it."""
        await owner_of.route_open_cases(self.session, now=NOW)
        await self.session.commit()
        self.session.expire_all()
        user = await self.session.get(User, self.admin)
        out: dict[str, Any] = await api.get_ctem_case(self.case_id, Response(), self.session, user)
        return out

    async def group(self, *assets: str) -> uuid.UUID:
        """An asset group holding every record of *assets*."""
        group = OrganizationAssetGroup(
            organization_id=self.org, source="manual", external_id=uuid.uuid4().hex, name="Lab", name_key="lab"
        )
        self.session.add(group)
        await self.session.flush()
        wanted = [uuid.UUID(a) for a in assets]
        found = select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.asset_id.in_(wanted))
        for record_id in (await self.session.scalars(found)).all():
            self.session.add(OrganizationAssetGroupMember(group_id=group.id, record_id=record_id))
        await self.session.commit()
        return group.id

    async def lists(self, *, asset: str | None = None, group: uuid.UUID | None = None, name: str | None = None) -> bool:
        """Whether the case list of one asset, of an asset group or of a name holds the case."""
        self.session.expire_all()
        assets = None
        if asset or group:
            asset_id = uuid.UUID(asset) if asset else None
            assets = await api._inventory_assets(self.session, self.org, asset_id=asset_id, group_id=group)
        cases = await store.list_cases(self.session, organization_id=self.org, vertical="cyber")
        view = await view_of.viewer_view(self.session, str(self.admin), "cyber")
        rows, _counts = view_of.list_for_viewer(cases, view, assets=assets, asset=name, open_only=True)
        return [r["id"] for r in rows] == [str(self.case_id)]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(opening_pause, "is_on", yes)
    monkeypatch.setattr(case_join, "flag_decisions_on_join", nothing)
    async with (
        scratch_database("ctemsamename6688", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
        admin = User(id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin")
        session.add_all([org, admin])
        await session.flush()
        case = _case(org.id, admin.id, f"Patch {CVE} on 9 devices")
        case.product_label = "macOS"
        session.add(case)
        await session.flush()
        route = owner_of.Route(admin.id, "asset owner (9 of 9 affected assets)")
        session.add(owner_of.owner_event(case.id, route, now=NOW - timedelta(days=20), actor="system"))
        await session.commit()
        yield World(session, org.id, admin.id, case)


def _rows(page: dict[str, Any]) -> dict[str | None, dict[str, Any]]:
    rows = page["asset_table"]["rows"]
    assert len({r["key"] for r in rows}) == len(rows), "each row has a key of its own"
    return {r["asset_id"]: r for r in rows}


async def test_two_devices_of_one_name_are_two_issues_and_two_rows(world: World) -> None:
    """One is fixed, the other still listed: neither hides the other, and every count says two."""
    first, second = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    await world.finding("d1", listed=False, version="26.7.3")
    await world.finding("d2")
    fixed, exposed = await world.join("d1"), await world.join("d2")
    fixed_id, exposed_id = str(fixed.id), str(exposed.id)
    assert await world.issues() == {fixed_id: True, exposed_id: True}

    closed = await member_close.close_signal_members(
        world.session, organization_id=world.org, provider="defender", external_id=f"d1:{CVE}:apple/macos"
    )
    await world.session.commit()
    assert closed and await world.issues() == {fixed_id: False, exposed_id: True}

    page = await world.page()
    rows = _rows(page)
    assert set(rows) == {first, second}, "no leftover row for the shared name"
    assert {a: r["state"] for a, r in rows.items()} == {first: "fixed", second: "exposed"}
    assert {r["name"] for r in rows.values()} == {f"{HOST} ({first[:8]})", f"{HOST} ({second[:8]})"}
    assert "26.7.3" not in str(rows[second]["running_versions"]) and "26.5.1" not in str(
        rows[first]["running_versions"]
    )
    assert page["title"] == f"Patch {CVE} on 2 devices"
    assert page["asset_count"] == page["asset_table"]["member_count"] == page["asset_table"]["total"] == 2
    assert page["open_asset_count"] == 1 and page["owner_basis"]["affected"] == 2
    assert await close.close_unaffected_patch_cases(world.session) == 0, "the exposed one keeps the case open"


async def test_two_windows_devices_of_one_name_are_each_judged_on_their_own_build(world: World) -> None:
    """No fix of the case is on their build line (#6721): only the one that left its closed build is not affected."""
    world.case.product_label, world.case.fixed_versions = "Windows 11", {"Windows 11": "10.0.26200.10251"}
    verdicts, states = {}, {}
    for device, closed_on in ((DEVICE, "10.0.26300.9000"), (OTHER_DEVICE, "10.0.26300.9974")):
        asset = await world.asset(HOST, device)
        held = await world.session.get(OrganizationAsset, uuid.UUID(asset))
        held.fields = {"os_family": {"value": "Windows"}, "os_version": {"value": "10.0.26300.9974"}}
        await world.finding(device, listed=False, version=closed_on, software=("microsoft", "windows_11"))
        await world.join(device)
        left = closed_on != "10.0.26300.9974"
        verdicts[f"{HOST} ({asset[:8]})"] = close_reasons.NOT_AFFECTED if left else close.EXPOSED
        states[asset] = "fixed" if left else "fix_unknown"
    assert {a: r["state"] for a, r in _rows(await world.page()).items()} == states
    signals = list((await world.session.scalars(select(CtemSignal))).all())
    case = await world.session.get(CtemCase, world.case_id)
    found = await close.decide_case(world.session, case, signals, now=NOW + timedelta(hours=2), stale_days=30)
    assert {v.name: v.verdict for v in found} == verdicts, [v.line for v in found]


async def test_two_records_of_one_computer_are_one_issue_and_one_row(world: World) -> None:
    asset = await world.asset(HOST, "d1", "d2")
    await world.finding("d2")
    old, new = await world.join("d1"), await world.join("d2")
    old_id, folded = str(old.id), (new.decision or {}).get(advisory_members.FOLDED_INTO)
    assert await world.issues() == {old_id: True} and folded == f"signal:{old_id}"
    page = await world.page()
    rows = _rows(page)
    assert set(rows) == {asset} and rows[asset]["name"] == HOST
    assert page["asset_count"] == page["owner_basis"]["affected"] == page["asset_table"]["total"] == 1


async def test_a_renamed_device_is_its_own_record_even_when_its_name_is_unique(world: World) -> None:
    """The signal names ``new-name``, which one other asset has; its device id is a record of ``old-name``."""
    held = await world.asset("old-name", "d2")
    await world.asset("old-name", "d1")
    person = User(id=uuid.uuid4(), email="other@test.local", full_name="Other", hashed_password="x", role="user")
    world.session.add(person)
    await world.session.flush()
    other = await world.asset("new-name", "i9", source="intune", owner=person.id)
    await world.finding("d2", "new-name")
    await world.join("d2", "new-name")
    page = await world.page()
    rows = _rows(page)
    assert set(rows) == {held} and other not in rows
    row = rows[held]
    assert row["state"] == "exposed" and row["name"].startswith("new-name"), "found under the name its source gives"
    assert page["asset_count"] == page["owner_basis"]["affected"] == page["owner_basis"]["assets"] == 1
    case = await world.session.get(CtemCase, world.case_id)
    assert case.owner_user_id == world.admin, "never the owner of the other asset of that name"


async def _accept(world: World, device: str, host: str) -> None:
    """Another case on the same flaw, accepted as a risk, whose one signal is about *device*."""
    case = _case(world.org, world.admin, f"Patch {CVE} on 1 device")
    case.state, case.state_since = "accepted_risk", NOW
    case.accepted_until, case.accepted_reason = datetime.now(UTC) + timedelta(days=90), "compensating control"
    case.keys = world.case.keys = [f"patch:vulnerability/{CVE.lower()}"]
    world.session.add(case)
    await world.session.flush()
    signal = await world.signal(device, host)
    signal.evidence = {**signal.evidence, "event": "defender_device_vulnerability"}
    signal.case_id, signal.state = case.id, "case_opened"
    await world.session.flush()
    await fill_cases(world.session)
    await world.session.commit()


async def test_a_risk_accepted_on_one_device_of_a_shared_name_is_its_row_alone(world: World) -> None:
    """#6703 lists the accepted devices by name: the row's own asset says which of the two it is."""
    first, second = await world.asset(HOST, DEVICE), await world.asset(HOST, OTHER_DEVICE)
    await _accept(world, DEVICE, HOST)
    for device in (DEVICE, OTHER_DEVICE):
        await world.finding(device)
        await world.join(device)
    rows = _rows(await world.page())
    assert {a: r["state"] for a, r in rows.items()} == {first: "accepted", second: "exposed"}


@pytest.mark.parametrize(("device", "state"), [(DEVICE, "accepted"), (OTHER_DEVICE, "exposed")])
async def test_a_risk_accepted_on_a_renamed_device_is_not_that_of_its_namesake(
    world: World, device: str, state: str
) -> None:
    """``new-name`` is the case's name for the asset ``old-name``, and the inventory's for another one."""
    held = await world.asset("old-name", DEVICE)
    await world.asset("new-name", OTHER_DEVICE)
    await _accept(world, device, "new-name")
    await world.finding(DEVICE, "new-name")
    await world.join(DEVICE, "new-name")
    rows = _rows(await world.page())
    assert {a: r["state"] for a, r in rows.items()} == {held: state}


async def test_a_device_the_inventory_does_not_hold_is_never_guessed(world: World) -> None:
    """Two unknown ids under one name: two issues, and no asset of that name is said to be theirs."""
    assets = {await world.asset(HOST, "d1"), await world.asset(HOST, "d2")}
    one, two = await world.join("d8"), await world.join("d9")
    ids = {str(one.id), str(two.id)}
    assert set(await world.issues()) == ids
    rows = _rows(await world.page())
    assert not assets & set(rows)
    assert all(r["ambiguous"] for r in rows.values())


async def test_the_ambiguous_row_stays_while_one_signal_did_not_resolve(world: World) -> None:
    first, _second = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    await world.join("d1")
    await world.join("d9")
    page = await world.page()
    rows = _rows(page)
    assert set(rows) == {first, None} and rows[None]["ambiguous"]
    assert page["asset_count"] == page["owner_basis"]["affected"] == page["asset_table"]["total"] == 2


async def test_the_open_cases_of_an_asset_are_found_by_its_id(world: World) -> None:
    """Two devices of the case and a third of their name it is not about, each on its own page and in its group."""
    first, second = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    third = await world.asset(HOST, "d3")
    await world.join("d1")
    await world.join("d2")
    assert [await world.lists(asset=a) for a in (first, second, third)] == [True, True, False]
    assert [await world.lists(group=await world.group(a)) for a in (first, third)] == [True, False]
    assert await world.lists(name=f" {HOST.upper()} "), "a name answers for every device that has it"
    assert await world.lists(name=f"{HOST} ({first[:8]})") and not await world.lists(name="another-host")


async def test_one_device_of_a_shared_name_lists_its_case_alone(world: World) -> None:
    """Nothing tells the names apart in the case: only the id says which of the two it is about."""
    first, second = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    await world.join("d1")
    assert (await world.lists(asset=first), await world.lists(asset=second)) == (True, False)


async def test_the_open_case_of_a_renamed_device_is_on_its_own_asset(world: World) -> None:
    held, other = await world.asset("old-name", "d2"), await world.asset("new-name", "i9", source="intune")
    await world.join("d2", "new-name")
    assert (await world.lists(asset=held), await world.lists(asset=other)) == (True, False)
    assert await world.lists(group=await world.group(held)) and not await world.lists(group=await world.group(other))


async def test_a_case_that_carries_no_asset_id_is_found_by_the_name(world: World) -> None:
    """One asset of the name, or a device the inventory does not hold: the name is all there is."""
    only = await world.asset("srv-1", "d1")
    await world.join("d1", "srv-1")
    assert await world.lists(asset=only)
    with pytest.raises(HTTPException) as unknown:
        await world.lists(asset=str(world.case_id))
    assert unknown.value.status_code == 404


async def _agent_lists(world: World, asset: str, *, rebuilt: bool = True) -> str | bool:
    """Whether ``list_ctem_cases`` lists the case for *asset*, as an agent reads it, or its refusal (#6873)."""
    # The agent reads the view as last built, never a build of its own on the call (#2092).
    if rebuilt:
        async with database.async_session() as session:
            await view_of.viewer_view(session, str(world.admin), "cyber", fresh=True)
    _defs, executor = build_ctem_case_tools(user_id=str(world.admin), agent_id="")
    answer = await executor.execute_tool(ToolCall(id="c", name="list_ctem_cases", arguments={"asset": asset}))
    text = str(answer.content)
    if not text.startswith("{"):
        return text
    return [row["id"] for row in json.loads(text)["cases"]] == [str(world.case_id)]


async def test_an_agent_lists_the_cases_of_an_asset_by_name_or_by_id(world: World) -> None:
    """#6873: the id tells two devices of one name apart, as the asset page does; an unknown one is refused."""
    first, second = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    unlisted = await world.asset(str(uuid.UUID(int=6873)), "d3")
    await world.join("d1")
    asked = (HOST, first, second, unlisted, str(uuid.UUID(int=6873)))
    assert [await _agent_lists(world, a) for a in asked] == [True, True, False, False, False]
    assert await _agent_lists(world, str(world.case_id)) == UNKNOWN_ASSET_ID


async def test_an_agent_finds_the_case_of_an_asset_that_left_the_inventory(world: World) -> None:
    """#6873: by the id the view was built with, then, once it is built again, by the name alone."""
    gone, _other = await world.asset(HOST, "d1"), await world.asset(HOST, "d2")
    await world.join("d1")
    assert await _agent_lists(world, gone) is True
    await world.session.execute(delete(OrganizationAsset).where(OrganizationAsset.id == uuid.UUID(gone)))
    await world.session.commit()
    assert await _agent_lists(world, gone, rebuilt=False) is True
    assert await _agent_lists(world, gone) == UNKNOWN_ASSET_ID and "try the asset's name" in UNKNOWN_ASSET_ID
    assert await _agent_lists(world, HOST) is True


async def _stored_fold(world: World, *, member_open: bool = True) -> tuple[CtemSignal, CtemSignal]:
    """What an older build stored: the signal of ``d2`` folded into the issue of ``d1``, another device."""
    await world.asset(HOST, "d1")
    await world.asset(HOST, "d2")
    member, folded = await world.signal("d1"), await world.signal("d2")
    for signal in (member, folded):
        signal.case_id, signal.state = world.case_id, "case_opened"
    folded.decision = {**(folded.decision or {}), advisory_members.FOLDED_INTO: f"signal:{member.id}"}
    world.session.add(
        CtemCaseIssue(case_id=world.case_id, source="signal", external_id=str(member.id), open=member_open)
    )
    await world.session.commit()
    return member, folded


async def _split(world: World) -> dict[str, Any]:
    out = await fold.split_devices(world.session, world.org, dry_run=False)
    await world.session.commit()
    return out


async def test_a_stored_fold_of_two_devices_is_undone_once(world: World) -> None:
    member, folded = await _stored_fold(world)
    member_id, folded_id = str(member.id), str(folded.id)
    dry = await fold.split_devices(world.session, world.org)
    assert (dry["cases_split"], dry["issues_added"], await world.issues()) == (1, 1, {member_id: True})
    done = await _split(world)
    assert (done["cases_split"], done["issues_added"], done["signals_moved"]) == (1, 1, 1)
    assert await world.issues() == {member_id: True, folded_id: True}
    stored = await world.session.get(CtemSignal, uuid.UUID(folded_id))
    assert advisory_members.FOLDED_INTO not in stored.decision and stored.case_id == world.case_id
    events = select(func.count(CtemCaseEvent.id)).where(
        CtemCaseEvent.reason == fold.SPLIT_REASON, CtemCaseEvent.kind == "issue_added"
    )
    assert await world.session.scalar(events) == 1
    again = await _split(world)
    assert (again["cases_split"], again["issues_added"], again["signals_moved"]) == (0, 0, 0)
    assert await world.session.scalar(events) == 1


async def test_a_case_an_older_build_routed_is_counted_again(world: World) -> None:
    """Its title and its owner ratio said one device: the next sweep says two, as its table does."""
    await _stored_fold(world)
    world.case.owner_routed, world.case.title = "v10", f"Patch {CVE} on {HOST}"
    await _split(world)
    page = await world.page()
    assert page["title"] == f"Patch {CVE} on 2 devices"
    assert page["asset_count"] == page["owner_basis"]["affected"] == page["asset_table"]["total"] == 2


async def test_a_fold_of_one_computer_stays(world: World) -> None:
    await world.asset(HOST, "d1", "d2")
    old, new = await world.join("d1"), await world.join("d2")
    old_id, folded = str(old.id), dict(new.decision or {})
    assert (await _split(world))["signals_moved"] == 0
    assert await world.issues() == {old_id: True} and folded[advisory_members.FOLDED_INTO] == f"signal:{old_id}"


@pytest.mark.parametrize(
    ("actor", "is_open"),
    [
        pytest.param("5a1c3f0e-0000-4000-8000-000000000001", False, id="closed by a person"),
        pytest.param("system", True, id="closed for the other device"),
    ],
)
async def test_the_issue_taken_out_of_a_closed_one(world: World, actor: str, is_open: bool) -> None:
    """A person's close is kept for both devices; a close at source said nothing of the second one."""
    member, folded = await _stored_fold(world, member_open=False)
    member_id, folded_id = str(member.id), str(folded.id)
    world.session.add(
        CtemCaseEvent(case_id=world.case_id, at=NOW, actor=actor, kind="issue_closed", issue=f"signal:{member_id}")
    )
    await world.session.commit()
    assert (await _split(world))["issues_added"] == 1
    assert await world.issues() == {member_id: False, folded_id: is_open}


async def test_a_fixed_finding_gets_a_closed_issue(world: World) -> None:
    member, folded = await _stored_fold(world)
    member_id, folded_id = str(member.id), str(folded.id)
    folded.decision = {**(folded.decision or {}), CLOSED_AT_SOURCE: NOW.isoformat()}
    await world.session.commit()
    await _split(world)
    assert await world.issues() == {member_id: True, folded_id: False}


async def test_a_closed_case_is_never_split(world: World) -> None:
    member, _folded = await _stored_fold(world)
    member_id = str(member.id)
    world.case.state = "resolved"
    await world.session.commit()
    assert (await _split(world))["cases_split"] == 0
    assert await world.issues() == {member_id: True}
