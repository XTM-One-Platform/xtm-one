# SPDX-License-Identifier: Apache-2.0
"""A source's own record id is never a device id, on PostgreSQL (#7442).

A row-by-row sync stores what a rebuild stores in any order, an older store is rebuilt once, what a person set on
either asset follows the join, and the computer is live when one of its sources sees it.
"""

from __future__ import annotations

import random
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetIdentifier,
    OrganizationAssetRecord,
    OrganizationPrimaryAssetLink,
)
from app.services.ctem.assets import case_assets, computers, live_devices, settled_devices
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.inventory import asset_owners as owners
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.test_asset_identity_replaced_edr_record_6627_postgres import (
    NOW,
    _asset_of,
    _organization,
    _owner,
    _row,
    _stored,
    _sync,
)

pytestmark = pytest.mark.integration

OWN = "11111111-aaaa-4000-8000-000000000001"
OTHER = "11111111-aaaa-4000-8000-000000000002"
REAL = "22222222-bbbb-4000-8000-000000000001"
REAL2 = "22222222-bbbb-4000-8000-000000000002"
NAME = "MacBook-Pro"

INTUNE = _row("intune", OWN, NAME, 0.2, device_id="", own_record_id=OWN)
DEFENDER = _row("defender", "d-1", NAME, 0.1, device_id=REAL)
COPY = _row("opencrq", "q-1", NAME, 1, device_id=OWN)
SECOND = _row("defender", "d-2", NAME, 0.1, device_id=REAL2)


async def _as_an_older_release(session: AsyncSession, org: uuid.UUID, rows: list[dict[str, Any]]) -> None:
    """Store *rows* as the release before #7442 did: the own id is a device id, so each record is its own asset."""
    named = [{**r, "name": f"n-{n}", "device_id": "", "own_record_id": ""} for n, r in enumerate(rows)]
    await _sync(session, org, named)
    for row in rows:
        old = {k: v for k, v in row.items() if k != "own_record_id"}
        if row.get("own_record_id"):
            old["device_id"] = row["own_record_id"]
        for table in ("organization_asset_records", "organization_asset_sources"):
            await session.execute(
                text(
                    f"UPDATE {table} SET fields = fields || jsonb_build_object("  # noqa: S608
                    "'name', CAST(:name AS text), 'device_id', CAST(:device AS text)) WHERE external_id = :ref"
                ),
                {"name": old["name"], "device": old["device_id"], "ref": old["external_id"]},
            )
        record_id = (
            await session.execute(
                select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.external_id == old["external_id"])
            )
        ).scalar_one()
        await session.execute(
            update(OrganizationAssetRecord).where(OrganizationAssetRecord.id == record_id).values(name=old["name"])
        )
        await session.execute(
            update(OrganizationAssetIdentifier)
            .where(OrganizationAssetIdentifier.record_id == record_id, OrganizationAssetIdentifier.kind == "hostname")
            .values(value=NAME.lower())
        )
        session.add(
            OrganizationAssetIdentifier(
                organization_id=org, record_id=record_id, kind="device_id", value=old["device_id"]
            )
        )
    await session.commit()
    session.expire_all()


async def _device_keys(session: AsyncSession, kind: str) -> set[str]:
    query = select(OrganizationAssetIdentifier.value).where(OrganizationAssetIdentifier.kind == kind)
    return set((await session.execute(query)).scalars())


async def test_a_sync_row_by_row_stores_what_a_rebuild_stores_in_any_order() -> None:
    other = [
        _row("intune", OTHER, "MacBook-Air", 0.1, device_id="", own_record_id=OTHER),
        _row("defender", "d-8", "MacBook-Air", 0.1, device_id=f"{REAL}8"),
        _row("defender", "d-9", "MacBook-Air", 0.1, device_id=f"{REAL}9"),
    ]
    rows = [INTUNE, DEFENDER, COPY, *other]
    shuffled = random.Random(7442)  # noqa: S311 - a fixed seed, for the order of the records
    for _ in range(5):
        shuffled.shuffle(rows)
        async with _organization() as (sessions, org), sessions() as session:
            await _sync(session, org, rows)
            incremental = await _stored(session)
            assert sorted(map(sorted, incremental.values())) == [[OWN, "d-1", "q-1"], [OTHER], ["d-8"], ["d-9"]]
            assert not {OWN, OTHER} & await _device_keys(session, "device_id")
            assert not await store.needs_upgrade_rebuild(session, org)
            await records.rebuild_from_records(session, org)
            await session.commit()
            assert await _stored(session) == incremental


