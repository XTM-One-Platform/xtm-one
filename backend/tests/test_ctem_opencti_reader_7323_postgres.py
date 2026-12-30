# SPDX-License-Identifier: Apache-2.0

"""#7323 on PostgreSQL: a signal is read with an account that can read OpenCTI, and never waits for an absent module."""

from __future__ import annotations

import itertools
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.opencti import cve_reads, threat_reads
from app.models.ctem_signal import CtemSignal
from app.models.ctem_signal_source import CtemSignalSource
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.models.user import User
from app.services.ctem.assets import cve_software
from app.services.ctem.core import module_account, product_credentials
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals
from app.services.health import platform_checks as checks
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

URL = "https://opencti.example.com"
PROFILE = {
    "software": [{"product": "nginx"}],
    "assets_exposure": [{"name": "shop.example.com", "internet_facing": "yes", "products": ["nginx"]}],
}
#: The refusal check as the application runs it; ``conftest`` turns it off for every other test.
REFUSED = cve_software._refused


class _World:
    def __init__(self, sessions: Any, now: datetime) -> None:
        self.sessions, self.now = sessions, now
        self.org = uuid.uuid4()
        #: Whose reads OpenCTI answered, the accounts it does not know, and whether it answers at all.
        self.read_as: list[str] = []
        self.refused: set[str] = set()
        self.down = False

    async def add(self, *rows: Any) -> None:
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def user(self, name: str, role: str = "user") -> uuid.UUID:
        person = User(id=uuid.uuid4(), email=f"{name}@example.com", full_name=name, role=role, is_active=True)
        await self.add(person)
        return person.id

    async def connect(self, provider: str, owner: uuid.UUID | None = None) -> uuid.UUID:
        found = Integration(
            id=uuid.uuid4(),
            provider=provider,
            name=provider,
            auth_type="platform_managed",
            status="connected",
            is_company_managed=True,
            user_id=owner,
        )
        await self.add(found)
        return found.id

    async def disconnect(self, provider: str) -> None:
        async with self.sessions() as session:
            await session.execute(
                update(Integration).where(Integration.provider == provider).values(status="disconnected")
            )
            await session.commit()

    async def listener(self, integration: uuid.UUID, run_as: uuid.UUID, *, enabled: bool = True) -> None:
        await self.add(
            CtemSignalSource(
                provider="opencti", kind="listener", integration_id=integration, run_as_user_id=run_as, enabled=enabled
            )
        )

    def signal(self, n: int, source: str = "opencti", integration: uuid.UUID | None = None, **kw: Any) -> CtemSignal:
        cve = f"CVE-2026-{10000 + n}"
        evidence: dict[str, Any] = {"cve": cve, **kw.pop("evidence", {})}
        if integration is not None:
            evidence |= {
                signals.INTEGRATION_EVIDENCE: str(integration),
                signals.SOURCE_KEY_EVIDENCE: "opencti:listener",
            }
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "organization_id": self.org,
            "trigger_path": "new_vulnerability",
            "lens": "world",
            "source_provider": source,
            "subject_kind": "vulnerability",
            "subject_ref": cve,
            "dedupe_key": f"{source}:{n}",
            "evidence": evidence,
            "state": "new",
            "decision": None,
            "recorded_via": "listener",
            "recorded_by": "system",
            "created_at": self.now - timedelta(days=1),
            "updated_at": self.now - timedelta(days=1),
            "gate_attempted_at": self.now - timedelta(days=1),
            **kw,
        }
        return CtemSignal(**values)

    def threat(self, integration: uuid.UUID) -> CtemSignal:
        threat = str(uuid.uuid4())
        return self.signal(
            900,
            integration=integration,
            trigger_path="relevant_threat",
            subject_kind="threat",
            subject_ref=threat,
            source_external_id=threat,
            evidence={"stix_type": "intrusion-set", "opencti_id": threat},
        )

    async def recheck(self, *, after: timedelta = timedelta(0), **kw: Any) -> dict[str, int]:
        cve_software._access_memo.clear()
        cve_software._cve_cache.clear()
        async with self.sessions() as session:
            counts = await store.recheck_new(session, now=self.now + after, **kw)
            await session.commit()
            return counts

    async def rows(self) -> list[CtemSignal]:
        async with self.sessions() as session:
            return list((await session.execute(select(CtemSignal).order_by(CtemSignal.dedupe_key))).scalars())

    async def wait(self) -> dict[str, Any] | None:
        async with self.sessions() as session:
            return await signals.opencti_wait(session, organization_id=self.org)

    async def finding(self) -> bool:
        async with self.sessions() as session:
            [found] = await checks.ctem_reader_missing(session, self.now)
            return found.failing


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    now = datetime.now(UTC)
    async with scratch_database("reader7323", tables=ALL_TABLES, extensions=("vector",)) as db:
        built = _World(db.sessions, now)
        await built.add(Organization(id=built.org, name="A", role="primary", relationship=None))
        await built.add(
            OrganizationProfileRecord(
                organization_id=built.org,
                revision=2,
                profile={},
                source="form",
                created_at=now - timedelta(days=9),
                updated_at=now - timedelta(days=9),
            )
        )

        async def profile(_db: Any, _org: Any) -> Any:
            return oc.parse_profile(PROFILE)

        async def creds(_db: Any, user_id: Any, _module: str, **_kw: Any) -> tuple[str, dict[str, str]]:
            # A platform-managed connection signs a token for anybody: only OpenCTI knows who has an account.
            return URL, {"Authorization": f"Bearer {user_id}"}

        async def whoami(_module: str, _url: str, token: str) -> str:
            if built.down:
                return "unknown"
            return "missing" if token in built.refused else "present"

        def answer(found: Any) -> Any:
            async def read(_client: Any, _url: str, headers: Any, asked: Any, *_a: Any, **_kw: Any) -> Any:
                built.read_as.append(str(headers["Authorization"]).removeprefix("Bearer "))
                return None if built.down else found(asked)

            return read

        async def allowed(_headers: Any, _query: str) -> None:
            return None

        monkeypatch.setattr(store, "_profile", profile)
        monkeypatch.setattr(product_credentials, "user_creds", creds)
        monkeypatch.setattr(cve_software, "_refused", REFUSED)
        monkeypatch.setattr(module_account, "probe_identity", whoami)
        monkeypatch.setattr("app.integrations.providers.opencti.capabilities.unsent_reason", allowed)
        monkeypatch.setattr(
            cve_reads, "read_cves_bulk", answer(lambda cves: {c.upper(): (["nginx"], []) for c in cves})
        )
        monkeypatch.setattr(cve_reads, "read_scores_bulk", answer(lambda cves: {c.upper(): [] for c in cves}))
        monkeypatch.setattr(cve_reads, "read_cve_software", answer(lambda _cves: ["nginx"]))
        monkeypatch.setattr(cve_reads, "read_cve_scores", answer(lambda _cves: (None, None, False, None)))
        monkeypatch.setattr(cve_reads, "read_cve_fixes", answer(lambda _cves: ((), "none")))
        monkeypatch.setattr(threat_reads, "read_threat_software", answer(lambda _threat: ["nginx"]))
        yield built


