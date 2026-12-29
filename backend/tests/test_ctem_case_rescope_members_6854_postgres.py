# SPDX-License-Identifier: Apache-2.0

"""#6854 on PostgreSQL: a device whose coverage gap ended leaves its case, and a finding is one device.

The inventory, the re-scope, the possible matches, the administrator's split, the title and the case page are the
real ones.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from fastapi import Response
from sqlalchemy import select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import ctem_cases as api
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.models.user import User
from app.services.ctem.assets import asset_keys
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.assets import case_signal_devices as ctem_case_signal_devices
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run, coverage_cases
from app.services.ctem.cases import sensor_coverage as coverage
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_case_host_join_6596_postgres import _alone  # noqa: F401 - a fixture
from tests.test_ctem_coverage_title_devices_6682_postgres import EDR, MERGED_AWAY, NOW, World, _case, _signal, _world

pytestmark = pytest.mark.integration

LAPTOPS = {n: (f"laptop-{n}", f"laptop-{n}") for n in ("a", "b", "c")}


async def _sensor(world: World, key: str, *, hours: int = 1) -> None:
    """An EDR record of the device, that reported *hours* ago."""
    async with world.sessions() as session:
        session.add(
            OrganizationAssetRecord(
                organization_id=world.org,
                source="defender",
                external_id=f"edr-{key}",
                asset_id=uuid.UUID(world.assets[key]),
                name=LAPTOPS[key][0],
                name_key=LAPTOPS[key][0],
                last_seen_at=NOW - timedelta(hours=hours),
            )
        )
        await session.commit()


async def _rescope(world: World, **options: Any) -> dict[str, Any]:
    async with world.sessions() as session:
        out = await case_rescope_run.rescope(
            session, organization_id=world.org, trigger_paths=["blind_spot"], now=NOW, **{"dry_run": False, **options}
        )
        await session.commit()
        return out


async def test_a_mixed_case_left_with_one_cause_says_it_and_counts_what_is_left() -> None:
    async with _world("Restore coverage on 3 devices", LAPTOPS) as world:
        async with world.sessions() as session:
            await session.execute(update(OrganizationAssetRecord).values(last_seen_at=NOW - timedelta(hours=1)))
            await session.commit()
        await _sensor(world, "a")
        back = await world.join("laptop-a", "sensor_silent", asset=world.assets["a"])
        left = {await world.join(f"laptop-{n}", "no_sensor", asset=world.assets[n]) for n in ("b", "c")}

        planned = await _rescope(world, dry_run=True)
        assert planned["would_close_members"] == 1 and await world.open_members() == {back, *left}
        done = await _rescope(world)
        assert done["members_closed"] == 1 and done["closed"] == 0

        assert await world.open_members() == left
        assert await world.title() == f"{EDR} 2 devices"
        (closed,) = await world.events("issue_closed")
        assert closed.issue == f"signal:{back}" and world.assets["a"] in str(closed.evidence)
        assert (await world.stored()).state == "new"
        async with world.sessions() as session:
            signal = await session.get(CtemSignal, uuid.UUID(back))
            assert signal is not None and ":rescoped:" in signal.dedupe_key
            assert str(signal.decision["reason"]).startswith(rescope.CASE_STAYS_OPEN)
        # Nothing more to write.
        assert (await _rescope(world))["members_closed"] == 0
        assert len(await world.events("issue_closed")) == len(await world.events("title")) == 1


# ── findings raised on inventory records ───────────────────────────────


def _row(source: str, external_id: str, name: str, *, days: int = 0, **keys: Any) -> dict[str, Any]:
    seen = (NOW - timedelta(days=days, hours=1)).isoformat()
    return {"source": source, "external_id": external_id, "name": name, "category": "host", "last_seen": seen, **keys}


#: One computer two sources spell two ways, kept apart by the inventory: the EDR knows only the second record.
SPELLED = [
    _row("intune", "i-1", "Jasons-MacBook-Air", serial="SER-1"),
    _row("intune", "i-2", "Jason’s MacBook Air", serial="SER-2", device_id="aad-2"),
    _row("defender", "d-1", "Jason’s MacBook Air", device_id="aad-2"),
]
MAC = "f8:fe:5e:42:33:80"


def _pair(*, sensor_days: int = 0) -> list[dict[str, Any]]:
    """The laptop of #6616: ``a-2`` has no EDR sensor, its possible match ``d-new`` reported *sensor_days* ago; and
    ``i-9``, another laptop with none."""
    return [
        _row("defender", "d-new", "lapt-new", device_id="aad-new", days=sensor_days),
        _row("intune", "i-1new", "lapt-new", device_id="aad-new", serial="SER-1", mac=[MAC]),
        _row("defender", "d-old", "lapt-old", device_id="aad-old", days=90),
        _row("intune", "i-2old", "lapt-old", device_id="aad-old", serial="SER-1", mac=[MAC], ip=["10.0.0.5"]),
        _row("openaev", "a-1", "lapt-old", mac=[MAC]),
        _row("openaev", "a-2", "lapt-new", mac=[MAC], ip=["10.0.0.5"]),
        _row("intune", "i-9", "laptop-9", serial="SER-9", ip=["10.0.0.9"]),
    ]


async def _raise_pair(world: World) -> tuple[str, str]:
    """The ``merge_candidate`` of ``a-2`` and the ``no_sensor`` of ``i-9``, two members of the case."""
    own, matched = world.assets["a-2"], world.assets["d-new"]
    assert own != matched
    pair = await _raise_on(world, "a-2", "merge_candidate", own_asset_id=own, matched_asset_id=matched)
    return pair, await _raise_on(world, "i-9", "no_sensor")


@asynccontextmanager
async def _estate(rows: list[dict[str, Any]], key: str = "no_sensor") -> AsyncIterator[World]:
    """An inventory synced from *rows*, and an open coverage case with no member yet."""
    async with scratch_database("ctemendedmembers6854", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
            admin = User(
                id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin"
            )
            session.add_all([org, admin])
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
            case = _case(org.id, "Restore coverage on 9 devices", f"restore_coverage:cause/xtm_one/{key}")
            session.add(case)
            await session.flush()
            world = World(db.sessions, org.id, admin.id, case.id)
            await records.upsert_records(session, org.id, rows, origin="sync:s", actor="sync")
            await session.commit()
        await _read_assets(world)
        yield world


async def _read_assets(world: World) -> None:
    async with world.sessions() as session:
        rows = await session.execute(select(OrganizationAssetRecord.external_id, OrganizationAssetRecord.asset_id))
        world.assets = {external_id: str(asset_id) for external_id, asset_id in rows.all()}


async def _raise_on(world: World, external_id: str, cause: str, *also: str, **evidence: Any) -> str:
    """A finding of the coverage pass on the record *external_id*, whose gate decision also matched the names *also*."""
    async with world.sessions() as session:
        query = select(OrganizationAssetRecord).where(OrganizationAssetRecord.external_id == external_id)
        record = (await session.execute(query)).scalar_one()
        signal = _signal(world.org, record.name, cause, asset=str(record.asset_id))
        signal.evidence = {
            **(signal.evidence or {}),
            "record_id": str(record.id),
            "source": record.source,
            "external_id": external_id,
            **evidence,
        }
        signal.decision = {**(signal.decision or {}), "reconcile": {"assets": [record.name, *also]}}
        signal.case_id = world.case
        session.add(signal)
        session.add(CtemCaseIssue(case_id=world.case, source="signal", external_id=str(signal.id), open=True))
        await session.commit()
        return str(signal.id)


async def _settled_page(world: World) -> dict[str, Any]:
    """The case page once the title followed the devices, both giving one count."""
    async with world.sessions() as session:
        await coverage_cases.settle_coverage_case(session, await _load(session, world), now=NOW)
        await session.commit()
        user = await session.get(User, world.admin)
        page: dict[str, Any] = await api.get_ctem_case(world.case, Response(), session, user)
    assert int(str(page["title"]).rsplit(" on ", 1)[1].split()[0]) == page["asset_count"]
    assert page["asset_count"] == page["asset_table"]["total"]
    return page


async def _load(session: Any, world: World) -> CtemCase:
    case: CtemCase | None = await session.get(CtemCase, world.case)
    assert case is not None
    return case


async def test_one_finding_that_matched_two_spellings_is_one_device_found_by_both() -> None:
    async with _estate(SPELLED, "merge_candidate") as world:
        assert world.assets["i-1"] != world.assets["d-1"]
        await _raise_on(world, "i-1", "merge_candidate", "Jason’s MacBook Air")
        page = await _settled_page(world)
        (row,) = page["asset_table"]["rows"]
        assert row["asset_id"] == world.assets["i-1"] and not row.get("ambiguous")
        (issue,) = page["issues"]
        listed = {*issue["assets"], *(n for names in issue.get("asset_aliases", {}).values() for n in names)}
        assert {asset_keys.asset_key(n) for n in listed} == {
            asset_keys.asset_key(n) for n in ("Jasons-MacBook-Air", "Jason’s MacBook Air")
        }


async def test_a_no_sensor_gap_ends_once_the_match_spelled_another_way_reports() -> None:
    """#6395: the possible match is named with blanks and an apostrophe, the device with hyphens."""
    async with _estate([*SPELLED, _row("intune", "i-9", "laptop-9", serial="SER-9")]) as world:
        assert world.assets["i-1"] != world.assets["d-1"]
        ended, left = await _raise_on(world, "i-1", "no_sensor"), await _raise_on(world, "i-9", "no_sensor")
        assert (await _rescope(world))["members_closed"] == 1
        assert await world.open_members() == {left}
        (closed,) = await world.events("issue_closed")
        assert closed.issue == f"signal:{ended}" and closed.reason == "no longer holds: sensor_on_possible_match"


