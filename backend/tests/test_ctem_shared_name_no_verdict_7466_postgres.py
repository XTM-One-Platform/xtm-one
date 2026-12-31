# SPDX-License-Identifier: Apache-2.0

"""#7466 on PostgreSQL: the gate reads who makes an installed product before it uses its version."""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import text

from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import product_identity as identity
from app.services.ctem.assets import product_rows
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from tests.test_ctem_not_affected_every_device_7269_postgres import CLOSED, HELD, World, world  # noqa: F401

pytestmark = pytest.mark.integration

FORMS = "Microsoft Forms"
BALBOOA = identity.Software("forms", "Balbooa")
MICROSOFT = identity.Software("forms", "Microsoft")
EVIDENCE: dict[str, Any] = {"software": ["Forms"], "fixed_version": "2.4.1"}


class OpenCTI:
    """What OpenCTI answers for the signal's CVE; ``None``: it does not answer."""

    def __init__(self) -> None:
        self.products: tuple[identity.Software, ...] | None = (BALBOOA,)
        self.connected = True
        self.reads = 0


@pytest.fixture
def opencti(monkeypatch: pytest.MonkeyPatch) -> OpenCTI:
    said = OpenCTI()

    async def fixes(*_a: Any, **_kw: Any) -> Any:
        said.reads += 1
        if not said.connected:
            return ((), "none"), gate.LOOKUP_NOT_CONNECTED
        if said.products is None:
            return ((), "none"), ctem_cve_software.LOOKUP_FAILED
        return ((), "none", (), (), said.products), gate.LOOKUP_READ

    async def connected(*_a: Any, **_kw: Any) -> bool:
        return said.connected

    monkeypatch.setattr(ctem_cve_software, "cve_fixes", fixes)
    monkeypatch.setattr(ctem_cve_software, "opencti_connected", connected)
    return said


async def _forms(world: World, version: str, *, linked: bool = True, vendor: str = "Microsoft Corporation") -> None:  # noqa: F811
    await world.device(f"ws-{version}", version, linked=linked, product=FORMS)
    async with world.sessions() as db:
        await db.execute(
            text("UPDATE organization_asset_software SET vendor = :v WHERE product = :p"), {"v": vendor, "p": FORMS}
        )
        await db.commit()


@pytest.mark.parametrize("version", ["1.0.0.0", "2.4.5"])
async def test_the_product_of_another_vendor_gives_no_verdict(world: World, opencti: OpenCTI, version: str) -> None:  # noqa: F811
    await _forms(world, version)
    signal = await world.signal(**EVIDENCE)
    assert await world.decide(signal) == [HELD]
    hops = (await world.said(signal))["reconcile"]["primary_assets"]
    assert [(h["match"], h["version_verified"], h["version_not_affected"]) for h in hops] == [("name", False, False)]


async def test_the_product_of_the_same_vendor_keeps_its_verdict(world: World, opencti: OpenCTI) -> None:  # noqa: F811
    opencti.products = (MICROSOFT, BALBOOA)
    await _forms(world, "2.4.5")
    closed = await world.signal(**EVIDENCE)
    assert await world.decide(closed) == [CLOSED]
    await _forms(world, "1.0.0.0")
    affected = await world.signal(ref="CVE-2026-523802", **EVIDENCE)
    await world.decide(affected)
    hops = (await world.said(affected))["reconcile"]["primary_assets"]
    assert any(h["version_verified"] for h in hops)


async def test_an_opencti_that_does_not_answer_closes_nothing(world: World, opencti: OpenCTI) -> None:  # noqa: F811
    opencti.products = None
    await _forms(world, "2.4.5")
    signal = await world.signal(**EVIDENCE)
    async with world.sessions() as db:
        row = await db.get(CtemSignal, signal)
        assert await store.evaluate(db, row) is None
        await db.commit()
    row = await world.row(signal)
    assert (row.state, (row.decision or {})["waiting_for"]) == ("new", store.WAITING_FOR_OPENCTI)


async def test_without_opencti_the_verdict_stands(world: World, opencti: OpenCTI) -> None:  # noqa: F811
    opencti.connected = False
    await _forms(world, "2.4.5")
    signal = await world.signal(**EVIDENCE)
    assert await world.decide(signal) == [CLOSED]


@pytest.mark.parametrize("version", ["1.0.0.0", "2.4.5"])
async def test_a_sighting_that_reads_nothing_never_undoes_the_hold(
    world: World,  # noqa: F811
    opencti: OpenCTI,
    version: str,
) -> None:
    await _forms(world, version)
    signal = await world.signal(**EVIDENCE)
    assert await world.decide(signal) == [HELD]
    before, opencti.reads = await world.said(signal), 0
    async with world.sessions() as db:
        await store.evaluate(db, await db.get(CtemSignal, signal), remote_reads=False)
        await db.commit()
    row = await world.row(signal)
    assert (row.state, row.decision, opencti.reads) == ("to_validate", before, 0)