@pytest.mark.parametrize("rows", [[INTUNE, DEFENDER, COPY], [INTUNE, DEFENDER, SECOND, COPY]])
async def test_an_older_store_is_rebuilt_once(rows: list[dict[str, Any]]) -> None:
    """The second store keeps its pairs apart: two devices have the name. The probe is false after it too."""
    async with _organization() as (sessions, org), sessions() as session:
        await _as_an_older_release(session, org, rows)
        assert len(await _stored(session)) == len(rows)
        assert await store.has_own_id_as_device_id(session, org)
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        joined = {OWN, "q-1"} if len(rows) == 4 else {OWN, "d-1", "q-1"}
        assert joined in (await _stored(session)).values()
        assert not await store.needs_upgrade_rebuild(session, org)
        assert await _device_keys(session, "own_record_id") == {OWN}
        # The next sync writes what the connector answers now: nothing moves.
        before = await _stored(session)
        await _sync(session, org, rows)
        assert await _stored(session) == before and not await store.needs_upgrade_rebuild(session, org)


async def test_a_split_wins_over_the_rebuild_and_asks_for_no_other() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _as_an_older_release(session, org, [INTUNE, DEFENDER])
        refs = [{"source": "intune", "external_id": OWN}, {"source": "defender", "external_id": "d-1"}]
        await store.record_decision(session, org, kind="split", records=refs)
        await session.commit()
        await records.rebuild_from_records(session, org)
        await session.commit()
        assert len(await _stored(session)) == 2 and not await store.needs_upgrade_rebuild(session, org)


async def test_a_second_device_of_the_name_parts_the_pair_and_its_end_joins_it_again() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [INTUNE, DEFENDER])
        assert len(await _stored(session)) == 1
        await _sync(session, org, [SECOND])
        assert len(await _stored(session)) == 3
        hints = (await session.execute(select(OrganizationAsset.possible_matches))).scalars().all()
        assert all(len({h["with"] for h in found}) == 2 for found in hints)
        gone = (
            await session.execute(
                select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.external_id == "d-2")
            )
        ).scalar_one()
        await records.delete_records(session, org, [gone], origin="sync:s", actor="sync")
        await session.commit()
        assert list((await _stored(session)).values()) == [{OWN, "d-1"}]


async def test_a_copy_whose_record_is_gone_is_a_device_id_again() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [COPY, INTUNE])
        assert await _device_keys(session, "device_id") == set()
        record_id = (
            await session.execute(select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.external_id == OWN))
        ).scalar_one()
        await records.delete_records(session, org, [record_id], origin="sync:s", actor="sync")
        await session.commit()
        assert await _device_keys(session, "device_id") == {OWN} and not await _device_keys(session, "own_record_id")
        assert not await store.needs_upgrade_rebuild(session, org)


@pytest.mark.parametrize("owned", [OWN, "d-1"])
async def test_what_a_person_set_on_either_asset_follows_the_join(owned: str) -> None:
    person = uuid.uuid4()
    async with _organization() as (sessions, org), sessions() as session:
        await _as_an_older_release(session, org, [INTUNE, DEFENDER])
        ref = (await session.execute(
            select(OrganizationAssetRecord).where(OrganizationAssetRecord.external_id == owned)
        )).scalar_one()  # fmt: skip
        await records.update_record(
            session, org, ref.id, {"criticality": "high", "tags": ["vip"]}, origin="api", actor="sam"
        )
        # The write above matched the record again: part the two as the older release kept them.
        await _part(session, org)
        key = (await _asset_of(session, owned))[1]
        await owners.set_owner(session, org, "asset", key, owners.OwnerRef(user_id=person), actor="sam")
        await session.commit()

        await records.rebuild_from_records(session, org)
        await session.commit()
        joined, key = await _asset_of(session, owned)
        assert len(await _stored(session)) == 1 and await _owner(session, key) == person
        asset = await store.get_asset(session, org, joined)
        assert asset is not None and asset["fields"]["criticality"]["value"] == "high"
        assert "vip" in str(asset["fields"]["tags"])


async def test_groups_links_and_accepted_devices_follow_the_join() -> None:
    """Memberships and primary asset links sit on the records; an accepted risk names the device, read again."""
    async with _organization() as (sessions, org), sessions() as session:
        await _as_an_older_release(session, org, [INTUNE, DEFENDER])
        for source, member in (("intune", OWN), ("defender", "d-1")):
            session.add(
                OrganizationAssetGroup(
                    id=uuid.uuid4(),
                    organization_id=org,
                    source=source,
                    external_id=f"g-{source}",
                    name=f"Of {source}",
                    name_key=f"of {source}",
                    fields={},
                )
            )
            await session.flush()
            members = {f"g-{source}": [member]}
            await records.sync_group_members(session, org, source, members, member_source=source)
        await records.set_primary_asset_links(session, org, "Billing", ["n-0", "n-1"])
        await session.commit()

        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        joined, _key = await _asset_of(session, OWN)
        assert (await _asset_of(session, "d-1"))[0] == joined
        groups = await store.asset_groups(session, org, joined)
        assert {g["name"] for g in groups} == {"Of intune", "Of defender"}
        linked = select(OrganizationAssetRecord.asset_id).join(
            OrganizationPrimaryAssetLink, OrganizationPrimaryAssetLink.record_id == OrganizationAssetRecord.id
        )
        assert set((await session.execute(linked)).scalars()) == {joined}
        named = settled_devices.Devices((NAME.lower(),))
        covered = await settled_devices.devices_covered(session, org, named, [[named]])
        assert covered == {NAME.lower(): (0,)}
        rows: list[dict[str, Any]] = [{"name": NAME}]
        await case_assets.resolve_named_rows(session, org, rows)
        assert rows[0].get("asset_id") == str(joined)