SAME_NAME = [_row("intune", f"i-{n}", "MacBook-Pro", serial=f"SER-{n}") for n in (1, 2)]


async def test_two_findings_on_two_assets_of_one_name_are_two_rows() -> None:
    async with _estate(SAME_NAME) as world:
        for n in (1, 2):
            await _raise_on(world, f"i-{n}", "no_sensor")
        page = await _settled_page(world)
        assert {r["asset_id"] for r in page["asset_table"]["rows"]} == {world.assets["i-1"], world.assets["i-2"]}
        assert not any(r.get("ambiguous") for r in page["asset_table"]["rows"])


async def test_an_ambiguous_name_resolves_by_the_record_and_stays_ambiguous_without_one() -> None:
    async with _estate(SAME_NAME) as world:
        await _raise_on(world, "i-2", "no_sensor")

        async def row(session: Any) -> dict[str, Any]:
            out = {"name": "MacBook-Pro", "provenance": "issue"}
            device_ids = await ctem_case_assets.case_device_ids(session, world.case)
            await ctem_case_assets.resolve_named_rows(session, world.org, [out], device_ids)
            return out

        async with world.sessions() as session:
            assert (await row(session))["asset_id"] == world.assets["i-2"]
            # A second finding of the case on the other asset of that name: never a guess.
        await _raise_on(world, "i-1", "no_sensor")
        async with world.sessions() as session:
            both = await row(session)
            assert both.get("asset_id") is None and both["ambiguous"] is True