async def test_a_product_nobody_identifies_asks_opencti_nothing(world: World, opencti: OpenCTI) -> None:  # noqa: F811
    await _forms(world, "2.4.5", vendor="")
    signal = await world.signal(**EVIDENCE)
    assert await world.decide(signal) == [CLOSED]
    assert opencti.reads == 0


async def test_an_unlinked_device_running_another_product_is_not_below_the_fix(world: World, opencti: OpenCTI) -> None:  # noqa: F811
    opencti.products = (BALBOOA,)
    await world.device("ws-real", "2.4.5", linked=True, product="Balbooa Forms")
    await _forms(world, "1.0.0.0", linked=False)
    await _forms(world, "2.4.5", linked=False)
    signal = await world.signal(**EVIDENCE)
    await world.decide(signal)
    devices = (await world.said(signal))["reconcile"]["inventory_devices"]
    assert "below_fix" not in devices
    # A sighting that reads nothing keeps that decision.
    before = await world.said(signal)
    async with world.sessions() as db:
        await store.evaluate(db, await db.get(CtemSignal, signal), remote_reads=False)
        await db.commit()
    assert await world.said(signal) == before


async def test_the_discards_of_the_older_rule_are_held_and_open_no_case(
    world: World,  # noqa: F811
    opencti: OpenCTI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each wrong discard goes to a person to validate; one whose product is the CVE's stays discarded."""
    monkeypatch.setattr(store, "_old_rule_discards_rest", [0.0])
    monkeypatch.setattr(store, "_lookup_retry_reached", [None])
    await _forms(world, "2.4.5")
    await world.device("ws-real", "3.0.1", linked=True, product="Acme Viewer")
    wrong = [await world.signal(ref=f"CVE-2026-74660{n}", **EVIDENCE) for n in range(3)]
    right = await world.signal(ref="CVE-2026-746609", software=["Acme Viewer"], fixed_version="3.0.0")
    async with world.sessions() as db:
        await db.execute(
            text(
                "UPDATE ctem_signals SET state = 'discarded', updated_at = now() - interval '2 days', decision = "
                "jsonb_build_object('reason_code', 'version_not_affected', 'version_rule', 7269, 'decided_at', now())"
            )
        )
        await db.commit()
        await store.recheck_lookup_failed(db, deadline=time.monotonic() + 30.0)
        await db.commit()
    rows = [await world.row(signal) for signal in (*wrong, right)]
    assert [(r.state, (r.decision or {})["reason_code"]) for r in rows] == [
        *[("to_validate", "version_not_verified")] * 3,
        ("discarded", "version_not_affected"),
    ]
    assert all((r.decision or {})["version_rule"] == gate.VERSION_RULE for r in rows)
    async with world.sessions() as db:
        assert (await db.execute(text("SELECT count(*) FROM ctem_cases"))).scalar_one() == 0


async def test_the_read_of_a_large_inventory_is_bounded(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """120,000 installed rows, 20,000 of them the product: read by product, never the organization's whole list."""
    async with world.sessions() as db:
        await db.execute(
            text(
                "INSERT INTO organization_assets (id, organization_id, canonical_key, name, name_key, fields) "
                "SELECT gen_random_uuid(), :org, 'bulk-' || n, 'bulk-' || n, 'bulk-' || n, '{}' "
                "FROM generate_series(1, 20000) n"
            ),
            {"org": world.org},
        )
        await db.execute(
            text(
                "INSERT INTO organization_asset_software "
                "(id, organization_id, asset_id, product, product_key, version, vendor, vendor_key, cpe, purl, "
                "install_date) SELECT gen_random_uuid(), :org, a.id, 'Product ' || p, 'product ' || p, '1.' || p, "
                "'Vendor ' || p, 'vendor ' || p, '', '', '' "
                "FROM organization_assets a, generate_series(1, 6) p WHERE a.canonical_key LIKE 'bulk-%'"
            ),
            {"org": world.org},
        )
        await db.commit()
        await db.execute(text("ANALYZE organization_asset_software"))
        started = time.monotonic()
        rows = await product_rows.identified_rows(db, world.org, ["product 3", "absent"])
        took = time.monotonic() - started
        assert rows == (identity.InstalledRow("product 3", "1.3", "Vendor 3"),)
        assert took < 5.0
        plan = "\n".join(
            str(r[0])
            for r in await db.execute(
                text(
                    "EXPLAIN SELECT DISTINCT product_key, version, vendor, cpe, purl FROM organization_asset_software "
                    "WHERE organization_id = :org AND product_key = ANY(ARRAY['product 3']::varchar[]) AND vendor <> ''"
                ),
                {"org": world.org},
            )
        )
        assert "Seq Scan" not in plan
        monkeypatch.setattr(product_rows, "MAX_ROWS", 1)
        assert await product_rows.identified_rows(db, world.org, ["product 3", "product 4"]) == rows
