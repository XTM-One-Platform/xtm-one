# SPDX-License-Identifier: Apache-2.0

"""#7317 on PostgreSQL: what decides a watched finding again, what is kept of it, and what the health check counts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.services.ctem.scheduling import signal_retention
from app.services.ctem.scoping import parked_recheck
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.health import platform_checks as checks
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

ADDRESS, OTHER = "203.0.113.7", "203.0.113.8"
UNLINKED: dict[str, Any] = {"resource_type": "finding", "event": "finding_created", "finding_unlinked": True}
WEAKNESS: dict[str, Any] = {**UNLINKED, "finding_type": "weakness"}
NOTE: dict[str, Any] = {**UNLINKED, "finding_type": "ipv4"}


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID, now: datetime) -> None:
        self.sessions, self.org, self.now = sessions, org, now
        self.decided = now - timedelta(days=2)

    def signal(self, ref: str, evidence: dict[str, Any], reason: str = "finding_unlinked", **kw: Any) -> CtemSignal:
        values: dict[str, Any] = {
            "organization_id": self.org,
            "trigger_path": "new_exposure",
            "lens": "outside",
            "source_provider": "openaev",
            "subject_kind": "asset",
            "subject_ref": ref,
            "dedupe_key": f"{ref}:{evidence.get('finding_type')}",
            "evidence": evidence,
            "state": "to_validate" if reason == "subject_unresolved" else "watchlist",
            "decision": {"reason_code": reason, "decided_at": self.decided.isoformat()},
            "recorded_via": "listener",
            "recorded_by": "system",
            "updated_at": self.decided,
            "gate_attempted_at": self.decided,
            **kw,
        }
        return CtemSignal(**values)

    async def add(self, *rows: Any) -> None:
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def asset(self, name: str, source: str, hostname: str = "") -> None:
        """An asset record written now, as a sync, an import or a person writes one."""
        record = OrganizationAssetRecord(
            id=uuid.uuid4(),
            organization_id=self.org,
            source=source,
            external_id=f"{source}-{name}",
            name=name,
            name_key=name.lower(),
            fields={"name": name, "hostname": hostname, "criticality": "high"},
            updated_at=self.now - timedelta(hours=1),
        )
        await self.add(record)
        if hostname:
            await self.add(
                OrganizationAssetIdentifier(
                    organization_id=self.org, record_id=record.id, kind="fqdn", value=hostname.lower()
                )
            )

    async def run(self, after: float = 0.0) -> dict[str, int]:
        async with self.sessions() as session:
            counts = await parked_recheck.recheck_parked(session, now=self.now + timedelta(seconds=after))
            await session.commit()
            return counts

    async def reasons(self) -> dict[str, tuple[str, Any]]:
        async with self.sessions() as session:
            rows = (await session.execute(select(CtemSignal))).scalars()
            return {row.dedupe_key: (row.state, (row.decision or {}).get("reason_code")) for row in rows}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    now = datetime.now(UTC)
    async with scratch_database("unlinked7317", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        built = _World(db.sessions, org, now)
        await built.add(Organization(id=org, name="A", role="primary", relationship=None))
        await built.add(
            OrganizationProfileRecord(
                organization_id=org,
                revision=2,
                profile={},
                source="form",
                created_at=now - timedelta(days=9),
                updated_at=now - timedelta(days=3),
            )
        )

        async def profile(session: Any, _org: Any) -> Any:
            """The assets of the records, as the kept software profile holds them."""
            records = (await session.execute(select(OrganizationAssetRecord))).scalars()
            return oc.parse_profile({"assets_exposure": [{**r.fields, "source": r.source} for r in records]})

        async def reader(_db: Any) -> None:
            return None

        async def scenarios(_db: Any, _reader: Any, _until: Any) -> gate.ScenarioIndex:
            return gate.ScenarioIndex(connected=True, note="")

        async def no_close_out(_db: Any, _check_id: str, _results: Any) -> list[Any]:
            return []

        monkeypatch.setattr(store, "_profile", profile)
        monkeypatch.setattr(store, "default_scenario_reader", reader)
        monkeypatch.setattr(store, "_bulk_scenarios", scenarios)
        monkeypatch.setattr(store, "_parked_reached", [None])
        monkeypatch.setattr(store, "_parked_rest", [0.0, 0.0])
        monkeypatch.setattr(checks, "close_out", no_close_out)
        yield built


async def test_the_findings_an_earlier_build_parked_are_decided_once(world: _World) -> None:
    linked = {"resource_type": "finding", "finding_type": "port", "assets": ["new-host"]}
    parked = "subject_unresolved"
    await world.add(
        world.signal(ADDRESS, NOTE, parked),
        world.signal(ADDRESS, WEAKNESS, parked),
        world.signal(OTHER, {"resource_type": "finding", "finding_type": "text", "finding_orphan": True}, parked),
        world.signal("finding-id", {"resource_type": "finding"}, parked),
        world.signal("new-host", linked, parked),
        world.signal("retracted", {**NOTE, "finding_type": "ipv6", "rolled_back": "x"}, parked),
    )
    assert await world.run() == {"watchlist": 4}
    assert await world.reasons() == {
        f"{ADDRESS}:ipv4": ("watchlist", "finding_unlinked"),
        f"{ADDRESS}:weakness": ("watchlist", "finding_unlinked"),
        f"{OTHER}:text": ("watchlist", "finding_orphan"),
        "finding-id:None": ("watchlist", "finding_unread"),
        "new-host:port": ("to_validate", parked),
        "retracted:ipv6": ("to_validate", parked),
    }
    # Watched, the pile is never gone through again.
    assert await world.run(after=600) == {}


@pytest.mark.parametrize("source", ["openaev", "intune", "manual"])
async def test_a_host_added_by_any_source_is_decided_again_and_the_others_are_not(world: _World, source: str) -> None:
    named = {**WEAKNESS, "finding_type": "vulnerability", "hostnames": ["Shop.example.com"]}
    await world.add(
        world.signal(ADDRESS, WEAKNESS),
        world.signal(ADDRESS, NOTE),
        world.signal("https://vpn.example.com:8443/login", {**WEAKNESS, "finding_type": "credentials"}),
        world.signal("a finding on the shop", named),
        world.signal(OTHER, WEAKNESS),
        world.signal(OTHER, NOTE),
    )
    assert await world.run() == {}
    await world.asset(ADDRESS, source)
    await world.asset("VPN gateway", source, hostname="vpn.example.com")
    await world.asset("shop.example.com", source)
    assert await world.run() == {"confirmed": 3, "watchlist": 1}
    after = await world.reasons()
    assert after[f"{ADDRESS}:weakness"] == ("confirmed", "in_scope")
    assert after[f"{ADDRESS}:ipv4"] == ("watchlist", "finding_note")
    assert after[f"{OTHER}:weakness"] == after[f"{OTHER}:ipv4"] == ("watchlist", "finding_unlinked")
    async with world.sessions() as session:
        left = (await session.execute(select(CtemSignal).where(CtemSignal.subject_ref == OTHER))).scalars()
        assert {row.gate_attempted_at for row in left} == {world.decided}
    assert await world.run(after=600) == {}


async def test_a_profile_save_decides_the_weaknesses_again_and_leaves_the_addresses(world: _World) -> None:
    await world.add(world.signal(ADDRESS, WEAKNESS), world.signal(ADDRESS, NOTE))
    async with world.sessions() as session:
        await session.execute(
            text("UPDATE organization_profiles SET updated_at = :at"), {"at": world.now - timedelta(hours=1)}
        )
        await session.commit()
    assert await world.run() == {"watchlist": 1}
    assert await world.run(after=600) == {}


async def test_a_decision_without_its_opencti_read_is_never_settled_as_watched(world: _World) -> None:
    named = {**UNLINKED, "finding_type": "cve", "cve": "CVE-2026-1234"}
    # #7323: only a connected OpenCTI is waited for.
    await world.add(
        Integration(provider="opencti", name="OpenCTI", status="connected", is_company_managed=True),
        world.signal(ADDRESS, named, state="new", decision=None),
    )
    async with world.sessions() as session:
        row = (await session.execute(select(CtemSignal))).scalar_one()
        assert await store.evaluate(session, row, scenarios=gate.ScenarioIndex(), now=world.now) is None
        assert row.state == "new" and row.decision["waiting_for"] == store.WAITING_FOR_OPENCTI
        assert row.decision["retry_at"] > world.now.isoformat()


async def test_a_product_a_sync_wrote_decides_a_watched_weakness_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    picked: list[str] = []

    async def again(_db: Any, rows: list[Any], **_kw: Any) -> dict[str, int]:
        picked.extend(row.dedupe_key for row in rows)
        return {}

    async def prepare(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "_decide_again", again)
    monkeypatch.setattr(store, "prepare_cve_reads", prepare)
    decision = {"reason_code": "finding_unlinked", "reconcile": {"software_refs": ["Google Chrome"]}}
    await world.add(world.signal(ADDRESS, WEAKNESS, decision=decision), world.signal(ADDRESS, NOTE, decision=decision))
    async with world.sessions() as session:
        await store.recheck_version_unverified(
            session,
            organization_id=world.org,
            products=[],
            written=["Google Chrome"],
            exclude_source="openaev",
            since=world.now,
        )
    assert picked == [f"{ADDRESS}:weakness"]


async def test_retention_deletes_the_addresses_and_keeps_what_may_be_a_weakness(world: _World) -> None:
    old: dict[str, Any] = {"last_seen_at": world.now - timedelta(days=91)}
    await world.add(
        world.signal(ADDRESS, NOTE, **old),
        world.signal(ADDRESS, WEAKNESS, **old),
        world.signal(OTHER, {"resource_type": "finding", "finding_type": "cve"}, "finding_orphan", **old),
        world.signal("finding-id", {"resource_type": "finding"}, "finding_unread", **old),
        world.signal(OTHER, {**WEAKNESS, "finding_type": "vulnerability"}, "finding_passive", **old),
        world.signal("no-decision", {}, decision=None, **old),
    )
    windows = {"ctem_signal_discarded_days": 30, "ctem_signal_watchlist_days": 90}
    deleted, _more = await signal_retention.purge_expired_signals(windows, now=world.now, sessions=world.sessions)
    assert deleted["watchlist"] == 3
    assert set(await world.reasons()) == {f"{ADDRESS}:weakness", f"{OTHER}:cve", "finding-id:None"}


def _asset_sync(now: datetime, **kw: Any) -> OrganizationContextSync:
    ran = now - timedelta(hours=6)
    values: dict[str, Any] = {
        "section": "assets",
        "source": "openaev",
        "frequency": "daily",
        "last_run_at": ran,
        "last_result": {"started_at": ran.isoformat()},
        **kw,
    }
    return OrganizationContextSync(**values)


async def _openaev(world: _World) -> tuple[bool, int, int]:
    async with world.sessions() as session:
        results = await checks.ctem_source_unresolved(session, world.now)
    [found] = [r for r in results if r.subject["source"] == "openaev"]
    values = found.evidence["values"]
    return found.failing, values["signals"], values["unresolved"]


def _created(world: _World, n: int, reason: str = "subject_unresolved") -> CtemSignal:
    evidence = {"resource_type": "asset", "event": "asset_created", "assets": [f"host-{n}"]}
    return world.signal(f"host-{n}", evidence, reason, created_at=world.now - timedelta(hours=1))


async def test_a_nightly_scan_raises_no_warning(world: _World) -> None:
    seen: dict[str, Any] = {"created_at": world.now - timedelta(hours=1)}
    await world.add(
        _asset_sync(world.now),
        *(world.signal(f"203.0.113.{n}", NOTE, "subject_unresolved", **seen) for n in range(6)),
        *(_created(world, n) for n in range(3)),
        *(_created(world, n, "in_scope") for n in range(10, 15)),
    )
    assert await _openaev(world) == (False, 5, 0)


async def test_the_watched_addresses_never_hide_unknown_assets(world: _World) -> None:
    seen: dict[str, Any] = {"created_at": world.now - timedelta(hours=1)}
    linked = {"resource_type": "finding", "finding_type": "port"}
    await world.add(
        _asset_sync(world.now),
        *(world.signal(f"203.0.113.{n}", NOTE, **seen) for n in range(15)),
        *(
            world.signal(f"host-{n}", {**linked, "assets": [f"host-{n}"]}, "subject_unresolved", **seen)
            for n in range(5)
        ),
    )
    assert await _openaev(world) == (True, 5, 5)


@pytest.mark.parametrize(
    "broken",
    [{"last_run_at": -30}, {"last_result": {"error": "401"}}, {"enabled": False}, {"direction": "outbound"}, None],
    ids=["overdue", "failed", "disabled", "outbound", "none"],
)
async def test_assets_nothing_will_bring_in_still_raise_the_warning(world: _World, broken: Any) -> None:
    if broken is not None:
        if "last_run_at" in broken:
            broken = {"last_run_at": world.now + timedelta(hours=broken["last_run_at"])}
        await world.add(_asset_sync(world.now, **broken))
    await world.add(
        *(_created(world, n) for n in range(6)),
        *(_created(world, n, "in_scope") for n in range(10, 14)),
    )
    assert await _openaev(world) == (True, 10, 6)


async def test_an_asset_created_before_the_last_run_is_not_waiting(world: _World) -> None:
    ran = world.now - timedelta(minutes=30)
    await world.add(
        _asset_sync(world.now, last_run_at=ran, last_result={"started_at": ran.isoformat()}),
        *(_created(world, n) for n in range(6)),
    )
    assert await _openaev(world) == (True, 6, 6)
