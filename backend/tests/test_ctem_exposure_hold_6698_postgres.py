# SPDX-License-Identifier: Apache-2.0

"""#6698 on PostgreSQL: a listed asset is held, then settled or opened by what OpenAEV read on it.

Through the real recording, scope gate and background read: only the organization's profile, its inventory index
and the OpenAEV answers are given. A signal the gate lets through reads ``confirmed`` (case opening is off here).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import exposure_settle, signal_admission, signal_record
from app.services.ctem.scoping import exposure_codes, opening_pause
from app.services.ctem.scoping import exposure_hold as hold
from app.services.ctem.scoping import exposure_read as read
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import listed_assets
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signals as ctem_signals
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
ASSET = "0d2c6f1e-7a55-4a39-9c7e-1b7f3f0c2a11"
OTHER = "5b1e2c3d-1111-4a39-9c7e-1b7f3f0c2a22"
SCAN = "9a9a9a9a-2222-4a39-9c7e-1b7f3f0c2a33"
IP = "203.0.113.7"
INTEGRATION = "integration-1"


@asynccontextmanager
async def _database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[async_sessionmaker[Any], uuid.UUID]]:
    async with scratch_database("ctemexposurehold", tables=ALL_TABLES, extensions=("vector",)) as db:
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.commit()
        yield db.sessions, org.id


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> None:
    async def profile(_db: Any, _org: Any) -> Any:
        return oc.parse_profile(
            {
                "primary_assets": [{"name": "Portal", "criticality": "critical", "asset_names": ["DMZ"]}],
                "assets_exposure": [{"name": "app.example.com", "group": "DMZ", "internet_facing": "yes"}],
                "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
            }
        )

    async def index(*_a: Any, **_k: Any) -> pa.PrimaryAssetIndex:
        return pa.PrimaryAssetIndex()

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def paused(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(opening_pause, "is_on", paused)
    monkeypatch.setattr(exposure_settle, "publish", nothing)


async def _record(sessions: Any, org: uuid.UUID, path: str, external_id: str, evidence: dict[str, Any]) -> None:
    async with sessions() as db:
        row, created = await signal_record.record_signal(
            db,
            organization_id=org,
            signal=ctem_signals.SignalInput(
                trigger_path=path,
                lens="outside",
                source_provider="openaev",
                source_external_id=external_id,
                subject_kind="asset",
                subject_ref="app.example.com",
                subject_label="New internet-facing host app.example.com seen by OpenAEV",
                evidence={**evidence, ctem_signals.INTEGRATION_EVIDENCE: INTEGRATION},
            ),
            recorded_via="listener",
            recorded_by=ctem_signals.SYSTEM_ACTOR,
        )
        await signal_admission.evaluate_after_record(db, row, created=created)
        await db.commit()


async def _list_asset(sessions: Any, org: uuid.UUID, asset_id: str = ASSET, **over: Any) -> None:
    evidence = {
        "event": "asset_created",
        "asset_category": "HOST",
        "hostnames": ["app.example.com"],
        "ips": [IP],
        "internet_facing": True,
    }
    await _record(sessions, org, "surface_drift", asset_id, {**evidence, **over})


def _port(asset_id: str = ASSET, value: str = f"{IP}:443 (http)", protocol: str = "tcp") -> dict[str, Any]:
    return {
        "finding_type": "portscan",
        "finding_value": value,
        "finding_observation": "ACTIVE",
        listeners.FINDING_ASSET_IDS: [asset_id],
        listeners.FINDING_PROTOCOL: protocol,
    }


async def _find_port(sessions: Any, org: uuid.UUID, evidence: dict[str, Any]) -> int:
    async with sessions() as db:
        woken = await exposure_settle.note_port_finding(db, org, "openaev", evidence, integration_id=INTEGRATION)
        await db.commit()
        return len(woken)


async def _signal(sessions: Any, asset_id: str = ASSET) -> CtemSignal:
    async with sessions() as db:
        rows = await db.execute(select(CtemSignal).where(CtemSignal.source_external_id == asset_id))
        row: CtemSignal = rows.scalar_one()
        return row


def _code(row: CtemSignal) -> Any:
    return (row.decision or {}).get("reason_code")


class _OpenAev:
    """The OpenAEV answers of one finished simulation holding one port scan."""

    def __init__(self, message: str, *, status: str = "EXECUTED", title: str = "Nmap - SYN Scan") -> None:
        self.message, self.status, self.title = message, status, title
        self.asset = ASSET
        self.findings: list[dict[str, Any]] = []
        self.calls: list[str] = []

    async def __call__(self, _integration: str, _method: str, path: str, _body: Any) -> Any:
        self.calls.append(path)
        inject = {"inject_id": SCAN, "inject_title": self.title, "inject_content": {}}
        if path.startswith("/api/injects/execution-traces"):
            hit = f"targetId={self.asset}" in path
            return [{"execution_status": self.status, "execution_message": self.message}] if hit else []
        if path.startswith("/api/exercises/"):
            return {"content": [inject], "last": True}
        if path.startswith("/api/findings/injects/"):
            return {"content": self.findings, "last": True}
        if path.startswith("/api/assets/"):
            return {"content": [], "last": True}
        return inject


async def _finish(openaev: _OpenAev) -> int:
    payload = {"_openaev_event": {"event_type": "simulation_finished", "resource_id": "simulation-1"}}
    return await exposure_settle.note_finished_scan(
        "simulation_finished", payload, integration_id=INTEGRATION, reader=openaev
    )


async def test_a_listed_asset_waits_and_a_port_found_later_decides_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        held = await _signal(sessions)
        assert (held.state, _code(held)) == ("to_validate", exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE)

        assert await _find_port(sessions, org, _port()) == 1
        row = await _signal(sessions)
        assert row.state == "confirmed" and row.evidence["ports"] == ["443/tcp"]
        assert str(row.subject_label).endswith(", open on 443/tcp")
        assert await _find_port(sessions, org, _port()) == 0


async def test_a_port_recorded_before_the_asset_is_read_when_it_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _record(sessions, org, "new_exposure", "finding-1", _port())
        await _list_asset(sessions, org)
        row = await _signal(sessions)
        assert row.state == "confirmed" and row.evidence["ports"] == ["443/tcp"]


async def test_a_finding_postgresql_cannot_parse_never_stops_the_read_of_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        await _record(sessions, org, "new_exposure", "finding-1", _port())
        await _record(sessions, org, "new_exposure", "finding-2", _port())
        async with sessions() as db:
            # Written around the ORM, whose serializer would repair the lone surrogate.
            await db.execute(
                text("UPDATE ctem_signals SET evidence = CAST(:raw AS json) WHERE source_external_id = 'finding-2'"),
                {"raw": '{"finding_type": "portscan", "x": "\\ud800"}'},
            )
            await db.commit()
        async with sessions() as db:
            row = (await db.execute(select(CtemSignal).where(CtemSignal.source_external_id == ASSET))).scalar_one()
            row.evidence = {k: v for k, v in row.evidence.items() if k != "ports"}
            assert await hold.stamp_recorded_ports(db, row)
            assert row.evidence["ports"] == ["443/tcp"]


async def test_another_asset_with_the_same_address_stays_held(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _record(sessions, org, "new_exposure", "finding-1", _port(asset_id=OTHER))
        await _list_asset(sessions, org)
        assert await _find_port(sessions, org, _port(asset_id=OTHER)) == 0
        assert (await _signal(sessions)).state == "to_validate"


async def test_a_clean_scan_settles_the_asset_and_a_later_port_wakes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        openaev = _OpenAev(f"{IP} (asset app): host up, no open port")
        assert await _finish(openaev) == 1
        assert await exposure_settle.settle_held(now=NOW, reader=openaev) == {"settled": 1}
        settled = await _signal(sessions)
        assert (settled.state, _code(settled)) == ("discarded", exposure_codes.NO_OPEN_PORT_CODE)
        (result,) = settled.evidence[listed_assets.SCAN_READS]
        assert (result["protocols"], result["ports"], result["wide"]) == (["tcp"], "top 1000", True)

        # Listed again: nothing new was read, so it stays out and keeps its result.
        await _list_asset(sessions, org)
        assert (await _signal(sessions)).state == "discarded"

        assert await _find_port(sessions, org, _port()) == 1
        row = await _signal(sessions)
        assert row.state == "confirmed" and row.evidence["ports"] == ["443/tcp"]
        await _list_asset(sessions, org)
        assert (await _signal(sessions)).evidence["ports"] == ["443/tcp"]


@pytest.mark.parametrize(
    ("message", "status", "title"),
    [
        (f"{IP}: host down or no response", "WARNING", "Nmap - SYN Scan"),
        (f"{IP}: not scanned, the scan timed out", "WARNING", "Nmap - SYN Scan"),
        (f"{IP}: host up, no open port", "EXECUTED", "Nmap - UDP Scan"),
    ],
)
async def test_a_scan_that_proves_nothing_leaves_the_asset_waiting(
    monkeypatch: pytest.MonkeyPatch, message: str, status: str, title: str
) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        openaev = _OpenAev(message, status=status, title=title)
        await _finish(openaev)
        assert await exposure_settle.settle_held(now=NOW, reader=openaev) == {"waiting": 1}
        row = await _signal(sessions)
        assert row.state == "to_validate" and len(row.evidence[listed_assets.SCAN_READS]) == 1
        # Read once: the next pass leaves it alone until a new scan ends or its rest is over.
        assert await exposure_settle.settle_held(now=NOW + timedelta(minutes=30), reader=openaev) == {}


async def test_a_scan_that_counts_an_open_port_opens_the_asset(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        openaev = _OpenAev(f"{IP}: host up, 1 open port", title="Nmap - UDP Scan")
        openaev.findings = [
            {
                "finding_id": "f1",
                "finding_type": "portscan",
                "finding_value": f"{IP}:53 (domain)",
                "finding_assets": [{"asset_id": ASSET, "asset_name": "app"}],
            }
        ]
        await _finish(openaev)
        assert await exposure_settle.settle_held(now=NOW, reader=openaev) == {"open": 1}
        row = await _signal(sessions)
        assert row.state == "confirmed" and row.evidence["ports"] == ["53/udp"]


@pytest.mark.parametrize("settled_first", [False, True])
async def test_an_open_port_with_no_name_yet_is_said_until_the_scan_is_read_again(
    monkeypatch: pytest.MonkeyPatch, settled_first: bool
) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        if settled_first:
            clean = {"inject_id": "clean", "result": read.NONE_OPEN, "wide": True, "count": 1000, "protocols": ["tcp"]}
            await _list_asset(sessions, org, **{listed_assets.SCAN_READS: [clean]})
            assert (await _signal(sessions)).state == "discarded"
        openaev = _OpenAev(f"{IP}: host up, 1 open port")
        await _finish(openaev)
        assert await exposure_settle.settle_held(now=NOW, reader=openaev) == {"waiting": 1}
        row = await _signal(sessions)
        assert (row.state, _code(row)) == ("to_validate", exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE)
        assert (row.decision or {})["reason_params"] == {"open_port": "unnamed"}

        assert await exposure_settle.settle_held(now=NOW + timedelta(minutes=11), reader=openaev) == {"open": 1}
        assert (await _signal(sessions)).state == "confirmed"


async def test_a_scan_of_other_assets_or_an_unread_one_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        openaev = _OpenAev(f"{IP}: host up, no open port")
        openaev.asset = OTHER
        await _finish(openaev)
        assert await exposure_settle.settle_held(now=NOW, reader=openaev) == {"waiting": 1}
        row = await _signal(sessions)
        assert row.state == "to_validate" and read.due_scans(row.evidence) == []

        async def silent(*_a: Any) -> None:
            return None

        await _finish(openaev)
        later = NOW + timedelta(hours=1)
        assert await exposure_settle.settle_held(now=later, reader=silent) == {"waiting": 1}
        assert read.due_scans((await _signal(sessions)).evidence) == [SCAN]


async def test_the_row_of_a_listed_asset_follows_what_was_read_on_it(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {"source_provider": "openaev", "trigger_path": "surface_drift", "external_id": ASSET}

    async def flagged(sessions: Any, org: uuid.UUID) -> bool:
        findings = [dict(listing), {"source_provider": "shodan", "trigger_path": "new_exposure", "external_id": "x"}]
        async with sessions() as db:
            await hold.flag_listed(db, org, findings)
        assert "listed_only" not in findings[1]
        return bool(findings[0].get("listed_only"))

    async with _database(monkeypatch) as (sessions, org):
        await _list_asset(sessions, org)
        assert await flagged(sessions, org) is True
        await _record(sessions, org, "new_exposure", "finding-1", _port(asset_id=OTHER))
        assert await flagged(sessions, org) is True
        # The port finding alone is enough: the signal of an open case is not written again.
        await _record(sessions, org, "new_exposure", "finding-2", _port())
        assert await flagged(sessions, org) is False
