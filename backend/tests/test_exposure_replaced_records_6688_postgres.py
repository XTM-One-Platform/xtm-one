# SPDX-License-Identifier: Apache-2.0

"""#6688 on PostgreSQL: Defender reads of a computer enrolled again under a new record.

The old record keeps its findings and is silent for ever; the inventory joined both in one asset (#6627). Each read
goes through ``record_findings`` as the daily sync does, the close through ``close_unaffected_patch_cases``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.exposure_finding_holds import DeviceActivity
from app.services.inventory.asset_store import REPLACED
from tests.test_ctem_silent_device_6632_postgres import DAY, KEY, World, _activity, _record, world

__all__ = ["world"]
pytestmark = pytest.mark.integration

OLD, NEW = "m1", "m2"
#: The old record's last contact, the last read that listed its finding, and the read of the tests.
CONTACT = datetime.now(UTC).replace(microsecond=0) - timedelta(days=42)
LISTED = CONTACT + 36 * DAY
TODAY = LISTED + DAY
OTHER = _record(7, NEW)
FIX = {"macOS": "26.7.3"}


async def _computer(world: World, version: str = "26.6.2", *, new_contact: datetime | None = None) -> uuid.UUID:
    """The computer's asset: its replaced record and the one it reports under, which runs *version*."""
    contact = new_contact or CONTACT + DAY
    asset = OrganizationAsset(
        organization_id=world.org,
        canonical_key=uuid.uuid4().hex,
        name="mac-m1",
        name_key="mac-m1",
        fields={
            "os_family": {"value": "macOS", "source": "defender", "external_id": NEW},
            "os_version": {"value": version, "source": "defender", "external_id": NEW},
        },
    )
    world.session.add(asset)
    await world.session.flush()
    for external_id, at, fields in ((OLD, CONTACT, {REPLACED: True}), (NEW, contact, {})):
        world.session.add(
            OrganizationAssetSource(
                organization_id=world.org,
                asset_id=asset.id,
                source="defender",
                external_id=external_id,
                fields=fields,
                last_seen_at=at,
            )
        )
    await world.session.commit()
    return asset.id


async def _read(world: World, at: datetime, old: list[Any], new: list[Any], contact: datetime | None = None) -> Any:
    """One complete read of both records."""
    world.clock[0] = at
    activity: dict[str, DeviceActivity] = {
        OLD: _activity("Inactive", CONTACT),
        NEW: _activity("Active" if contact else "Inactive", contact or CONTACT + DAY),
    }
    done = await ctem_code_findings.record_findings(
        world.session,
        {OLD: old, NEW: new},
        organization_id=world.org,
        spec=ctem_code_findings.DEFENDER_TVM,
        integration_id="i1",
        activity=activity,
    )
    assert "error" not in done, done
    await world.session.commit()
    world.session.expire_all()
    return done


async def _case(world: World, fixes: dict[str, Any] | None = None) -> CtemCase:
    """The patch case of the old record's finding, listed until :data:`LISTED`."""
    await _read(world, LISTED, [_record()], [])
    case_id = await world.open_case()
    values = {"remediation_kind": "patch", "product_label": "macOS", "fixed_versions": fixes}
    await world.session.execute(update(CtemCase).where(CtemCase.id == case_id).values(**values))
    # The gate names the host of a Defender signal.
    decision = {"reconcile": {"assets": ["mac-m1"]}}
    await world.session.execute(update(CtemSignal).where(CtemSignal.case_id == case_id).values(decision=decision))
    await world.session.commit()
    world.session.expire_all()
    case: CtemCase | None = await world.session.get(CtemCase, case_id)
    assert case is not None
    return case


async def _row(world: World, case: CtemCase) -> dict[str, Any]:
    await world.session.refresh(case)
    rendered = {"issues": [{"assets": ["mac-m1"], "open": True}]}
    affected = await asset_table.affected_for_case(world.session, case, rendered)
    out = (await asset_table.read(world.session, case, affected))["asset_table"]
    assert not out["findings_unread"]
    (row,) = out["rows"]
    return dict(row)


async def _closed(world: World) -> int:
    done = await close.close_unaffected_patch_cases(world.session)
    await world.session.commit()
    world.session.expire_all()
    return done


@pytest.mark.parametrize("listed", [True, False], ids=["old record still listed", "no longer listed"])
async def test_an_upgraded_computer_is_fixed_though_its_new_record_is_silent_too(world: World, listed: bool) -> None:
    await _computer(world, "26.7.3")
    case = await _case(world, FIX)
    done = await _read(world, TODAY, [_record()] if listed else [], [])
    finding = await world.finding()
    assert (finding.state, finding.held_at, finding.silent_since) == ("fixed", None, None)
    assert done["closed"] == 1 and "held" not in done and not await world.member()
    row = await _row(world, case)
    assert (row["state"], row["running_versions"]) == ("fixed", ["macOS 26.7.3"])
    # The finding stored fixed keeps the date the source last listed it (UX round 1 B1 on #6707).
    source = row["sources"][0]
    assert datetime.fromisoformat(source["last_seen"]) == LISTED
    assert (source["settled_by"], source["fixed_at"]) == ("version", None)
    again = await _read(world, TODAY + DAY, [_record()] if listed else [], [])
    assert (again["closed"], again.get("reopened")) == (0, None)
    assert (await world.finding()).state == "fixed" and await world.state() == "resolved"