def _decided(rows: list[CtemSignal]) -> bool:
    return all(r.state != "new" and (r.decision or {}).get("incomplete") is not True for r in rows)


def _lookup(row: CtemSignal, key: str = "cve_lookup") -> Any:
    return ((row.decision or {}).get("reconcile") or {}).get(key)


@pytest.mark.parametrize("opencrq", ["absent", "no sync", "sync disabled"])
async def test_a_listener_run_as_user_reads_without_any_opencrq_sync(world: _World, opencrq: str) -> None:
    run_as = await world.user("listener")
    octi = await world.connect("opencti")
    await world.listener(octi, run_as)
    if opencrq != "absent":
        await world.connect("opencrq")
    if opencrq == "sync disabled":
        await world.add(
            OrganizationContextSync(
                section="primary_assets", source="opencrq", frequency="daily", enabled=False, owner_user_id=run_as
            )
        )
    await world.add(world.signal(1, integration=octi), world.threat(octi))
    await world.recheck()
    rows = await world.rows()
    assert _decided(rows)
    assert {_lookup(r) or _lookup(r, "threat_lookup") for r in rows} >= {"read"}
    assert set(world.read_as) == {str(run_as)}
    assert await world.wait() is None and not await world.finding()


async def test_a_signal_of_another_source_is_read_while_the_listener_is_off(world: _World) -> None:
    off, admin = await world.user("off"), await world.user("admin", role="admin")
    octi = await world.connect("opencti")
    await world.listener(octi, off, enabled=False)
    world.refused = {str(off)}
    await world.add(world.signal(1, "defender"))
    await world.recheck()
    assert _decided(await world.rows())
    assert set(world.read_as) == {str(admin)}


async def test_a_refused_identity_gives_way_to_the_next_and_the_sync_owner_comes_last(world: _World) -> None:
    first, second, owner = await world.user("first"), await world.user("second", role="admin"), await world.user("own")
    octi = await world.connect("opencti")
    await world.listener(octi, first)
    await world.add(
        OrganizationContextSync(
            section="primary_assets", source="opencrq", frequency="daily", enabled=True, owner_user_id=owner
        )
    )
    row = world.signal(1, integration=octi)
    for refused, reader in (((), first), ((first,), second), ((first, second), owner)):
        world.refused, world.read_as = {str(u) for u in refused}, []
        cve_software._access_memo.clear()
        async with world.sessions() as session:
            assert await store._opencti_reader(session, row) == reader
            assert await store.default_scenario_reader(session) == owner


