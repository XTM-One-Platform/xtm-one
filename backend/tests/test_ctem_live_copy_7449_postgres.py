# SPDX-License-Identifier: Apache-2.0

"""#7449 on PostgreSQL: a leftover copy of a live computer's record, kept on another asset, is no silent computer.

Intune answers its own record id as the device id and another source lists several copies of that record.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event, select, update

from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSource
from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
from app.services.ctem.assets import computers, live_devices, old_reading
from app.services.ctem.cases import case_unaffected_close, stale_signal_rescope
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_case_opening_postgres import _quiet  # noqa: F401 - a fixture
from tests.test_ctem_one_computer_one_case_7440_postgres import (
    DAY,
    HYPHENS,
    MAC,
    NOW,
    World,
    _gate,  # noqa: F401 - a fixture
    _row,
    _world,
)

pytestmark = pytest.mark.integration

OWN = "11111111-aaaa-4000-8000-000000000001"
OTHER = "11111111-aaaa-4000-8000-000000000002"
INTUNE = _row("intune", OWN, HYPHENS, device_id=OWN, serial="SER-1", mac=[MAC])
LEFTOVER = _row("opencrq", "q-1", HYPHENS, device_id=OWN, mac=["0a:21:bb:a1:a8:9d"])
CURRENT = _row("opencrq", "q-2", HYPHENS, device_id=OWN, mac=[MAC])
ROWS = [INTUNE, LEFTOVER, CURRENT]
SINCE = NOW - 14 * DAY


async def _computers(world: World) -> dict[str, set[str]]:
    """Per record, the records of its computer, by their external ids."""
    async with world.sessions() as session:
        found = await session.execute(select(OrganizationAssetRecord.id, OrganizationAssetRecord.external_id))
        names = {record_id: external_id for record_id, external_id in found.all()}
        read = await computers.computers_of(session, world.org, names)
        return {names[rid]: {names[held] for held in computer.records} for rid, computer in read.items()}


async def _twins(world: World, model: Any = OrganizationAssetRecord) -> dict[str, str]:
    """Per record of *model* whose device is live under another one, that one, by their external ids."""
    async with world.sessions() as session:
        rows = list((await session.execute(select(model))).scalars())
        found = await session.execute(select(OrganizationAssetRecord.id, OrganizationAssetRecord.external_id))
        names = {record_id: external_id for record_id, external_id in found.all()}
        live = await live_devices.live_devices(session, world.org, rows, since=SINCE)
        twins = {row.external_id: live_devices.live_twin(row, live, SINCE) for row in rows}
        return {name: names[twin.id] for name, twin in twins.items() if twin is not None}


async def _apart(world: World) -> dict[str, uuid.UUID]:
    """The asset of each record: the leftover copy is alone on its own, whichever copy that is."""
    assets = await world.assets()
    assert assets["q-1"] != assets["q-2"], assets
    return assets


async def _leftover(world: World) -> tuple[str, str]:
    """The copy the inventory keeps on another asset than the Intune record, then the other copy."""
    assets = await _apart(world)
    alone, joined = ("q-1", "q-2") if assets["q-2"] == assets[OWN] else ("q-2", "q-1")
    assert assets[alone] != assets[OWN]
    return alone, joined


async def test_a_leftover_copy_of_a_live_computer_opens_nothing() -> None:
    async with _world(ROWS) as world:
        _alone_copy, joined = await _leftover(world)
        await world.seen(NOW, OWN, joined)
        await world.evaluate()
        assert not await world.cases() and not await world.signals()


async def test_a_computer_only_another_source_sees_is_live_for_its_leftover_copy() -> None:
    """The live record holds no copy of the id: the asset it is on does."""
    async with _world([*ROWS, _row("defender", "d-1", HYPHENS, serial="SER-1")]) as world:
        alone, _joined = await _leftover(world)
        assets = await world.assets()
        assert assets["d-1"] == assets[OWN]
        await world.seen(NOW, "d-1")
        await world.evaluate()
        assert not await world.cases()
        assert (await _twins(world))[alone] == "d-1"


async def test_the_copies_of_one_silent_computer_are_one_case() -> None:
    async with _world(ROWS) as world:
        await _leftover(world)
        await world.evaluate()
        (case,) = await world.cases()
        assert {s.case_id for s in (await world.signals()).values()} == {case.id}


async def test_a_signal_on_a_leftover_copy_is_withdrawn_once_the_computer_is_live() -> None:
    async with _world(ROWS) as world:
        await world.evaluate()
        async with world.sessions() as session:
            await session.execute(update(CtemSignal).values(case_id=None, state="watchlist"))
            await session.commit()
        await world.seen(NOW, OWN)
        async with world.sessions() as session:
            done = await stale_signal_rescope.rescope_signals(session, organization_id=world.org, now=NOW)
        assert "'superseded_by_live_record': 2" in str(done), done


async def test_two_records_of_one_name_are_two_computers() -> None:
    rows = [_row("intune", OWN, HYPHENS, device_id=OWN), _row("intune", OTHER, HYPHENS, device_id=OTHER)]
    async with _world(rows) as world:
        await world.evaluate()
        assert len(await world.cases()) == 2
        await world.seen(NOW, OWN)
        assert OTHER not in await _twins(world)


async def test_an_administrators_split_wins() -> None:
    async with _world(ROWS) as world:
        alone, joined = await _leftover(world)
        copy = {"source": "opencrq", "external_id": alone}
        async with world.sessions() as session:
            for ref in ({"source": "intune", "external_id": OWN}, {"source": "opencrq", "external_id": joined}):
                await asset_store.record_decision(session, world.org, kind="split", records=[ref, copy])
            await session.commit()
        await world.seen(NOW, OWN, joined)
        assert (await _computers(world))[alone] == {alone}
        assert alone not in await _twins(world)
        await world.evaluate()
        assert len(await world.cases()) == 1


@pytest.mark.parametrize("order", [None, ("device_id", "serial", "mac", "hostname")])
async def test_a_copy_put_on_another_computer_joins_nothing(
    monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...] | None
) -> None:
    """Its serial number says so whatever the key order, and the true copies are not live on that computer either."""
    async with _world(ROWS) as world:
        async with world.sessions() as session:
            wrong = _row("cmdb", "c-1", "lapt-1", serial="SER-2")
            await records.upsert_records(session, world.org, [wrong], origin="sync:s", actor="sync")
            query = select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.external_id == "c-1")
            record_id = (await session.execute(query)).scalar_one()
            session.add(
                OrganizationAssetIdentifier(
                    organization_id=world.org, record_id=record_id, kind="own_record_id", value=OWN
                )
            )
            await session.commit()
        if order:

            async def reordered(*_a: Any, **_k: Any) -> tuple[str, ...]:
                return order or ()

            monkeypatch.setattr(computers, "_key_order", reordered)
        await world.seen(NOW, "c-1")
        found = await _computers(world)
        assert found["c-1"] == {"c-1"}
        assert found["q-1"] == found["q-2"] == found[OWN] == {OWN, "q-1", "q-2"}
        assert not {OWN, "q-1", "q-2"} & (await _twins(world)).keys(), "live on a wrong twin"


async def test_the_readers_of_the_sources_of_an_asset_see_the_live_record() -> None:
    """The checks of a patch case read the canonical source rows, which have ids of their own."""
    async with _world(ROWS) as world:
        alone, _joined = await _leftover(world)
        copy = (await world.assets())[alone]
        await world.seen(NOW, OWN)
        assert (await _twins(world, OrganizationAssetSource))[alone] == OWN
        for since, expected in ((SINCE, {str(copy)}), (NOW + 60 * DAY, set())):
            async with world.sessions() as session:
                live = await case_unaffected_close._live_assets(session, world.org, [str(copy)], since=since)
                _contacts, kept = await old_reading._contacts(session, world.org, [copy], since=since)
            assert live == kept == expected


async def test_many_leftover_copies_open_nothing_and_cost_the_same_reads() -> None:
    copies = [_row("opencrq", f"q-{n}", HYPHENS, device_id=OWN, mac=[f"0a:21:bb:a1:a8:{n:02x}"]) for n in range(3, 27)]
    reads: list[int] = []
    for rows in ([*ROWS, *copies[:1]], [*ROWS, *copies]):
        async with _world(rows) as world:
            await world.seen(NOW, OWN)
            async with world.sessions() as session:
                page = list((await session.execute(select(OrganizationAssetRecord))).scalars())
                sent: list[str] = []

                def count(*args: Any, sent: list[str] = sent) -> None:
                    sent.append(args[2])

                event.listen((await session.connection()).sync_connection, "before_cursor_execute", count)
                live = await live_devices.live_devices(session, world.org, page, since=SINCE)
                reads.append(len(sent))
            silent = [r for r in page if r.external_id != OWN]
            assert all(live_devices.live_twin(r, live, SINCE) is not None for r in silent)
            await world.evaluate()
            assert not await world.cases()
    assert reads[0] == reads[1]