@pytest.mark.parametrize(
    ("version", "read_at", "state"),
    [
        ("26.6.2", LISTED, "exposed"),
        ("26.6.2", None, "old_reading"),  # #6723: read past the staleness threshold
        ("26.6.2", CONTACT - DAY, "not_proven"),
        ("27.1", None, "not_proven"),
    ],
    ids=[
        "below the fix",
        "below the fix on an old reading",
        "read before the old record went silent",
        "no fix known on its line",
    ],
)
async def test_a_new_record_not_assessed_yet_keeps_the_case_open(
    world: World, version: str, read_at: datetime | None, state: str
) -> None:
    await _computer(world, version, new_contact=read_at)
    case = await _case(world, FIX)
    done = await _read(world, TODAY, [], [], contact=TODAY)
    assert done["held"] == 1 and done["closed"] == 0 and await world.member()
    row = await _row(world, case)
    assert (row["state"], row["sources"][0]["not_assessed"]) == (state, True)
    assert await _closed(world) == 0


@pytest.mark.parametrize(
    ("version", "fixes"),
    [("27.1", {"macOS": "26.7.3"}), ("27.1", {"macOS": ["26.7.3", "27.2.1"]}), ("Tahoe 26.7", FIX)],
    ids=["no fix known on its line", "below the fix of its line", "incomplete version"],
)
async def test_a_version_that_proves_nothing_keeps_the_issue_open(
    world: World, version: str, fixes: dict[str, Any]
) -> None:
    await _computer(world, version)
    await _case(world, fixes)
    await _read(world, TODAY, [_record()], [], contact=TODAY)
    assert (await world.finding()).state == "open" and await world.member()
    assert await _closed(world) == 0


async def test_an_assessed_new_record_settles_with_no_known_fix(world: World) -> None:
    await _computer(world, "27.1")
    case = await _case(world)
    done = await _read(world, TODAY, [_record()], [OTHER], contact=TODAY)
    assert (await world.finding()).state == "fixed" and done["closed"] == 1
    assert (await _row(world, case))["state"] == "fixed"


async def test_a_finding_the_new_record_lists_too_stays_open(world: World) -> None:
    await _computer(world)
    case = await _case(world, FIX)
    await _read(world, TODAY, [_record()], [_record(0, NEW)], contact=TODAY)
    assert (await world.finding()).state == "open" and await world.member()
    assert (await _row(world, case))["state"] == "exposed"
    assert await _closed(world) == 0


async def test_between_two_reads_the_close_pass_asks_the_same_rule(world: World) -> None:
    """The old finding is stored open; the current record was assessed since, with no known fix on the case."""
    asset_id = await _computer(world, "27.1", new_contact=datetime.now(UTC) - timedelta(hours=1))
    case = await _case(world)
    old = await world.finding()
    values = {c.name: getattr(old, c.name) for c in ExposureFinding.__table__.columns if c.name != "id"}
    other = {"asset_key": NEW, "finding_key": OTHER["cve_id"], "external_id": OTHER["external_id"]}
    world.session.add(ExposureFinding(**{**values, **other}))
    await world.session.commit()
    row = await _row(world, case)
    assert (row["state"], row["asset_id"]) == ("fixed", str(asset_id))
    assert (await world.finding()).state == "open"
    assert await _closed(world) == 1
    assert await world.state() == "resolved" and not await world.member()


async def test_the_next_read_settles_a_finding_held_and_an_issue_reopened_before(world: World) -> None:
    """What the build before wrote on an upgraded computer: the finding held, the closed issue open again."""
    await _computer(world, "26.7.3")
    await _case(world, FIX)
    held = {"state": "open", "held_at": LISTED, "silent_since": CONTACT}
    await world.session.execute(update(ExposureFinding).values(**held))
    await world.session.execute(update(CtemCaseIssue).values(open=True))
    await world.session.commit()
    done = await _read(world, TODAY, [], [])
    finding = await world.finding()
    assert (finding.state, finding.held_at, finding.silent_since) == ("fixed", None, None)
    assert done["closed"] == 1 and await world.state() == "resolved"


async def test_a_version_read_before_the_old_record_went_silent_proves_nothing(world: World) -> None:
    await _computer(world, "26.7.3", new_contact=CONTACT - DAY)
    await _case(world, FIX)
    await _read(world, TODAY, [_record()], [])
    assert (await world.finding()).state == "open" and await world.member()


async def test_the_last_seen_is_the_last_contact_of_the_current_record(world: World) -> None:
    contact = CONTACT + 3 * DAY
    await _computer(world, "26.7.3", new_contact=contact)
    case = await _case(world, FIX)
    row = await _row(world, case)
    assert datetime.fromisoformat(row["last_seen"]) == contact and row["last_listed"] is None


async def test_a_record_that_replaced_nothing_costs_one_statement_and_changes_nothing(world: World) -> None:
    await _case(world, FIX)
    await _read(world, TODAY, [_record()], [OTHER], contact=TODAY)
    rows = (await world.session.execute(select(ExposureFinding.external_id, ExposureFinding.state))).all()
    assert sorted(tuple(r) for r in rows) == [(KEY, "open"), (OTHER["external_id"], "open")]