async def test_no_account_is_said_as_such_and_an_outage_as_an_outage(world: _World) -> None:
    run_as = await world.user("listener")
    octi = await world.connect("opencti")
    await world.listener(octi, run_as)
    world.refused = {str(run_as)}
    await world.add(world.signal(1, integration=octi))
    await world.recheck()
    [row] = await world.rows()
    assert row.state == "new" and _lookup(row) in cve_software.ACCOUNT_LOOKUPS and world.read_as == []
    waiting = await world.wait()
    assert waiting is not None and (waiting["count"], waiting["no_account"]) == (0, 1)
    assert waiting["no_account_since"] and waiting["since"] is None
    assert await world.finding()

    world.refused, world.down = set(), True
    await world.recheck(after=timedelta(hours=3))
    [row] = await world.rows()
    assert row.state == "new" and _lookup(row) == "OpenCTI did not answer"
    waiting = await world.wait()
    assert waiting is not None and (waiting["count"], waiting["no_account"]) == (1, 0)
    assert not await world.finding()

    world.down = False
    await world.recheck(after=timedelta(hours=6))
    assert _decided(await world.rows()) and await world.wait() is None


@pytest.mark.parametrize(
    "modules", [m for n in range(4) for m in itertools.combinations(("opencti", "openaev", "opencrq"), n)]
)
async def test_a_scanner_signal_is_decided_with_any_modules(
    world: _World, modules: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    await world.user("admin", role="admin")
    for module in modules:
        await world.connect(module)
    named = {"assets": ["shop.example.com"], "software": ["nginx"]}
    await world.add(
        world.signal(1, "defender"),
        world.signal(2, "defender", evidence=named),
        world.signal(3, "defender", evidence={**named, "running_version": "1.24.0", "fixed_version": "1.26.0"}),
    )
    await world.recheck()
    rows = await world.rows()
    assert _decided(rows)
    assert _lookup(rows[0]) == ("read" if "opencti" in modules else gate.LOOKUP_NOT_CONNECTED)
    assert await world.wait() is None and not await world.finding()
    assert [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")] == []


async def test_connecting_opencti_decides_again_and_disconnecting_it_ends_the_wait(world: _World) -> None:
    await world.user("admin", role="admin")
    await world.add(world.signal(1, "defender"))
    await world.recheck()
    [row] = await world.rows()
    assert row.state == "to_validate" and _lookup(row) == gate.LOOKUP_NOT_CONNECTED

    async def retry() -> CtemSignal:
        cve_software._access_memo.clear()
        async with world.sessions() as session:
            await store.recheck_lookup_failed(session, now=world.now + timedelta(days=1))
            await session.commit()
        [found] = await world.rows()
        return found

    assert _lookup(await retry()) == gate.LOOKUP_NOT_CONNECTED and world.read_as == []
    await world.connect("opencti")
    row = await retry()
    assert _lookup(row) == "read" and row.decision["reason_code"] != "subject_unresolved"

    world.down = True
    await world.add(world.signal(2, "defender"))
    await world.recheck()
    assert (await world.rows())[1].state == "new"
    await world.disconnect("opencti")
    assert await world.wait() is None
    await world.recheck(after=timedelta(hours=3))
    row = (await world.rows())[1]
    assert row.state != "new" and _lookup(row) == gate.LOOKUP_NOT_CONNECTED


async def test_the_waiting_backlog_drains_over_its_passes(world: _World) -> None:
    run_as = await world.user("listener")
    octi = await world.connect("opencti")
    await world.listener(octi, run_as)
    waited: dict[str, Any] = {
        "incomplete": True,
        "waiting_for": store.WAITING_FOR_OPENCTI,
        "waiting_since": (world.now - timedelta(days=10)).isoformat(),
        "lookup_attempts": 187,
        "reconcile": {"cve_lookup": "no reader"},
    }
    await world.add(*(world.signal(n, integration=octi, decision=waited) for n in range(1021)))
    passes = 0
    while any(r.state == "new" for r in await world.rows()):
        passes += 1
        assert passes <= 60
        async with world.sessions() as session:
            await store.drain_new(session, now=world.now + timedelta(minutes=3 * passes))
    assert _decided(await world.rows())
    assert set(world.read_as) == {str(run_as)}
    # Bulk reads: far fewer calls than signals.
    assert len(world.read_as) < 1021