async def test_a_record_deleted_and_synced_again_is_found_by_its_source_never_by_another() -> None:
    async with _estate(SAME_NAME) as world, world.sessions() as session:

        async def asset(source: str, external_id: str) -> str | None:
            evidence = {"record_id": str(uuid.uuid4()), "source": source, "external_id": external_id}
            ref = ctem_case_signal_devices.record_ref("xtm_one", evidence)
            found = await ctem_case_signal_devices.assets_by_device(session, world.org, [ref])
            return found[ref].id if ref in found else None

        assert await asset("intune", "i-1") == world.assets["i-1"]
        assert await asset("defender", "i-1") is None
        assert await asset("intune", "gone") is None


async def test_a_pair_an_administrator_split_leaves_the_case_and_raises_its_own_gap() -> None:
    async with _estate(_pair()) as world:
        pair, other = await _raise_pair(world)
        # Not split: the possible match still reports, the finding holds.
        assert (await _rescope(world))["members_closed"] == 0

        async with world.sessions() as session:
            refs = [{"source": s, "external_id": e} for s, e in (("openaev", "a-2"), ("defender", "d-new"))]
            await store.record_decision(session, world.org, kind="split", records=refs)
            await session.commit()
        assert (await _rescope(world))["members_closed"] == 1
        assert await world.open_members() == {other}
        (closed,) = await world.events("issue_closed")
        assert closed.issue == f"signal:{pair}" and closed.reason == "no longer holds: pair_split"

        await _read_assets(world)
        async with world.sessions() as session:
            devices = await coverage._read_devices(session, world.org, None, 50)
            seen = await coverage._sensor_seen(session, world.org, devices)
            matches = await coverage.match_sensors(session, world.org, coverage._unsensored(devices, seen))
        found = coverage.findings(devices, seen, now=NOW, stale_days=14, matches=matches)
        assert (world.assets["a-2"], "no_sensor") in {(str(r.asset_id), detail) for r, detail, _e in found}


async def test_a_pair_not_split_whose_match_went_silent_stays_open() -> None:
    async with _estate(_pair(sensor_days=60)) as world:
        members = set(await _raise_pair(world))
        assert (await _rescope(world))["members_closed"] == 0 and await world.open_members() == members


async def test_a_finding_with_no_record_is_named_as_before() -> None:
    async with _estate(SAME_NAME) as world:
        await world.join("MacBook-Pro", asset=MERGED_AWAY)
        page = await _settled_page(world)
        (row,) = page["asset_table"]["rows"]
        assert row["asset_id"] is None and row["ambiguous"] is True
