# SPDX-License-Identifier: Apache-2.0

"""#7333 on PostgreSQL: the parked vulnerabilities no CVE names, decided over passes, and decided again once known."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.opencti import cve_reads
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.assets import cve_software, opencti_reader
from app.services.ctem.scheduling import signal_retention
from app.services.ctem.scoping import parked_recheck
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_filter_keys, signals
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

CVE = "CVE-2026-1234"
Record = tuple[tuple[str, ...], tuple[str, ...]]


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID, now: datetime) -> None:
        self.sessions, self.org, self.now = sessions, org, now
        self.decided = now - timedelta(days=2)
        #: What OpenCTI holds, by vulnerability id, and the ids of each read.
        self.records: dict[str, Record] = {}
        self.answers = True
        self.connected = True
        self.cve_software: list[str] = []
        self.reader: uuid.UUID | None = uuid.uuid4()
        self.reads: list[int] = []

    def signal(self, name: str, reason: str = "subject_unresolved", **kw: Any) -> CtemSignal:
        values: dict[str, Any] = {
            "organization_id": self.org,
            "trigger_path": "new_vulnerability",
            "lens": "world",
            "source_provider": "opencti",
            "source_external_id": f"id-{name}",
            "subject_kind": "vulnerability",
            "subject_ref": name,
            "dedupe_key": name,
            "evidence": {"stix_type": "vulnerability"},
            "state": "to_validate" if reason == "subject_unresolved" else "watchlist",
            "decision": {
                "reason_code": reason,
                "incomplete": False,
                "decided_at": self.decided.isoformat(),
                "reconcile": {"cve_lookup": "not applicable"},
            },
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

    async def run(self, after: float = 0.0, **kw: Any) -> dict[str, int]:
        async with self.sessions() as session:
            counts = await parked_recheck.recheck_parked(session, now=self.now + timedelta(seconds=after), **kw)
            await session.commit()
            return counts

    async def rows(self) -> dict[str, CtemSignal]:
        async with self.sessions() as session:
            return {row.dedupe_key: row for row in (await session.execute(select(CtemSignal))).scalars()}

    async def reasons(self) -> dict[str, tuple[str, Any]]:
        return {key: (row.state, (row.decision or {}).get("reason_code")) for key, row in (await self.rows()).items()}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    now = datetime.now(UTC)
    async with scratch_database("catalogue7333", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.engine.begin() as conn:
            await conn.run_sync(signal_filter_keys.install)
        org = uuid.uuid4()
        built = _World(db.sessions, org, now)
        await built.add(Organization(id=org, name="A", role="primary", relationship=None))
        saved = {"created_at": now - timedelta(days=9), "updated_at": now - timedelta(days=3)}
        await built.add(OrganizationProfileRecord(organization_id=org, revision=2, profile={}, source="form", **saved))

        async def profile(_session: Any, _org: Any) -> Any:
            asset = {"name": "laptop-1", "criticality": "high", "products": ["Google Chrome"]}
            return oc.parse_profile({"software": [{"product": "Google Chrome"}], "assets_exposure": [asset]})

        async def reader(_db: Any, **_kw: Any) -> uuid.UUID | None:
            return built.reader if built.connected else None

        async def connected(_db: Any) -> bool:
            return built.connected

        async def scenarios(_db: Any, _reader: Any, _until: Any) -> gate.ScenarioIndex:
            return gate.ScenarioIndex(connected=True, note="")

        async def access(_db: Any, _reader: Any, *, release: bool = False) -> tuple[str, dict[str, str]]:
            return "http://opencti.test", {}

        async def records(_client: Any, _url: str, _headers: Any, ids: list[str]) -> Any:
            built.reads.append(len(ids))
            return {i: built.records.get(i, ((), ())) for i in ids} if built.answers else None

        async def by_cve(_client: Any, _url: str, _headers: Any, cves: list[str]) -> Any:
            return {c.upper(): (list(built.cve_software), []) for c in cves}

        async def fixes(_client: Any, _url: str, _headers: Any, _cves: list[str]) -> Any:
            return (), "none"

        monkeypatch.setattr(store, "_profile", profile)
        monkeypatch.setattr(store, "default_scenario_reader", reader)
        monkeypatch.setattr(opencti_reader, "system_reader", reader)
        monkeypatch.setattr(cve_software, "opencti_connected", connected)
        monkeypatch.setattr(store, "_bulk_scenarios", scenarios)
        monkeypatch.setattr(store, "_parked_reached", [None])
        monkeypatch.setattr(store, "_parked_rest", [0.0, 0.0])
        monkeypatch.setattr(cve_software, "opencti_access", access)
        monkeypatch.setattr(cve_software, "_cve_cache", {})
        monkeypatch.setattr(cve_reads, "read_vulnerability_records", records)
        monkeypatch.setattr(cve_reads, "read_cves_bulk", by_cve)
        monkeypatch.setattr(cve_reads, "read_cve_fixes", fixes)
        yield built


async def test_the_parked_ones_are_watched_over_successive_passes(world: _World) -> None:
    await world.add(*(world.signal(f"EUVD-2026-{n}") for n in range(120)), world.signal(CVE))
    left, passes = 120, 0
    while left and passes < 20:
        await world.run(after=passes * 600, batch=60)
        passes += 1
        left = sum(1 for key, (state, _r) in (await world.reasons()).items() if key != CVE and state == "to_validate")
    assert left == 0 and 1 < passes < 20
    # One read answers many of them.
    assert sum(world.reads) == 120 and len(world.reads) <= 2 * passes
    # A CVE signal is not one of them.
    assert (await world.reasons())[CVE] == ("to_validate", "subject_unresolved")
    # Watched, they rest until the next day.
    world.reads.clear()
    await world.run(after=passes * 600)
    assert world.reads == []


async def test_a_product_added_later_decides_it_again(world: _World) -> None:
    await world.add(world.signal("EUVD-2026-1"))
    await world.run()
    assert await world.reasons() == {"EUVD-2026-1": ("watchlist", "no_product_named")}
    world.records["id-EUVD-2026-1"] = ((), ("Google Chrome",))
    async with world.sessions() as session:
        row = (await session.execute(select(CtemSignal))).scalar_one()
        row.gate_attempted_at = row.updated_at = world.now - timedelta(hours=25)
        await session.commit()
    await world.run(after=600)
    # The very decision a CVE affecting the same product gets.
    world.cve_software = ["Google Chrome"]
    # Decided last before the profile was saved, so it is due.
    long_ago = world.now - timedelta(days=4)
    held = {"reason_code": "subject_unresolved", "incomplete": False, "decided_at": long_ago.isoformat()}
    await world.add(world.signal(CVE, decision=held, updated_at=long_ago, gate_attempted_at=long_ago))
    await world.run(after=1200)
    reasons = await world.reasons()
    assert reasons["EUVD-2026-1"] == reasons[CVE] and reasons[CVE][0] not in ("watchlist", "discarded")
    decision = (await world.rows())["EUVD-2026-1"].decision or {}
    assert decision["reconcile"]["software_refs"] == ["Google Chrome"]


async def test_an_alias_gives_it_the_decision_of_its_cve(world: _World) -> None:
    world.records["id-EUVD-2026-1"] = ((CVE,), ())
    await world.add(world.signal("EUVD-2026-1"))
    await world.run()
    row = (await world.rows())["EUVD-2026-1"]
    assert (await world.reasons())["EUVD-2026-1"] == ("to_validate", "subject_unresolved")
    assert row.evidence["cves"] == [CVE] and row.named_cves == [CVE]
    # Another signal of that CVE arrives: one is kept.
    await world.add(world.signal(CVE))
    await world.run(after=600)
    reasons = await world.reasons()
    assert reasons["EUVD-2026-1"] == ("discarded", "same_vulnerability")
    assert reasons[CVE] == ("to_validate", "subject_unresolved")
    assert await world.run(after=1200) == {}


async def test_a_signal_of_another_person_is_never_the_one_kept(world: _World) -> None:
    world.records["id-EUVD-2026-1"] = ((CVE,), ())
    await world.add(world.signal(CVE, recorded_by=str(uuid.uuid4())), world.signal("EUVD-2026-1"))
    await world.run()
    assert (await world.reasons())["EUVD-2026-1"] == ("to_validate", "subject_unresolved")


async def test_an_opencti_that_does_not_answer_decides_nothing(world: _World) -> None:
    world.answers = False
    await world.add(world.signal("EUVD-2026-1"))
    await world.run()
    row = (await world.rows())["EUVD-2026-1"]
    assert (row.decision or {}).get("reason_code") != "no_product_named"


async def test_without_opencti_it_is_watched_and_decided_again_once_connected(world: _World) -> None:
    world.connected = False
    world.records["id-EUVD-2026-1"] = ((CVE,), ())
    await world.add(world.signal("EUVD-2026-1"))
    await world.run()
    assert await world.reasons() == {"EUVD-2026-1": ("watchlist", "no_product_named")}
    assert world.reads == []
    world.connected = True
    await world.run(after=600)
    assert (await world.reasons())["EUVD-2026-1"] == ("to_validate", "subject_unresolved")


async def test_with_no_account_to_read_opencti_it_waits(world: _World) -> None:
    world.reader = None
    await world.add(world.signal("EUVD-2026-1", state="new", decision=None, created_at=world.decided))
    async with world.sessions() as session:
        await store.recheck_new(session, now=world.now)
        await session.commit()
    row = (await world.rows())["EUVD-2026-1"]
    decision = row.decision or {}
    assert (row.state, decision["incomplete"]) == ("new", True)
    assert decision["reconcile"]["vulnerability_lookup"] == cve_software.LOOKUP_NO_READER
    async with world.sessions() as session:
        assert await signals.signals_without_opencti_account(session) == 1


async def test_retention_keeps_a_vulnerability_with_no_known_product(world: _World) -> None:
    old = {"last_seen_at": world.now - timedelta(days=91)}
    await world.add(world.signal("EUVD-2026-1", "no_product_named", **old), world.signal("x", "below_scope", **old))
    windows = {"ctem_signal_discarded_days": 30, "ctem_signal_watchlist_days": 90}
    await signal_retention.purge_expired_signals(windows, now=world.now, sessions=world.sessions)
    assert set(await world.reasons()) == {"EUVD-2026-1"}
