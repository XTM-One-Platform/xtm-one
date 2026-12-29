# SPDX-License-Identifier: Apache-2.0

"""#7269 on PostgreSQL: a CVE is closed "not affected" only when every inventory device running it is fixed."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import event, select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware, OrganizationAssetSource
from app.models.organization_asset_record import OrganizationAssetRecord, OrganizationPrimaryAssetLink
from app.services.ctem.assets import device_versions as dv
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

FIX, OLD, FIXED = "157.0.8103.50", "156.0.8078.79", "157.0.8103.60"
CHROME = "Google Chrome"
OPAQUE = "6f1d3c52-8a0b-4d57-9c3e-2b7f5a1e0d94"
CLOSED = ("discarded", "version_not_affected")
HELD = ("to_validate", "version_not_verified")
WATCHED = ("watchlist", "primary_asset_below_policy")


class World:
    def __init__(self, sessions: Any) -> None:
        self.sessions = sessions
        self.org = uuid.uuid4()

    async def device(
        self, name: str, version: str | None, *, linked: bool = False, product: str = CHROME, **fields: Any
    ) -> uuid.UUID:
        """One inventory device; *version* ``None``: no installed row."""
        ids = {k: [v] for k, v in fields.items() if k in ("device_id", "serial")}
        fields = {"name": name, "hostname": name, "category": "host", "os_family": "Windows", **fields}
        async with self.sessions() as db:
            asset = OrganizationAsset(
                id=uuid.uuid4(), organization_id=self.org, canonical_key=name, name=name, name_key=name, fields={}
            )
            db.add(asset)
            await db.flush()
            record = OrganizationAssetRecord(
                id=uuid.uuid4(),
                organization_id=self.org,
                asset_id=asset.id,
                source="intune",
                external_id=f"id-{name}",
                name=name,
                name_key=name,
                category="host",
                fields=fields,
            )
            db.add(record)
            db.add(
                OrganizationAssetSource(
                    organization_id=self.org,
                    asset_id=asset.id,
                    source="intune",
                    external_id=f"id-{name}",
                    identifiers={"hostname": [name], **ids},
                )
            )
            if version is not None:
                db.add(
                    OrganizationAssetSoftware(
                        organization_id=self.org,
                        asset_id=asset.id,
                        product=product,
                        product_key=product.lower(),
                        version=version,
                    )
                )
            await db.flush()
            if linked:
                await self._link(db, record.id)
            await db.commit()
            return record.id

    async def _link(self, db: Any, record_id: uuid.UUID) -> None:
        db.add(OrganizationPrimaryAssetLink(organization_id=self.org, primary_asset_key="payroll", record_id=record_id))

    async def link(self, record_id: uuid.UUID) -> None:
        async with self.sessions() as db:
            await self._link(db, record_id)
            await db.commit()

    async def signal(self, ref: str = "CVE-2026-523801", *, decision: Any = None, **evidence: Any) -> uuid.UUID:
        at = datetime.now(UTC) - timedelta(days=2)
        row = CtemSignal(
            id=uuid.uuid4(),
            organization_id=self.org,
            trigger_path="new_vulnerability",
            lens="inside",
            source_provider="defender",
            subject_kind="vulnerability",
            subject_ref=ref,
            dedupe_key=str(uuid.uuid4()),
            state="discarded" if decision else "new",
            decision=decision,
            recorded_via="listener",
            recorded_by="system",
            updated_at=at,
            gate_attempted_at=at,
            evidence={"software": [CHROME], "cve": ref, "fixed_version": FIX, "kev": True, "cvss": 8.8, **evidence},
        )
        async with self.sessions() as db:
            db.add(row)
            await db.commit()
        return row.id

    async def decide(self, *ids: uuid.UUID) -> list[tuple[str, str]]:
        async with self.sessions() as db:
            rows = {r.id: r for r in (await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))).scalars()}
            for i in ids:
                await store.evaluate(db, rows[i])
            await db.commit()
        return [(rows[i].state, (rows[i].decision or {})["reason_code"]) for i in ids]

    async def row(self, signal_id: uuid.UUID) -> CtemSignal:
        async with self.sessions() as db:
            found = await db.get(CtemSignal, signal_id)
            assert found is not None
            return cast(CtemSignal, found)

    async def said(self, signal_id: uuid.UUID) -> dict[str, Any]:
        """The decision the signal holds."""
        return cast(dict[str, Any], (await self.row(signal_id)).decision)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": "Payroll", "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )

    async def _profile(*_a: Any, **_kw: Any) -> Any:
        return profile

    async def _scenarios(*_a: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "_old_rule_discards_rest", [0.0])
    monkeypatch.setattr(store, "_lookup_retry_reached", [None])
    async with scratch_database("notaffected7269", tables=ALL_TABLES, extensions=("vector",)) as db:
        out = World(db.sessions)
        async with db.sessions() as session:
            session.add(Organization(id=out.org, name="A", role="primary", relationship=None))
            await session.commit()
        await out.device("ws-ok", FIXED, linked=True)
        yield out


@contextmanager
def _statements(world: World) -> Iterator[list[str]]:
    seen: list[str] = []

    def before(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
        seen.append(statement)

    engine = world.sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before)


async def test_every_device_fixed_linked_or_not_closes_the_signal(world: World) -> None:
    await world.device("ws-free", FIXED)
    signal = await world.signal()
    assert await world.decide(signal) == [CLOSED]
    assert (await world.said(signal))["reconcile"]["inventory_devices"] == {"compared": 2}


async def test_an_unlinked_device_below_the_fix_is_watched_and_named(world: World) -> None:
    await world.device("ws-old", OLD)
    signal = await world.signal()
    assert await world.decide(signal) == [WATCHED]
    said = (await world.said(signal))["reconcile"]
    assert said["inventory_devices"]["below_fix"] == ["ws-old"] and said["assets"] == ["ws-old"]


@pytest.mark.parametrize("version", ["unknown", "latest"])
async def test_an_unlinked_device_with_no_comparable_version_holds_the_signal(world: World, version: str) -> None:
    await world.device("ws-odd", version)
    signal = await world.signal()
    assert await world.decide(signal) == [HELD]
    assert (await world.said(signal))["reconcile"]["inventory_devices"]["version_not_read"] == ["ws-odd"]


async def test_an_excluded_device_never_hides_an_unproven_one(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = {"exclusions": [{"kind": "tag", "value": "lab", "reason": "test bench"}]}
    profile = oc.parse_profile({"primary_assets": [{"name": "Payroll"}], "prioritization_policy": policy})

    async def _profile(*_a: Any, **_kw: Any) -> Any:
        return profile

    monkeypatch.setattr(store, "_profile", _profile)
    await world.device("lab-1", OLD, tags=["lab"])
    signal = await world.signal()
    assert (await world.decide(signal))[0][0] == "discarded"
    await world.device("ws-odd", "unknown")
    assert await world.decide(signal) == [HELD]


async def test_a_product_a_record_only_declares_holds_the_signal(world: World) -> None:
    await world.device("ws-list", None, products=[CHROME])
    assert await world.decide(await world.signal()) == [HELD]


@pytest.mark.parametrize("products", [CHROME, {"name": CHROME}, None])
async def test_a_record_whose_products_are_not_a_list_declares_none(world: World, products: Any) -> None:
    await world.device("ws-text", None, products=products)
    signal = await world.signal()
    assert await world.decide(signal) == [CLOSED]
    assert (await world.said(signal))["reconcile"]["inventory_devices"] == {"compared": 1}


async def test_a_missing_device_is_decided_again_once_held_then_once_linked(world: World) -> None:
    signal = await world.signal(assets=["ws-new"], installed_version=OLD)
    assert await world.decide(signal) == [HELD]
    assert (await world.said(signal))["reconcile"]["inventory_devices"]["not_in_inventory"] == ["ws-new"]
    record = await world.device("ws-new", OLD)
    since = datetime.now(UTC)
    async with world.sessions() as db:
        await store.recheck_version_unverified(db, organization_id=world.org, products=[CHROME], since=since)
        await db.commit()
    row = await world.row(signal)
    assert (row.state, (row.decision or {})["reason_code"]) == WATCHED
    await world.link(record)
    async with world.sessions() as db:
        await store.recheck_held(db, organization_id=world.org, since=datetime.now(UTC))
        await db.commit()
    assert (await world.said(signal))["outcome"] == "case"


async def test_an_opaque_id_is_the_device_the_inventory_holds_under_it(world: World) -> None:
    signal = await world.signal(assets=[OPAQUE], installed_version=OLD)
    assert await world.decide(signal) == [HELD]
    # Identified, and its installed row is fixed: the older version the source stated does not keep it open.
    await world.device("ws-id", FIXED, device_id=OPAQUE)
    # Another device is below the fix: this signal is not about it.
    await world.device("ws-old", OLD)
    assert await world.decide(signal) == [CLOSED]


async def test_a_stated_version_below_the_fix_with_no_device_holds_the_signal(world: World) -> None:
    below, fixed = await world.signal(installed_version=OLD), await world.signal(installed_version=FIXED)
    assert await world.decide(below, fixed) == [HELD, CLOSED]


async def test_a_failed_or_cut_read_never_discards(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    signal = await world.signal()
    with monkeypatch.context() as patch:
        patch.setattr(dv, "MAX_GROUPS", 0)
        assert await world.decide(signal) == [HELD]
    with monkeypatch.context() as patch:
        patch.setattr(dv, "MAX_NAMES", 0)
        assert await world.decide(signal) == [HELD]
    with monkeypatch.context() as patch:
        patch.setattr(dv, "_PRODUCT_NAMES", "SELECT 1 FROM no_such_table")
        assert await world.decide(signal) == [HELD]
    assert await world.decide(signal) == [CLOSED]


async def test_the_devices_are_read_once_for_the_signals_of_a_pass(world: World) -> None:
    signals = [await world.signal(f"CVE-2026-{n}") for n in range(900001, 900013)]
    with _statements(world) as seen:
        assert await world.decide(*signals) == [CLOSED] * len(signals)
    assert len([s for s in seen if "WITH runs AS" in s]) == 1
    assert len([s for s in seen if "WITH RECURSIVE names" in s]) == 1


async def test_an_older_rule_discard_gets_the_new_answer_exploited_first(world: World) -> None:
    await world.device("ws-old", OLD)

    def decided(kev: bool, **more: Any) -> dict[str, Any]:
        said = {"exploited_in_wild": kev, "fixed_version_source": "evidence"}
        return {"reason_code": CLOSED[1], "version_rule": 7110, "outcome": "discarded", "reconcile": said, **more}

    plain = [await world.signal(f"CVE-2026-{n}", decision=decided(False)) for n in range(910001, 910004)]
    exploited = await world.signal("CVE-2026-910009", decision=decided(True))
    settled = await world.signal("CVE-2026-910010", decision=decided(True, reason_code=store.DISMISSED_CODE))
    order: list[uuid.UUID] = []
    evaluate = store.evaluate

    async def spy(db: Any, row: Any, **kw: Any) -> Any:
        order.append(row.id)
        return await evaluate(db, row, **kw)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "evaluate", spy)
        async with world.sessions() as db:
            await store.recheck_lookup_failed(db, deadline=time.monotonic() + 30.0)
            await db.commit()
    assert order[0] == exploited and set(order) == {exploited, *plain}
    for signal in (exploited, *plain):
        row = await world.row(signal)
        assert (row.state, (row.decision or {})["reason_code"]) == WATCHED
    assert (await world.row(settled)).state == "discarded"


async def test_the_names_and_groups_of_a_large_inventory_are_read_quickly(world: World) -> None:
    async with world.sessions() as db:
        await db.execute(
            text(
                "WITH a AS (INSERT INTO organization_assets (id, organization_id, canonical_key, name, name_key, fields) "
                "SELECT gen_random_uuid(), :org, 'k' || n, 'pc-' || n, 'pc-' || n, '{}' FROM generate_series(1, 20000) n "
                "RETURNING id, name), r AS (INSERT INTO organization_asset_records (id, organization_id, asset_id, source, "
                "external_id, name, name_key, category, criticality, internet_facing, fields) SELECT gen_random_uuid(), "
                ":org, id, 'intune', name, name, name, 'host', 'low', 'unknown', jsonb_build_object('os_family', 'Windows') "
                "FROM a) INSERT INTO organization_asset_software (id, organization_id, asset_id, vendor, product, "
                "vendor_key, product_key, version, cpe, purl, install_date) SELECT gen_random_uuid(), :org, a.id, '', p.name, "
                "'', lower(p.name), p.version, '', '', '' FROM a, (SELECT 'Google Chrome' AS name, :fixed AS version UNION ALL "
                "SELECT 'Product ' || g, '1.0' FROM generate_series(1, 25) g) p"
            ),
            {"org": world.org, "fixed": FIXED},
        )
        await db.commit()
        for table in ("organization_assets", "organization_asset_records", "organization_asset_software"):
            await db.execute(text(f"ANALYZE {table}"))
        await db.commit()
        started = time.monotonic()
        held = await dv.read_names(db, world.org, None)
        named = time.monotonic()
        check, _ = await pa.compare_devices(db, world.org, held, [CHROME], FIX)
        done = time.monotonic()
        assert check.compared == 20_001 and not check.held
        assert done - started < 10.0, f"names {named - started:.3f} s, groups {done - named:.3f} s"
