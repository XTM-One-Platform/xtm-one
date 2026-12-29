# SPDX-License-Identifier: Apache-2.0

"""A large scanner read routes under the bulk gate and a cut read continues where it stopped (#5382)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.services import exposure_findings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

ORG = uuid.uuid4()
START = datetime(2026, 12, 14, 3, 30, 49, tzinfo=UTC)


def _finding(device: str, n: int) -> dict[str, Any]:
    return {
        "external_id": f"{device}:CVE-2024-{n:05d}",
        "cve_id": f"CVE-2024-{n:05d}",
        "device_id": device,
        "device_name": f"ws-{device}",
        "product": "edge",
        "version": "122.0",
    }


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()
        self.commits = 0

    async def execute(self, _statement: Any) -> Any:
        """No device of the read is a replaced EDR record (#6688)."""
        return SimpleNamespace(all=list)

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    def expunge_all(self) -> None:
        return None


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    seen: dict[str, Any] = {"routed": [], "local": set(), "shared": set(), "prepared": 0, "closed": [], "since": []}

    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        seen["routed"].append(kw["signal"].source_external_id)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        # What the gate runs under: the inbox's record-time gate and shared organization reads, or not.
        seen["local"].add(ctem_scope_gate_store._RECORD_TIME_LOCAL.get())
        seen["shared"].add(ctem_scope_gate_store._SHARED_READS.get() is not None)
        return pending_events.PendingEvents()

    async def _prepare(_db: Any, _org: Any) -> None:
        seen["prepared"] += 1

    async def _stored(_db: Any, _org: Any, projects: set[str], _provider: str) -> set[str]:
        return {f"{p}:CVE-1999-00001" for p in projects}

    async def _close(_db: Any, **kw: Any) -> int:
        seen["closed"].append(kw["external_id"])
        return 1

    async def _layer(_db: Any, **_kw: Any) -> exposure_findings.RecordResult:
        return exposure_findings.RecordResult()

    async def _used(_db: Any, **kw: Any) -> int:
        return len(list(kw["finding_keys"]))

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return {}

    from app.services.ctem.signals import signal_sources as ctem_signal_sources

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_scope_gate_store, "prepare_shared_reads", _prepare)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(exposure_findings, "record", _layer)
    monkeypatch.setattr(exposure_findings, "mark_used", _used)
    monkeypatch.setattr(ctem_signal_sources, "excluded_sources", _excluded)
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    return seen


async def test_a_batched_read_routes_under_the_bulk_gate_with_reads_prepared_once(wired: dict[str, Any]) -> None:
    findings = {"dev1": [_finding("dev1", n) for n in range(2500)]}
    counts = await ctem_code_findings.record_findings(
        _Db(),  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
        batch_size=1000,
    )
    assert counts["recorded"] == 2500 and counts["routed"] == 2500 and "resumed" not in counts
    # No OpenCTI read per finding, the organization's reads shared and built once for the whole read.
    assert wired["local"] == {True} and wired["shared"] == {True} and wired["prepared"] == 1
    # The gate is back to its default once the read is routed.
    assert ctem_scope_gate_store._RECORD_TIME_LOCAL.get() is False
    assert ctem_scope_gate_store._SHARED_READS.get() is None


async def test_a_small_read_without_batches_keeps_the_record_time_gate(wired: dict[str, Any]) -> None:
    counts = await ctem_code_findings.record_findings(
        _Db(),  # type: ignore[arg-type]
        {"dev1": [_finding("dev1", 1)]},
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
    )
    assert counts == {"recorded": 1, "closed": 1}
    assert wired["local"] == {False} and wired["prepared"] == 0


async def test_a_cut_read_continues_and_routes_no_finding_twice(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    findings = {"dev1": [_finding("dev1", n) for n in range(2500)]}
    first_batches = {f["external_id"] for f in findings["dev1"][:1000]}

    async def _since(_db: Any, _org: Any, provider: str, since: datetime) -> set[str]:
        wired["since"].append((provider, since))
        return first_batches

    monkeypatch.setattr(ctem_code_findings, "_routed_since", _since)
    progress: list[int] = []

    async def _on_batch(routed: int) -> None:
        progress.append(routed)

    counts = await ctem_code_findings.record_findings(
        _Db(),  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=ctem_code_findings.DEFENDER_TVM,
        batch_size=1000,
        on_batch=_on_batch,
        resume_after=START,
    )
    assert wired["since"] == [("defender", START)]
    assert counts["resumed"] == 1000 and counts["routed"] == 1500 and progress == [1000, 1500]
    assert not first_batches & set(wired["routed"]) and len(set(wired["routed"])) == 1500
    # Every finding of the read is current: the gone ones close as for a whole read, the resumed ones never.
    assert wired["closed"] == ["dev1:CVE-1999-00001"]


def test_the_resume_point_is_the_start_of_a_cut_read() -> None:
    now = START + timedelta(hours=2)
    running = exposure_findings.run_status(START.isoformat(), read=148_826, running=True, routed=4000)
    assert exposure_findings.resume_point(running, now=now) == START
    failed = exposure_findings.run_status(START.isoformat(), read=148_826, routed=4000, error="MemoryError")
    assert exposure_findings.resume_point(failed, now=now) == START
    # A run that continued a cut read keeps the first start, so a read cut twice still continues.
    later = (START + timedelta(hours=1)).isoformat()
    again = exposure_findings.run_status(later, running=True, routed=0, resume_from=START.isoformat())
    assert exposure_findings.resume_point(again, now=now) == START


def test_a_completed_empty_or_old_run_continues_nothing() -> None:
    now = START + timedelta(hours=2)
    done = exposure_findings.run_status(START.isoformat(), read=4, written=4, routed=4)
    assert exposure_findings.resume_point(done, now=now) is None
    nothing = exposure_findings.run_status(START.isoformat(), running=True, routed=0)
    assert exposure_findings.resume_point(nothing, now=now) is None
    unread = exposure_findings.run_status(START.isoformat(), error="no token")
    assert exposure_findings.resume_point(unread, now=now) is None
    old = START - timedelta(seconds=exposure_findings.RESUME_WINDOW_SECONDS + 60)
    stale = exposure_findings.run_status(old.isoformat(), running=True, routed=4000)
    assert exposure_findings.resume_point(stale, now=now) is None
    assert exposure_findings.resume_point(None, now=now) is None


def test_a_failed_run_keeps_the_start_it_continues_from() -> None:
    started = START.isoformat()
    assert ctem_scanner_findings._continued_from(False, started, started, 4000) == ""
    assert ctem_scanner_findings._continued_from(True, "", started, 4000) == started
    assert ctem_scanner_findings._continued_from(True, "", started, 0) == ""
    earlier = (START - timedelta(hours=1)).isoformat()
    assert ctem_scanner_findings._continued_from(True, earlier, started, 0) == earlier
