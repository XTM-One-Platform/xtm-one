# SPDX-License-Identifier: Apache-2.0

"""#6705 on PostgreSQL: the reads behind the "version not read" marker, on a patch case with no known fix."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import update

from app.models.organization_asset import OrganizationAsset
from app.services.ctem.assets import case_versions
from app.services.ctem.assets import version_match as match
from app.services.ctem.assets import version_missing as missing
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_silent_device_6632_postgres import World, world
from tests.test_exposure_replaced_records_6688_postgres import _case, _computer

__all__ = ["world"]
pytestmark = pytest.mark.integration

HOST = "mac-m1"


@pytest.fixture(autouse=True)
def _reads_on_the_test_session(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Own:
        async def __aenter__(self) -> Any:
            return world.session

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(match, "_open_session", _Own)
    monkeypatch.setattr(match, "_read_memo", {})
    monkeypatch.setattr(match, "_reads_in_flight", {})
    # One session for every read of the test: one read at a time.
    monkeypatch.setattr(match, "_read_slots", asyncio.Semaphore(1))


def _marked(case: Any, *assets: str) -> dict[str, Any]:
    member = SourceIssue(
        source="signal", external_id="s1", name="s1", cve="CVE-2026-1000", assets=assets, products=("macOS",)
    )
    marks = missing.marks_of([member], [member], products=["macOS"])
    return {"id": str(case.id), "remediation_kind": "patch", **match.verdict(marks), missing.MARKS: marks}


async def test_the_inventory_of_a_case_with_no_known_fix_gives_the_version_of_its_device(world: World) -> None:
    asset_id = await _computer(world, "26.6.2")
    case = await _case(world)
    assert case_versions.patch_products(case) == []
    answer = await case_versions.versions_without_fix(world.session, case)
    assert set(missing.inventory_versions(answer)) == {str(asset_id)}
    row, other = _marked(case, HOST), _marked(case, HOST, "mac-m2")
    assert await match.reconcile_rows_unverified(world.session, [row], budget=30.0) == []
    assert row["version_unverified"] is False
    await match.reconcile_rows_unverified(world.session, [other], budget=30.0)
    assert other["version_missing"]["devices"] == ["mac-m2"]


async def test_a_windows_build_with_no_recorded_fix_is_a_version_read(world: World) -> None:
    """#6721: the asset table shows the build and says which fix is missing; the marker never says it was not read."""
    asset_id = await _computer(world)
    windows = {"os_family": {"value": "Windows"}, "os_version": {"value": "10.0.26300.9974"}}
    await world.session.execute(
        update(OrganizationAsset).where(OrganizationAsset.id == asset_id).values(fields=windows)
    )
    fixes = {"Windows 11 Version 24H2": "10.0.26100.10251", "Windows 11 Version 25H2": "10.0.26200.10251"}
    case = await _case(world, fixes)
    case.product_label = "Windows"
    await world.session.commit()
    answer = await case_versions.for_case(world.session, case, with_devices=True)
    assert str(asset_id) not in ((answer or {}).get("devices") or {})
    member = SourceIssue(
        source="signal",
        external_id="s1",
        name="s1",
        cve="CVE-2026-1000",
        assets=(HOST, "laptop-b"),
        products=("Windows 11",),
    )
    marks = missing.marks_of([member], [member], products=["Windows"])
    row = {"id": str(case.id), "remediation_kind": "patch", **match.verdict(marks), missing.MARKS: marks}
    assert await match.reconcile_rows_unverified(world.session, [row], budget=30.0) == []
    assert row["version_missing"]["devices"] == ["laptop-b"]
    served = await match.shared_for_case(case)
    assert case_versions.BUILDS_OFF_LINE not in (served or {})


async def test_a_name_two_assets_carry_is_not_answered_by_the_inventory(world: World) -> None:
    await _computer(world, "26.6.2")
    case = await _case(world)
    twin = OrganizationAsset(
        organization_id=world.org, canonical_key=uuid.uuid4().hex, name=HOST, name_key=HOST, fields={}
    )
    world.session.add(twin)
    await world.session.commit()
    facts = await missing.read_facts(world.session, {str(case.id): case}, {str(case.id): {HOST}})
    assert facts[str(case.id)]["names"]["assets"] == {HOST: missing.AMBIGUOUS}


async def test_the_position_events_carry_the_machine_of_an_evidence_request_alone(world: World) -> None:
    from app.models.ctem_case import CtemCaseEvent

    await _computer(world)
    case = await _case(world)
    for kind in ("evidence_request", "note"):
        world.session.add(
            CtemCaseEvent(case_id=case.id, kind=kind, actor="agent", reason="Which version runs?", evidence="server-01")
        )
    await world.session.commit()
    events = (await store.position_events_of(world.session, [case.id]))[case.id]
    assert {e.kind: e.asked_on for e in events if e.kind in {"evidence_request", "note"}} == {
        "evidence_request": "server-01",
        "note": None,
    }
    (request,) = missing.version_requests(events)
    assert request["hosts"] == ["server-01"] and request["open"] is True
