# SPDX-License-Identifier: Apache-2.0

"""#6685 on PostgreSQL: a case closed as not relevant holds the devices it covered, or a settled score.

The closed cases, their members and the inventory are real rows; the case opens through ``open_from_signal``.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource
from app.services.ctem.assets import identifier_index
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.cases import settled_recheck as recheck
from app.services.ctem.scoping import case_relevance, opening_pause
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
CVE, OTHER = "CVE-2026-1001", "CVE-2026-1002"
BELOW = {"running_version": "1.2.0", "fixed_version": "1.4.0"}
ASSETS = ("srv-a", "LAP-B.corp.example", "lap-c", "lap-d")
_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "a6703casehold1_ctem_signals_case_hold_index.py"
)


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID) -> None:
        self.sessions, self.org, self.unreadable = sessions, org, False

    def signal(self, *hosts: str, kev: bool = False, cve: str = CVE, **over: Any) -> CtemSignal:
        """A confirmed signal on *cve* naming *hosts*."""
        evidence = {"cve_id": cve, "cvss": 7.8, "epss": 0.02, **({"kev": True} if kev else {})}
        evidence |= {"hostnames": list(hosts)} if hosts else {}
        values: dict[str, Any] = {
            "organization_id": self.org,
            "trigger_path": "new_vulnerability",
            "lens": "inside",
            "source_provider": "opencti",
            "subject_kind": "vulnerability",
            "subject_ref": cve,
            "subject_label": cve,
            "dedupe_key": uuid.uuid4().hex,
            "state": "confirmed",
            "decision": {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}},
            "recorded_via": "listener",
            "recorded_by": "system",
            "updated_at": NOW - timedelta(days=1),
            "gate_attempted_at": NOW - timedelta(days=1),
        }
        values["evidence"] = evidence | over.pop("evidence", {})
        return CtemSignal(**{**values, **over})

    async def closed(
        self,
        *hosts: str,
        settled: bool | None = False,
        kev: bool = False,
        kind: str = "not_relevant",
        days: int = 2,
        cve: str = CVE,
        **member: Any,
    ) -> uuid.UUID:
        """A resolved case on *cve* whose one member named *hosts*, scored 45 against 50."""
        record: dict[str, Any] = {"score": 45, "bar": 50, "relevant": False}
        if settled is not None:
            record["below_bar_settled"] = settled
        at = NOW - timedelta(days=days)
        async with self.sessions() as session:
            case = CtemCase(
                organization_id=self.org,
                vertical="cyber",
                title=f"Patch {cve}",
                remediation_kind="patch",
                keys=[f"patch:vulnerability/{cve.lower()}"],
                state="resolved",
                state_since=at,
                resolution_kind=kind,
            )
            session.add(case)
            await session.flush()
            session.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor="agent",
                    kind=case_relevance.RELEVANCE_KIND,
                    at=at,
                    evidence=json.dumps(record),
                )
            )
            session.add(self.signal(*hosts, kev=kev, cve=cve, case_id=case.id, **{"state": "case_opened", **member}))
            await session.commit()
            return case.id

    async def open(self, signal: CtemSignal) -> CtemCase | None:
        async with self.sessions() as session:
            session.add(signal)
            await session.flush()
            case = await case_open.open_from_signal(session, signal, now=NOW)
            await session.commit()
            return case

    async def held_before(self, *signals: CtemSignal) -> None:
        """*signals* held on the settled reason, as decided before #6685."""
        async with self.sessions() as session:
            for signal in signals:
                signal.state = "watchlist"
                signal.decision = {"outcome": "watchlist", "state": "watchlist", "reason_code": "settled_not_relevant"}
                session.add(signal)
            await session.commit()

    async def recheck(self, after: float = 0.0) -> dict[str, int]:
        async with self.sessions() as session:
            return await recheck.recheck_settled_holds(session, now=NOW + timedelta(seconds=after))

    async def count(self, model: Any, *where: Any) -> int:
        async with self.sessions() as session:
            return int(await session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with scratch_database("settled6685", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.flush()
            for name in ASSETS:
                asset = OrganizationAsset(
                    organization_id=org, canonical_key=uuid.uuid4().hex, name=name, name_key=name.lower(), fields={}
                )
                session.add(asset)
                await session.flush()
                session.add(
                    OrganizationAssetSource(
                        organization_id=org,
                        asset_id=asset.id,
                        source="scanner",
                        external_id=uuid.uuid4().hex,
                        identifiers={"hostname": [name.split(".")[0].lower()], "fqdn": [name.lower()]},
                        last_seen_at=NOW,
                    )
                )
            await session.commit()
        built = _World(db.sessions, org)

        async def index(organization_id: uuid.UUID) -> Any:
            if built.unreadable:
                return None
            async with db.sessions() as session:
                return await asset_store.identifier_index(session, organization_id)

        async def yes(*_a: Any, **_k: Any) -> bool:
            return True

        monkeypatch.setattr(identifier_index, "held_identifier_index", index)
        monkeypatch.setattr(opening_pause, "is_on", yes)
        monkeypatch.setattr(opening_budget, "take_opening_token", yes)
        monkeypatch.setattr(recheck, "_rest", [0.0])
        yield built


def _decision(signal: CtemSignal) -> dict[str, Any]:
    return signal.decision or {}


def _code(signal: CtemSignal) -> Any:
    return _decision(signal).get("reason_code")


# ── the score is not settled ────────────────────────────────────────────


@pytest.mark.parametrize("hosts", [("lap-c", "lap-d"), ("srv-a", "lap-c")], ids=["others", "one member, one other"])
async def test_another_device_opens(world: _World, hosts: tuple[str, ...]) -> None:
    """The subject of both signals is the CVE: only the devices tell them apart."""
    await world.closed("srv-a")
    assert await world.open(world.signal(*hosts)) is not None


async def test_the_same_device_is_held_under_its_other_name(world: _World) -> None:
    case = await world.closed("lap-b")
    signal = world.signal("LAP-B.corp.example")
    assert await world.open(signal) is None
    assert signal.state == "watchlist" and _code(signal) == "not_relevant_same_devices"
    assert "relevance bar" not in _decision(signal)["reason"]
    assert await world.count(CtemCaseEvent, CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "signal") == 1


async def test_a_new_fact_on_the_same_device_opens(world: _World) -> None:
    await world.closed("srv-a")
    assert await world.open(world.signal("srv-a", kev=True)) is not None


async def test_a_signal_naming_no_device(world: _World) -> None:
    await world.closed("srv-a")
    assert await world.open(world.signal()) is not None


async def test_a_signal_naming_no_device_is_held_by_a_member_that_named_none(world: _World) -> None:
    await world.closed()
    signal = world.signal()
    assert await world.open(signal) is None
    assert _code(signal) == "not_relevant_same_devices"


async def test_two_closes_in_a_row_cover_both_devices(world: _World) -> None:
    await world.closed("srv-a", days=5)
    await world.closed("lap-b", days=2)
    for host in ("srv-a", "lap-b"):
        assert await world.open(world.signal(host)) is None


async def test_a_close_older_than_another_resolution_covers_nothing(world: _World) -> None:
    await world.closed("srv-a", days=9)
    await world.closed("srv-a", days=5, kind="fixed")
    await world.closed("lap-b", days=2)
    assert await world.open(world.signal("srv-a")) is not None


async def test_the_inventory_not_read_decides_nothing(world: _World) -> None:
    case = await world.closed("srv-a")
    world.unreadable = True
    signal = world.signal("lap-c")
    assert await world.open(signal) is None
    assert signal.state == "confirmed" and signal.case_id is None
    assert await world.count(CtemCaseEvent, CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "signal") == 0
    world.unreadable = False
    async with world.sessions() as session:
        again = await session.get(CtemSignal, signal.id)
        assert again is not None and await case_open.open_from_signal(session, again, now=NOW) is not None


async def test_several_new_devices_of_one_flaw_give_one_case(world: _World) -> None:
    await world.closed("srv-a")
    for host in ("lap-b", "lap-c", "lap-d"):
        await world.open(world.signal(host))
    assert await world.count(CtemCase, CtemCase.state != "resolved") == 1


# ── the score is settled, or the record does not say ────────────────────


@pytest.mark.parametrize("settled", [True, None], ids=["settled", "no flag"])
@pytest.mark.parametrize("deleted", [False, True], ids=["", "device deleted"])
async def test_a_settled_score_holds_other_devices(world: _World, settled: bool | None, deleted: bool) -> None:
    """Not known exploited: the score stays below the bar even exposed, whatever the reason of the close."""
    await world.closed("gone-host" if deleted else "srv-a", settled=settled)
    signal = world.signal("lap-c", evidence=BELOW)
    assert await world.open(signal) is None
    assert _code(signal) == "settled_not_relevant"


async def test_a_known_exploited_flaw_with_no_version_read_is_held(world: _World) -> None:
    await world.closed("srv-a", settled=True, kev=True)
    signal = world.signal("lap-c", kev=True)
    assert await world.open(signal) is None
    assert _code(signal) == "settled_not_relevant" and _decision(signal)["reason_params"]["known_exploited"] == 1


def _hop(asset: str, verified: bool) -> dict[str, Any]:
    return {"asset": asset, "software": "agent" if verified else "", "match": "", "version_verified": verified}


@pytest.mark.parametrize(("verified", "opens"), [("lap-b", True), ("srv-a", False)])
async def test_a_known_exploited_flaw_opens_on_a_version_verified_on_another_device(
    world: _World, verified: str, opens: bool
) -> None:
    await world.closed("srv-a", settled=True, kev=True)
    signal = world.signal("srv-a", "lap-b", kev=True)
    hops = [_hop(name, name == verified) for name in ("srv-a", "lap-b")]
    signal.decision = {**(signal.decision or {}), "reconcile": {"assets": [], "primary_assets": hops}}
    assert (await world.open(signal) is not None) is opens


async def test_a_version_read_in_the_evidence_opens_when_no_hop_names_a_software(world: _World) -> None:
    await world.closed("srv-a", settled=True, kev=True)
    signal = world.signal("lap-b", "lap-c", kev=True, evidence=BELOW)
    hops = [_hop("LAP-B.corp.example", False), _hop("lap-c", False)]
    signal.decision = {**(signal.decision or {}), "reconcile": {"assets": ["lap-c"], "primary_assets": hops}}
    assert await world.open(signal) is not None


# ── several CVEs ────────────────────────────────────────────────────────


async def test_two_cves_held_for_two_reasons(world: _World) -> None:
    first = await world.closed("srv-a", settled=True)
    second = await world.closed("lap-c", settled=False, cve=OTHER)

    def both(host: str) -> CtemSignal:
        names: dict[str, Any] = {"subject_kind": "asset", "subject_ref": host, "subject_label": host}
        return world.signal(host, evidence={"cve_id": None, "cves": [CVE, OTHER]}, **names)

    signal = both("lap-c")
    assert await world.open(signal) is None
    assert _code(signal) == "not_relevant_several_cases"
    reason = _decision(signal)["reason"]
    assert f"settled below the relevance bar on resolved case {first}" in reason
    assert f"the devices resolved case {second} closed" in reason
    assert await world.open(both("lap-d")) is not None


# ── the holds decided before ────────────────────────────────────────────


async def _confirm(_db: Any, row: Any, **_k: Any) -> Any:
    row.state = "confirmed"
    row.decision = {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}}
    return None


async def test_the_pass_reads_each_old_hold_once(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    async def decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        sent.append([row.evidence["hostnames"][0] for row in rows])
        for row in rows:
            await _confirm(_db, row)
        return {"confirmed": len(rows)}

    monkeypatch.setattr(store, "_decide_again", decide)
    case = await world.closed("srv-a")
    member, other = world.signal("srv-a"), world.signal("lap-c")
    await world.held_before(member, other)
    assert await world.recheck() == {"still_held": 1, "confirmed": 1}
    assert sent == [["lap-c"]]
    async with world.sessions() as session:
        again = await session.get(CtemSignal, member.id)
        assert again is not None and again.decision is not None
        assert again.state == "watchlist" and again.decision["reason_code"] == "not_relevant_same_devices"
        before = (again.updated_at, again.gate_attempted_at)
    # No event on the closed case, and nothing left to read.
    assert await world.count(CtemCaseEvent, CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "signal") == 0
    assert await world.recheck(after=600) == {}
    async with world.sessions() as session:
        again = await session.get(CtemSignal, member.id)
        assert again is not None and (again.updated_at, again.gate_attempted_at) == before


async def test_a_run_sends_back_a_bounded_number(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def decide(_db: Any, rows: list[Any], **_k: Any) -> dict[str, int]:
        for row in rows:
            await _confirm(_db, row)
        return {"confirmed": len(rows)}

    monkeypatch.setattr(store, "_decide_again", decide)
    monkeypatch.setattr(recheck, "OPEN_MAX", 2)
    await world.closed("srv-a")
    await world.held_before(*(world.signal(host) for host in ("lap-b", "lap-c", "lap-d")))
    assert await world.recheck() == {"deferred": 1, "confirmed": 2}
    assert not recheck.settled_recheck_due()
    assert await world.recheck(after=600) == {"confirmed": 1}


async def test_the_pass_waits_for_the_inventory(world: _World) -> None:
    await world.closed("srv-a")
    await world.held_before(world.signal("lap-c"))
    world.unreadable = True
    assert await world.recheck() == {"deferred": 1}
    assert await world.recheck(after=10) == {}
    assert await world.recheck(after=300) == {"deferred": 1}


async def test_the_revision_builds_the_index_the_model_declares_and_the_selection_reads_it() -> None:
    spec = importlib.util.spec_from_file_location("a6703casehold1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def run(sync_conn: Any, step: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with scratch_database("settled6685mig", tables=[Base.metadata.tables["ctem_signals"]]) as db:

        async def after(step: Any = None) -> str | None:
            async with db.engine.connect() as conn:
                if step is not None:
                    await conn.run_sync(run, step)
                definition = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_case_hold'")
                found: str | None = await conn.scalar(definition)
                return found

        declared = await after()
        assert declared is not None and "hold_rule" in declared
        assert await after(revision.downgrade) is None
        assert await after(revision.upgrade) == declared
        assert await after(revision.upgrade) == declared  # idempotent
        statement = recheck.settled_holds_select(datetime.now(UTC), 50)
        sql = str(statement.compile(db.engine, compile_kwargs={"literal_binds": True}))
        async with db.sessions() as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await session.execute(text(f"EXPLAIN {sql}".replace(":", "\\:")))).scalars())
        assert "ix_ctem_signals_case_hold" in plan
