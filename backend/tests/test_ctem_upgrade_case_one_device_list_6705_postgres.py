# SPDX-License-Identifier: Apache-2.0

"""#6705 on PostgreSQL: an upgrade case counts, marks and closes on one list of devices.

A signal names device A; another reaches device B through a proven link of its gate decision only. The page lists
both, so the running versions, the "version not read" marker and the closes on the inventory read both.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event, update

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAssetSoftware, OrganizationAssetSource
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import version_match as match
from app.services.ctem.assets import version_missing as missing
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_open
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_unaffected_close_hold_6661_postgres import DECIDED, NOW, _asset, _database, _hop, _org

pytestmark = pytest.mark.integration

BELOW, FIX = "23.01", "24.09"
A, B, C = "laptop-a", "laptop-b", "laptop-c"


@pytest.fixture
async def session(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    async with _database() as sessions, sessions() as opened:

        class _Own:
            async def __aenter__(self) -> Any:
                return opened

            async def __aexit__(self, *_exc: object) -> None:
                return None

        monkeypatch.setattr(match, "_open_session", _Own)
        monkeypatch.setattr(match, "_read_memo", {})
        monkeypatch.setattr(match, "_reads_in_flight", {})
        # One session for every read of the test: one read at a time.
        monkeypatch.setattr(match, "_read_slots", asyncio.Semaphore(1))
        yield opened


async def _device(session: Any, org: uuid.UUID, name: str, version: str | None) -> str:
    asset = await _asset(session, org, name, *([("Igor Pavlov", "7-Zip", version)] if version else []))
    return str(asset.id)


@contextmanager
def _statements(session: Any) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _signal(
    session: Any,
    case: CtemCase,
    *,
    names: str | None = None,
    evidence: dict[str, Any] | None = None,
    **decision: Any,
) -> None:
    """A signal of *case*: about the asset *names*, else about a vulnerability; *decision* is its reconcile record."""
    signal = CtemSignal(
        organization_id=case.organization_id,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="asset" if names else "vulnerability",
        subject_ref=names or "CVE-2026-1001",
        dedupe_key=uuid.uuid4().hex,
        evidence=evidence or {"cve": "CVE-2026-1001"},
        state="case_opened",
        decision={"decided_at": DECIDED.isoformat(), "reconcile": decision},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=DECIDED,
        last_seen_at=DECIDED,
        seen_count=1,
        case_id=case.id,
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.flush()


async def _case(session: Any, org: uuid.UUID, *, names: str | None = A, **decision: Any) -> CtemCase:
    """An open upgrade case: one signal names the asset *names*, one holds *decision*."""
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title="Upgrade 7-Zip to 24.09",
        remediation_kind="upgrade",
        product_label="7-Zip",
        fixed_version=FIX,
        keys=[uuid.uuid4().hex],
        state="new",
        state_since=DECIDED,
    )
    session.add(case)
    await session.flush()
    if names:
        await _signal(session, case, names=names)
    if decision:
        await _signal(session, case, **decision)
    return case


async def _upgrade(session: Any, asset_id: str) -> None:
    software = OrganizationAssetSoftware
    await session.execute(update(software).where(software.asset_id == uuid.UUID(asset_id)).values(version=FIX))


async def _closes_at_opening(session: Any, case: CtemCase) -> bool:
    return await case_open._resolved_on_inventory(session, case, events=None, now=NOW)


async def _recomputed(session: Any, case: CtemCase) -> str:
    await store.apply_recompute(session, organization_id=case.organization_id, vertical="cyber", issues=[], now=NOW)
    await session.commit()
    await session.refresh(case)
    return str(case.state)


def _hops(*names: str, **kw: Any) -> list[dict[str, Any]]:
    return [_hop(n, software="7-Zip", primary_asset_key=f"service-{n}", **kw) for n in names]


async def test_the_totals_count_the_devices_a_proven_link_reaches(session: Any) -> None:
    org = await _org(session)
    a, b = await _device(session, org, A, FIX), await _device(session, org, B, BELOW)
    case = await _case(session, org, assets=[], primary_assets=_hops(B))
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a, b}
    assert (running["assets_on_fixed"], running["assets_below_fixed"]) == (1, 1)
    # #2047: no issue leaves the case over a version B still runs.
    assert versions.every_running_version(running) == (BELOW, FIX)


async def test_a_linked_device_below_the_fix_keeps_the_case_open_at_opening(session: Any) -> None:
    org = await _org(session)
    await _device(session, org, A, FIX)
    await _device(session, org, B, BELOW)
    case = await _case(session, org, assets=[], primary_assets=_hops(B))
    assert await _closes_at_opening(session, case) is False


async def test_a_linked_device_below_the_fix_keeps_the_case_open_at_the_recompute(session: Any) -> None:
    org = await _org(session)
    await _device(session, org, A, FIX)
    b = await _device(session, org, B, BELOW)
    case = await _case(session, org, assets=[], primary_assets=_hops(B))
    assert await _recomputed(session, case) == "new"
    await _upgrade(session, b)
    assert await _recomputed(session, case) == "resolved"


async def test_a_case_that_reaches_more_devices_than_it_lists_closes_on_the_whole_product_alone(session: Any) -> None:
    """A decision keeps ten links: C may be one of the links it left out."""
    org = await _org(session)
    a, b = await _device(session, org, A, FIX), await _device(session, org, B, FIX)
    c = await _device(session, org, C, BELOW)
    case = await _case(session, org, assets=[], primary_assets=_hops(B), primary_assets_total=28)
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a, b}
    assert (running["asset_count"], running["assets_below_fixed"], running["product_on_fixed"]) == (2, 0, False)
    # C is not counted, but no issue leaves the case over the version it runs.
    assert versions.every_running_version(running) == (BELOW, FIX)
    served = versions.without_devices(running)
    assert served is not None and "versions_elsewhere" not in served
    assert match._fixed_comparison(served, True) is None
    assert await _closes_at_opening(session, case) is False
    assert await _recomputed(session, case) == "new"

    await _upgrade(session, c)
    assert await _recomputed(session, case) == "resolved"


@pytest.mark.parametrize("total", [1, 28], ids=["every link kept", "links left out"])
async def test_an_operating_system_case_counts_the_same_devices(session: Any, total: int) -> None:
    """An OS is read in the grouped read: its software rows, then the build of the assets."""
    org = await _org(session)
    ids = {}
    for name, build in ((A, "10.0.26200.9000"), (B, "10.0.26200.9000"), (C, "10.0.26200.7000")):
        row = ("Microsoft", "Windows", build)
        ids[name] = str((await _asset(session, org, name, row, os_family="Windows", os_version=build)).id)
    case = await _case(session, org, assets=[], primary_assets=_hops(B), primary_assets_total=total)
    case.product_label, case.fixed_version = "Microsoft Windows", "10.0.26200.8000"
    await session.flush()
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {ids[A], ids[B]}
    assert running["same_product_elsewhere"]["asset_ids"] == [ids[C]]
    assert running.get("product_on_fixed") is (False if total > 1 else None)
    assert await _closes_at_opening(session, case) is (total == 1)


async def test_an_inferred_link_never_enters_the_totals_nor_holds_the_case(session: Any) -> None:
    org = await _org(session)
    a = await _device(session, org, A, FIX)
    await _device(session, org, B, BELOW)
    inferred = _hops(B, version_verified=False, source="rule", match="name")
    case = await _case(session, org, assets=[], primary_assets=inferred, primary_assets_total=28)
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and set(running["devices"]) == {a} and "product_on_fixed" not in running
    assert await _closes_at_opening(session, case) is True


async def test_a_signal_that_names_no_device_keeps_the_product_wide_view(session: Any) -> None:
    org = await _org(session)
    a, b = await _device(session, org, A, FIX), await _device(session, org, B, BELOW)
    bare = await _case(session, org, names=None, assets=[], primary_assets=[])
    running = await versions.for_case(session, bare, with_devices=True)
    assert running is not None and running["inventory_scope"] == "product" and set(running["devices"]) == {a, b}
    # Its decision gives it a device: it leaves that view.
    linked = await _case(session, org, names=None, assets=[], primary_assets=_hops(B))
    running = await versions.for_case(session, linked, with_devices=True)
    assert running is not None and running["inventory_scope"] == "case" and set(running["devices"]) == {b}


async def test_a_device_known_by_its_source_id_is_counted_under_any_name(session: Any) -> None:
    """Two computers share a name; the ids of their source tell them apart, and the case labels each its own."""
    org = await _org(session)
    ids = []
    for device in ("edr-1", "edr-2"):
        ids.append(await _device(session, org, A, FIX if device == "edr-1" else BELOW))
        await session.execute(
            update(OrganizationAssetSource)
            .where(OrganizationAssetSource.asset_id == uuid.UUID(ids[-1]))
            .values(external_id=device)
        )
    case = await _case(session, org, names=None)
    for device in ("edr-1", "edr-2"):
        await _signal(session, case, evidence={"cve": "CVE-2026-1001", "device_id": device}, assets=[A])
    running = await versions.for_case(session, case, with_devices=True)
    assert running is not None and running["inventory_scope"] == "case" and set(running["devices"]) == set(ids)
    assert await _closes_at_opening(session, case) is False


@pytest.mark.parametrize(("version", "devices"), [(BELOW, None), (None, [B])], ids=["version held", "no version"])
async def test_the_marker_and_the_case_read_agree(session: Any, version: str | None, devices: list[str] | None) -> None:
    """The list, the REST list and ``get_ctem_case`` settle the marker with the same call, on the same read."""
    org = await _org(session)
    await _device(session, org, A, FIX)
    b = await _device(session, org, B, version)
    case = await _case(session, org, assets=[], primary_assets=_hops(B))
    await session.commit()
    member = SourceIssue(
        source="signal", external_id="s1", name="s1", cve="CVE-2026-1001", assets=(A, B), products=("7-Zip",)
    )
    marks = missing.marks_of([member], [member], products=["7-Zip"])
    row = {"id": str(case.id), "remediation_kind": "upgrade", **match.verdict(marks), missing.MARKS: marks}
    assert await match.reconcile_rows_unverified(session, [row], budget=30.0) == []
    assert (row["version_missing"] or {}).get("devices") == devices
    assert row["version_unverified"] is (devices is not None)
    served = await match.shared_for_case(case)
    counted = {a for r in (served or {})["versions"] for a in r["asset_ids"]}
    assert (b in counted) is (version is not None)


async def test_the_scope_costs_no_statement_more(session: Any) -> None:
    org = await _org(session)
    await _device(session, org, A, FIX)
    await _device(session, org, B, BELOW)
    named = await _case(session, org)
    linked = await _case(session, org, assets=[], primary_assets=_hops(B), primary_assets_total=28)
    await session.commit()
    # The first read of an organization also reads which products it holds, kept for the next ones.
    await versions.for_case(session, named)
    counts = []
    for case in (named, linked):
        await session.refresh(case)
        with _statements(session) as seen:
            await versions.for_case(session, case, with_devices=True)
        counts.append([s.split("FROM")[-1][:90] for s in seen if s.lstrip().upper().startswith("SELECT")])
    assert counts[0] == counts[1]


async def test_the_case_closes_at_opening_once_both_devices_are_on_the_fix(session: Any) -> None:
    org = await _org(session)
    await _device(session, org, A, FIX)
    await _device(session, org, B, FIX)
    # Another device the case does not reach never holds it.
    await _device(session, org, C, BELOW)
    case = await _case(session, org, assets=[], primary_assets=_hops(B))
    assert await _closes_at_opening(session, case) is True
    assert case.state == "resolved"