async def _computers(session: AsyncSession, org: uuid.UUID) -> dict[str, computers.Computer]:
    """The computer of each record, by its external id."""
    found = await session.execute(select(OrganizationAssetRecord.external_id, OrganizationAssetRecord.id))
    ids = {external_id: record_id for external_id, record_id in found.all()}
    read = await computers.computers_of(session, org, ids.values())
    return {external_id: read[record_id] for external_id, record_id in ids.items()}


async def test_the_cases_of_one_mac_are_about_one_computer_after_the_rebuild() -> None:
    """#7440 opens one case per computer and folds the others: both records of the Mac name the same one."""
    async with _organization() as (sessions, org), sessions() as session:
        await _as_an_older_release(session, org, [INTUNE, DEFENDER])
        before = await _computers(session, org)
        assert before[OWN].lock_keys != before["d-1"].lock_keys
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        after = await _computers(session, org)
        assert after[OWN].lock_keys == after["d-1"].lock_keys and len(after[OWN].records) == 2


async def test_macs_of_one_name_behind_one_dock_are_not_one_computer() -> None:
    """Intune's id no longer says they differ, and the address of the dock does not say they are one."""
    mac = ["a4:83:e7:00:00:01"]
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [{**row, "mac": mac} for row in (INTUNE, DEFENDER, SECOND)])
        assert len(await _stored(session)) == 3
        read = await _computers(session, org)
        assert all(len(computer.records) == 1 for computer in read.values())


async def _part(session: AsyncSession, org: uuid.UUID) -> None:
    """The two records on two assets, by a split that is then forgotten without a new match."""
    refs = [{"source": "intune", "external_id": OWN}, {"source": "defender", "external_id": "d-1"}]
    await store.record_decision(session, org, kind="split", records=refs)
    await records.rebuild_from_records(session, org)
    await session.execute(text("DELETE FROM organization_asset_decisions"))
    await session.commit()
    session.expire_all()
    assert len(await _stored(session)) == 2


async def test_a_member_named_by_its_entra_id_joins_through_the_asset_and_the_others_are_counted() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [INTUNE, DEFENDER, _row("intune", "i-3", "pc-3", 1, device_id=f"{REAL}3")])
        group = OrganizationAssetGroup(
            id=uuid.uuid4(), organization_id=org, source="intune", external_id="g-1", name="Macs", name_key="macs",
            fields={},
        )  # fmt: skip
        session.add(group)
        await session.flush()
        members = {"g-1": ["i-3", REAL, REAL2]}
        done = await records.sync_group_members(session, org, "intune", members, member_source="intune")
        await session.commit()
        assert (done.added, done.unresolved, done.groups) == (2, 1, 1)
        held = {record.external_id for record, _by in await records.group_members(session, org, group.id)}
        assert held == {"i-3", OWN}
        await session.refresh(group)
        assert group.unresolved_members == 1 and group.members_synced_at is not None


@pytest.mark.parametrize("silent", [OWN, "d-1", "q-1"])
async def test_a_mac_one_source_sees_is_live_for_the_others(silent: str) -> None:
    async with _organization() as (sessions, org), sessions() as session:
        rows = [INTUNE, DEFENDER, COPY]
        old = (NOW - timedelta(days=60)).isoformat()
        await _sync(session, org, [{**r, "last_seen": old} if r["external_id"] == silent else r for r in rows])
        page = await staleness._read_page(session, org, None, 50)
        for row in page:
            row.sync_id = ""
        live = await live_devices.live_devices(session, org, page, since=NOW - timedelta(days=14))
        found, counts = staleness.findings(page, [], now=NOW, stale_days=14, live=live)
        assert found == [] and counts["superseded_by_live_record"] == 1
        # Silent everywhere: stale.
        late = NOW + timedelta(days=60)
        live = await live_devices.live_devices(session, org, page, since=late - timedelta(days=14))
        stale, _counts = staleness.findings(page, [], now=late, stale_days=14, live=live)
        assert len(stale) == 3
