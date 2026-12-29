# SPDX-License-Identifier: Apache-2.0

"""A large scanner read routes in committed batches, says an interrupted run, and retries after the backoff (#5314)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.integrations.providers.gitlab.code_findings import GITLAB
from app.services import exposure_findings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.ctem.sources import schedule

ORG = uuid.uuid4()


def _finding(project: str, n: int) -> dict[str, Any]:
    return {
        "external_id": f"{project}:{n}",
        "package": "lodash",
        "version": "4.17.20",
        "name": "Prototype pollution",
        "severity": "high",
        "repository": "acme/web",
        "repository_id": project,
        "identity_key": f"gitlab.acme.io:repository:{project}",
    }


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()
        self.commits = 0
        self.rollbacks = 0
        self.expunged = 0

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def expunge_all(self) -> None:
        self.expunged += 1


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    seen: dict[str, Any] = {"published": [], "used": [], "closed": [], "fail_at": None, "recorded": 0}

    async def _record(_db: Any, **_kw: Any) -> tuple[Any, bool]:
        seen["recorded"] += 1
        if seen["fail_at"] is not None and seen["recorded"] == seen["fail_at"]:
            raise MemoryError("worker taken back")
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        # One case event per finding: what the batch holds until its commit.
        found = pending_events.PendingEvents()
        found.add("ctem_case_updated", {}, str(uuid.uuid4()))
        return found

    async def _stored(_db: Any, _org: Any, projects: set[str], _provider: str) -> set[str]:
        return {f"{p}:gone" for p in projects}

    async def _close(_db: Any, **kw: Any) -> int:
        seen["closed"].append(kw["external_id"])
        return 1

    async def _layer(_db: Any, **_kw: Any) -> exposure_findings.RecordResult:
        return exposure_findings.RecordResult()

    async def _used(_db: Any, **kw: Any) -> int:
        keys = list(kw["finding_keys"])
        seen["used"].append(len(keys))
        return len(keys)

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(exposure_findings, "record", _layer)
    monkeypatch.setattr(exposure_findings, "mark_used", _used)
    monkeypatch.setattr(
        code_finding_events, "publish_after_commit", lambda _db, p: seen["published"].append(len(p.items))
    )
    return seen


async def test_a_large_read_routes_with_memory_bounded_by_the_batch(wired: dict[str, Any]) -> None:
    findings = {str(p): [_finding(str(p), n) for n in range(1500)] for p in range(100)}  # 150,000 findings
    progress: list[int] = []

    async def _on_batch(routed: int) -> None:
        progress.append(routed)

    db = _Db()
    counts = await ctem_code_findings.record_findings(
        db,  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=GITLAB,
        batch_size=1000,
        on_batch=_on_batch,
    )
    assert counts["recorded"] == 150_000 and counts["routed"] == 150_000
    # Every batch committed and released: the case events held never exceed one batch.
    assert db.commits == 150 and db.expunged == 150 and progress[-1] == 150_000 and len(progress) == 150
    assert max(wired["published"][:-1]) == 1000 and wired["used"] == [1000] * 150
    # The gone findings close only after every finding was routed, once per project.
    assert len(wired["closed"]) == 100 and counts["closed"] == 100


async def test_a_run_cut_mid_routing_keeps_its_committed_batches_and_closes_nothing(wired: dict[str, Any]) -> None:
    findings = {"77": [_finding("77", n) for n in range(2500)]}
    wired["fail_at"] = 1500
    db = _Db()
    counts = await ctem_code_findings.record_findings(
        db,  # type: ignore[arg-type]
        findings,
        organization_id=ORG,
        spec=GITLAB,
        batch_size=1000,
    )
    assert db.commits == 1 and wired["used"] == [1000]  # the first batch's signals are kept
    assert wired["closed"] == [] and "MemoryError" in counts["error"]


async def test_a_small_read_without_batches_behaves_as_before(wired: dict[str, Any]) -> None:
    db = _Db()
    counts = await ctem_code_findings.record_findings(
        db,  # type: ignore[arg-type]
        {"77": [_finding("77", 1)]},
        organization_id=ORG,
        spec=GITLAB,
    )
    assert counts == {"recorded": 1, "closed": 1}
    assert db.commits == 0 and db.expunged == 0  # the caller commits, one transaction as before
    assert len(wired["used"]) == 1  # one stamp of the routed findings, after the routing, as before


def test_a_running_run_gone_quiet_is_shown_interrupted() -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    old = (now - timedelta(seconds=exposure_findings.RUN_STALE_SECONDS + 60)).isoformat()
    fresh = (now - timedelta(minutes=5)).isoformat()
    stale = exposure_findings.run_status(old, finished=old, read=158_189, running=True, routed=12_000)
    assert exposure_findings.shown_run(stale, now=now)["error"] == exposure_findings.INTERRUPTED_ERROR
    moving = exposure_findings.run_status(old, finished=fresh, read=158_189, running=True, routed=40_000)
    assert exposure_findings.shown_run(moving, now=now)["error"] == ""
    done = exposure_findings.run_status(old, finished=old, read=4, written=4, routed=4)
    assert exposure_findings.shown_run(done, now=now) == done and "running" not in done


async def test_the_slot_is_a_lease_kept_for_the_cadence_only_on_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    kept: list[int] = []
    taken: list[int] = []

    async def _keep(_provider: str, seconds: int) -> None:
        kept.append(seconds)

    async def _take(_provider: str, seconds: int) -> bool:
        taken.append(seconds)
        return False

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    @asynccontextmanager
    async def _session():
        yield object()

    outcome = {"failed": 0}

    async def _sync(_db: Any, _provider: str, _org: Any) -> dict[str, int]:
        return {"recorded": 1, "closed": 0, "failed": outcome["failed"]}

    from app.core import database
    from app.services import organizations

    monkeypatch.setattr(schedule, "keep_slot", _keep)
    monkeypatch.setattr(schedule, "take_slot", _take)
    monkeypatch.setattr(ctem_scanner_findings, "sync_provider", _sync)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(database, "async_session", _session)

    defender = ctem_scanner_findings.schedule_of("defender")
    await schedule.run_now(defender, defender.paths)
    outcome["failed"] = 1
    await schedule.run_now(defender, defender.paths)
    assert kept == [ctem_scanner_findings.CADENCE_HOURS * 3600, ctem_scanner_findings.BACKOFF_SECONDS]

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    assert await ctem_scanner_findings.scheduled_pass() == []
    # A killed run never holds the provider for 24 h: the slot it takes is the run lease.
    assert set(taken) == {ctem_scanner_findings.RUN_LEASE_SECONDS}
    assert ctem_scanner_findings.RUN_LEASE_SECONDS < ctem_scanner_findings.CADENCE_HOURS * 3600
