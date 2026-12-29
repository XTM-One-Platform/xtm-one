"""#4026: a drift on a host the inventory declares by then opens no case, and its open case closes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import RESOLUTION_KINDS, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import case_open, case_topics, observed_hosts
from app.services.ctem.scoping import open_cases, pending_events
from app.services.ctem.surface import attack_surface as surface

NOW = datetime(2026, 12, 6, 6, 0, tzinfo=UTC)
#: A session double for the pure paths: the inventory read is stubbed, nothing touches the database.
NO_DB = cast(AsyncSession, object())
HOST = "kibana.tenant.corp.example"
KEY = f"surface_drift:attack_surface:{HOST}:new_host"


def _asset(name: str, *, owner: str = "", source: str = "openaev", ip: list[str] | None = None) -> Any:
    return SimpleNamespace(
        name=name, external_id="", fqdn="", hostname="", ip=ip or [], asset_owner=owner, source=source
    )


def _index(*assets: Any) -> Any:
    return observed_hosts.declared_hosts(SimpleNamespace(owned_domains=["corp.example"], assets_exposure=list(assets)))


def _signal(**kw: Any) -> Any:
    base = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "trigger_path": "surface_drift",
        "dedupe_key": KEY,
        "subject_ref": HOST,
        "evidence": {"ips": ["203.0.113.35"]},
        "state": "confirmed",
        "decision": {"outcome": "case", "reason": "a host neither declared nor seen by an earlier pass"},
        "updated_at": None,
        "case_id": None,
    }
    return SimpleNamespace(**{**base, **kw})


# ── the rule, pure ──────────────────────────────────────────────────────


def test_only_a_new_host_drift_of_the_pass_is_read() -> None:
    assert drift.is_new_host_drift(_signal())
    assert not drift.is_new_host_drift(_signal(dedupe_key=f"surface_drift:attack_surface:{HOST}:port:443/tcp"))
    assert not drift.is_new_host_drift(_signal(trigger_path="new_exposure"))


def test_the_record_is_named_with_its_source_and_owner() -> None:
    record = drift.declared_record(_index(_asset(HOST, owner="web team")), _signal())
    assert record == {"name": HOST, "source": "openaev", "matched_on": "name", "owner": "web team"}
    assert drift.describe(record) == f"record {HOST} (source openaev, owner web team)"


def test_a_host_declared_by_its_address_is_declared() -> None:
    record = drift.declared_record(_index(_asset("kibana-vm", ip=["203.0.113.35"])), _signal())
    assert record is not None and record["matched_on"] == "ip"


def test_an_undeclared_host_names_no_record() -> None:
    assert drift.declared_record(_index(_asset("other.corp.example")), _signal()) is None


def test_a_baseline_re_raise_never_says_seen_by_no_earlier_pass() -> None:
    row = surface.Baseline(host=HOST, ports=("443/tcp",), last_seen_at=NOW, signalled=(), ip="203.0.113.35")
    found = surface.baseline_drift(row, {}, ["corp.example"], [])
    assert found is not None
    assert "earlier pass" not in found.reason and found.reason == surface.REARM_NEW_HOST_REASON
    held = surface.held_findings(
        surface.Baseline(
            host=HOST, ports=("443/tcp",), last_seen_at=NOW, signalled=(surface.REARM_NEW_HOST,), ip="203.0.113.35"
        ),
        {},
    )
    assert [f.reason for f in held] == [surface.REARM_NEW_HOST_REASON]


def test_the_resolution_kind_is_a_known_one_and_never_a_proof_of_no_exposure() -> None:
    assert drift.RESOLUTION in RESOLUTION_KINDS and drift.RESOLUTION != "not_exposed"


# ── at decision time ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_declared_host_is_discarded_at_decision_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(_asset(HOST, owner="web team"))

    monkeypatch.setattr(drift, "declared_index", index)
    signal = _signal()
    assert await drift.drop_if_declared(NO_DB, signal, now=NOW) is True
    assert signal.state == "discarded"
    decision = signal.decision
    assert decision["outcome"] == "discarded" and decision["reason_code"] == drift.REASON_CODE
    assert decision["reason_params"]["name"] == HOST and "owner web team" in decision["reason"]


@pytest.mark.asyncio
async def test_an_undeclared_host_and_a_failed_read_keep_the_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(_db: object, _org: object) -> Any:
        return _index()

    monkeypatch.setattr(drift, "declared_index", none)
    signal = _signal()
    assert await drift.drop_if_declared(NO_DB, signal, now=NOW) is False
    assert signal.state == "confirmed"

    async def broken(_db: object, _org: object) -> Any:
        raise RuntimeError("records unreadable")

    monkeypatch.setattr(drift, "declared_index", broken)
    assert await drift.drop_if_declared(NO_DB, signal, now=NOW) is False
    assert signal.state == "confirmed"


@pytest.mark.asyncio
async def test_the_opener_opens_no_case_for_a_declared_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import opening_pause

    async def on(_db: object, _vertical: str) -> bool:
        return True

    async def declared(_db: object, signal: Any, **_k: object) -> bool:
        signal.state = "discarded"
        return True

    monkeypatch.setattr(opening_pause, "is_on", on)
    monkeypatch.setattr(drift, "drop_if_declared", declared)
    signal = _signal()
    assert await case_open.open_from_signal(NO_DB, signal, now=NOW) is None
    assert signal.state == "discarded"


# ── after opening, on PostgreSQL ────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemdriftdeclared", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _drift_case(session: Any, org: uuid.UUID, host: str = HOST) -> tuple[CtemCase, CtemSignal]:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=f"Review the undeclared host {host}",
        remediation_kind="manual",
        keys=[f"manual:asset/{host}"],
        pinned_issues=[],
        state="waiting_decision",
        trigger_path="surface_drift",
        validations=[],
    )
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org,
        trigger_path="surface_drift",
        lens="outside",
        source_provider="shodan",
        subject_kind="asset",
        subject_ref=host,
        dedupe_key=f"surface_drift:attack_surface:{host}:new_host",
        state="case_opened",
        case_id=case.id,
        evidence={"ips": ["203.0.113.35"]},
        recorded_via="listener",
        recorded_by="system",
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    return case, signal


def _state(case: CtemCase | None) -> str:
    assert case is not None
    return case.state


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _declared_hosts(monkeypatch: pytest.MonkeyPatch, *assets: Any, holds: bool = False) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(*assets)

    async def gate(_db: object, _case: object) -> bool:
        return holds

    monkeypatch.setattr(drift, "declared_index", index)
    monkeypatch.setattr(retire, "_gate_holds", gate)


@pytest.mark.integration
async def test_a_drift_case_on_a_host_declared_since_resolves_with_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declared_hosts(monkeypatch, _asset(HOST, owner="web team"))
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _ = await _drift_case(session, org)
            other, _ = await _drift_case(session, org, host="unknown.corp.example")
            await session.commit()
            ids = (case.id, other.id)
        async with sessions() as session:
            events = pending_events.PendingEvents()
            assert await drift.close_declared_drift_cases(session, events=events, now=NOW) == 1
            await session.commit()
            assert [name for name, _, _ in events.items] == [case_topics.CASE_RESOLVED]
        async with sessions() as session:
            closed = await session.get(CtemCase, ids[0])
            assert closed is not None
            assert closed.state == "resolved" and closed.resolution_kind == drift.RESOLUTION
            assert _state(await session.get(CtemCase, ids[1])) == "waiting_decision"
            rows = (
                await session.execute(
                    select(CtemCaseEvent.kind, CtemCaseEvent.evidence, CtemCaseEvent.reason).where(
                        CtemCaseEvent.case_id == ids[0]
                    )
                )
            ).all()
            assert {(k, e) for k, e, _ in rows} >= {
                ("issue_closed", drift.DECLARED_SINCE),
                ("state", drift.DECLARED_SINCE),
            }
            assert all("owner web team" in r for k, _, r in rows if k in ("issue_closed", "state"))
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0


@pytest.mark.integration
async def test_another_open_member_keeps_the_case_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _declared_hosts(monkeypatch, _asset(HOST))
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _ = await _drift_case(session, org)
            session.add(CtemCaseIssue(case_id=case.id, source="openaev", external_id="finding-1", open=True))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            assert _state(await session.get(CtemCase, case_id)) == "waiting_decision"


@pytest.mark.integration
async def test_a_waiting_gate_gets_the_close_proposed_once_and_never_resolves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _declared_hosts(monkeypatch, _asset(HOST), holds=True)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _ = await _drift_case(session, org)
            await session.commit()
            case_id = case.id
        for _ in range(2):
            async with sessions() as session:
                assert await drift.close_declared_drift_cases(session, now=NOW) == 0
                await session.commit()
        async with sessions() as session:
            assert _state(await session.get(CtemCase, case_id)) == "waiting_decision"
            notes = (
                await session.execute(
                    select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note")
                )
            ).all()
            assert len(notes) == 1 and drift.DECLARED_SINCE in notes[0][0]


# ── bounded within the sweep (#4084, reopened after #4086) ────────────────


async def test_a_pass_past_its_deadline_reads_no_inventory_and_resolves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    reads: list[object] = []

    async def index(_db: object, org: object) -> Any:
        reads.append(org)
        return _index(_asset(HOST))

    signal = _signal(case_id=uuid.uuid4(), state="case_opened")

    class _Rows:
        def scalars(self) -> Any:
            return SimpleNamespace(all=lambda: [signal])

        def scalar_one(self) -> int:
            return 1

    class _Session:
        async def execute(self, *_a: Any, **_k: Any) -> Any:
            return _Rows()

    monkeypatch.setattr(drift, "declared_index", index)
    session = cast(AsyncSession, _Session())
    assert await drift.close_declared_drift_cases(session, now=NOW, deadline=time.monotonic() - 1) == 0
    assert reads == []


@pytest.mark.integration
async def test_a_case_row_another_writer_holds_is_skipped_never_waited_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    _declared_hosts(monkeypatch, _asset(HOST))
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _ = await _drift_case(session, org)
            await session.commit()
            case_id = case.id
        async with sessions() as holder:
            # Another writer (or a cancelled sweep the server has not ended yet) holds the case row.
            await open_cases.locked_case(holder, case_id)
            async with sessions() as session:
                resolved = await asyncio.wait_for(drift.close_declared_drift_cases(session, now=NOW), timeout=10)
                assert resolved == 0
                await session.commit()
            await holder.rollback()
        # Released: the next sweep resolves it.
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            assert _state(await session.get(CtemCase, case_id)) == "resolved"
