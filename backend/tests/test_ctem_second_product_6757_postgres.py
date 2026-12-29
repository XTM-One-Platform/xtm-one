# SPDX-License-Identifier: Apache-2.0

"""#6757 on PostgreSQL: a second product with no known fix does not hide the fix of a patched device.

The case's table, its running versions and the unaffected-close pass read the same devices and agree on each.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as asset_table
from app.services.ctem.cases import case_unaffected_close as close
from tests.test_ctem_unaffected_close_hold_6661_postgres import _asset, _case, _database, _hop, _org, _settle

pytestmark = pytest.mark.integration

F25, F26 = "10.0.26200.10251", "10.0.26300.10251"
FIXES = {
    "Windows 11 Version 25H2": F25,
    "Windows 11 Version 26H2": F26,
    "Microsoft Visual Studio 2022": "17.14.40",
}
RUNTIME = ("microsoft", "Microsoft Windows App Runtime", "1.8.3")
KIT = ("microsoft", "Windows Software Development Kit - Windows 10.0.26100.7175", "10.0.26100.7175")
AGENT = ("acme", "Acme Agent", "1.2.0")
#: The hops stored before the fix: Windows proven, another product cited.
RUNTIME_HOP = _hop("ws-1", RUNTIME[1], reference="Microsoft Windows")
KIT_HOP = _hop("ws-1", KIT[1], reference="windows 10", version_basis="release_named")


def _agent_hop(basis: str) -> dict[str, Any]:
    return _hop("ws-1", AGENT[1], reference="acme agent", version_basis=basis)


async def _read(
    build: str, software: list[tuple[str, str, str]], hops: list[dict[str, Any]]
) -> tuple[dict[str, Any], str, bool]:
    """``(the table's row, the device's status in the running versions, whether the pass closed the case)``."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        asset = await _asset(session, org_id, "ws-1", *software, os_family="Windows", os_version=build)
        case = await _case(session, org_id, "ws-1", hops=hops, product_label="windows_11", fixed_versions=FIXES)
        await session.commit()
        affected = await asset_table.affected_for_case(session, case, {"issues": [{"assets": ["ws-1"], "open": True}]})
        (row,) = (await asset_table.read(session, case, affected))["asset_table"]["rows"]
        running = await versions.patch_versions(session, case, with_devices=True)
        assert running is not None
        status = running["devices"][str(asset.id)]["status"]
        assert versions.all_on_fixed(running) is (status == "fixed")
        closed = await _settle(session, case)
        assert closed is (case.resolution_kind == close.RESOLUTION)
        return row, status, closed


@pytest.mark.parametrize(
    ("build", "software", "hops"),
    [
        pytest.param(F26, [], [], id="no second product"),
        pytest.param(F26, [RUNTIME], [RUNTIME_HOP], id="the family proof cites an application"),
        pytest.param(F25, [RUNTIME, KIT], [RUNTIME_HOP, KIT_HOP], id="several applications"),
        pytest.param(F26, [AGENT], [_agent_hop("release_named")], id="no version compared"),
    ],
)
async def test_a_patched_device_is_fixed_for_every_reader(
    build: str, software: list[tuple[str, str, str]], hops: list[dict[str, Any]]
) -> None:
    row, status, closed = await _read(build, software, hops)
    assert (row["state"], row["missing_fix_lines"], row["affected_no_fix"]) == ("fixed", [], [])
    assert (status, closed) == ("fixed", True)


@pytest.mark.parametrize("basis", ["below_fix", "exact", "range"])
async def test_a_product_proven_affected_with_no_fix_keeps_the_device_out_of_fixed(basis: str) -> None:
    row, status, closed = await _read(F26, [AGENT], [_agent_hop(basis)])
    assert (row["state"], row["missing_fix_lines"], row["affected_no_fix"]) == ("fix_unknown", [], ["Acme Agent 1.2.0"])
    assert "Acme Agent 1.2.0" in row["state_reason"]
    assert (row["running_versions"][0], row["fixed_version"]) == ("Acme Agent 1.2.0", None)
    assert (status, closed) == ("not_comparable", False)


@pytest.mark.parametrize(
    ("software", "hops"),
    [
        pytest.param(
            [("red_hat", "kernel", "0:5.14.0-427.85.1.el9_4")],
            [_hop("ws-1", version_basis="release_named")],
            id="distribution build",
        ),
        pytest.param([], [_agent_hop("release_named")], id="gate disagreement"),
    ],
)
async def test_what_the_two_reads_leave_in_doubt_still_decides(
    software: list[tuple[str, str, str]], hops: list[dict[str, Any]]
) -> None:
    for hop in hops:
        hop["reference"] = hop["software"]
    row, status, closed = await _read(F26, software, hops)
    # The state is the one of before; the line whose fix the case holds is no longer said to miss one.
    if software:
        assert row["state"] == "fix_unknown"
    assert row["state"] != "fixed" and row["missing_fix_lines"] == []
    assert (status, closed) == ("not_comparable", False)


async def test_a_second_product_below_its_own_fix_is_exposed_and_named() -> None:
    studio = ("microsoft", "Microsoft Visual Studio 2022", "17.14.10")
    row, status, closed = await _read(F26, [studio, RUNTIME], [RUNTIME_HOP])
    assert (row["state"], row["below_fix"]) == ("exposed", ["Microsoft Visual Studio 2022 17.14.10"])
    assert row["running_versions"][0] == "Microsoft Visual Studio 2022 17.14.10"
    assert row["fixed_version"] == "17.14.40" and "Microsoft Visual Studio 2022 17.14.10" in row["state_reason"]
    assert (status, closed) == ("below_fixed", False)


@pytest.mark.parametrize(
    ("build", "state", "lines", "status"),
    [("10.0.26300.9974", "exposed", [], "below_fixed"), ("10.0.28000.1", "fix_unknown", ["10.0.28000"], None)],
)
async def test_a_device_windows_keeps_open_stays_open(
    build: str, state: str, lines: list[str], status: str | None
) -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _asset(session, org_id, "ws-1", RUNTIME, os_family="Windows", os_version=build)
        case = await _case(
            session, org_id, "ws-1", hops=[RUNTIME_HOP], product_label="windows_11", fixed_versions=FIXES
        )
        await session.commit()
        affected = await asset_table.affected_for_case(session, case, {"issues": [{"assets": ["ws-1"], "open": True}]})
        (row,) = (await asset_table.read(session, case, affected))["asset_table"]["rows"]
        assert (row["state"], row["missing_fix_lines"]) == (state, lines)
        running = await versions.patch_versions(session, case, with_devices=True)
        assert running is not None and not versions.all_on_fixed(running)
        if status:
            assert [d["status"] for d in running["devices"].values()] == [status]
        assert await _settle(session, case) is False
