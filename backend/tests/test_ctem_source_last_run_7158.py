# SPDX-License-Identifier: Apache-2.0

"""#7158: a signal source answers the read that covered it, what that read could not read, and a read cut early."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.integrations.providers.github.code_host import SECRET_SCANNING_PERMISSION
from app.integrations.providers.tenable import findings as tenable_findings
from app.services import exposure_finding_inventory, exposure_findings, integration_tools
from app.services.builtin_tools.ctem_signals import signal_sources_report
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import code_findings_sync as ctem_code_findings_sync
from app.services.ctem.sources import scanner_findings, schedule
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

ORG = uuid.uuid4()
INTEGRATION = str(uuid.uuid4())
STARTED = "2026-12-28T09:00:00+00:00"
GAPS = {"secret_scanning": ctem_code_findings_sync.gap_items({"acme/api": "permission"}, SECRET_SCANNING_PERMISSION)}


def _report(gaps: dict[str, Any], *, error: str = "", unused: str = "") -> dict[str, dict[str, Any]]:
    """The report of a GitHub integration whose last read left *gaps*, by path; *unused*: a source it is taken off."""
    run = exposure_findings.shown_run(
        exposure_findings.run_status(STARTED, read=10, written=10, error=error, gaps=gaps)
    )
    bound = sources.BoundSources({("github", "listener")})
    bound.integrations = {"github": [{"id": INTEGRATION, "name": "GitHub", "read_gaps": run.get("gaps") or {}}]}
    if unused:
        bound.excluded_integrations = {unused: {INTEGRATION}}
    report = signal_sources_report(bound, reader_runs={"github": {INTEGRATION: run}})
    return {path["path"]: path for path in report["paths"]}


def _github(path: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in path["sources"] if s["provider"] == "github"}


def test_an_unread_list_is_said_on_its_own_source_and_fails_its_path_alone() -> None:
    paths = _report(GAPS)
    leak = paths["credential_leak"]
    source = _github(leak)["github:listener:secret_scanning"]
    (gap,) = source["read_gaps"]
    assert gap["integration_id"] == INTEGRATION and gap["count"] == 1
    assert (gap["reason"], gap["permission"]) == ("permission", SECRET_SCANNING_PERMISSION)
    assert source["last_run"]["read"] == 10 and leak["reader_failing"] is True
    # The two lists read whole keep a healthy read, and the page's status is not changed by a gap.
    flaw = paths["code_flaw"]
    assert all("read_gaps" not in s and s["last_run"]["error"] == "" for s in _github(flaw).values())
    assert flaw["reader_failing"] is False
    assert leak["status"] == _report({})["credential_leak"]["status"]


def test_a_source_the_reader_does_not_read_carries_no_last_run() -> None:
    """Published repository advisories come by webhook only: a reader in error says nothing of them."""
    path = _report({}, error="provider error")["new_vulnerability"]
    assert "last_run" not in _github(path)["github:listener"] and path["reader_failing"] is False


def test_a_read_with_no_gap_and_no_error_answers_as_before() -> None:
    paths = _report({})
    for name in ("code_flaw", "credential_leak"):
        assert paths[name]["reader_failing"] is False
        for source in _github(paths[name]).values():
            assert source["last_run"]["read"] == 10 and "read_gaps" not in source


def test_a_gap_of_an_integration_taken_off_the_source_is_not_a_failure() -> None:
    path = _report(GAPS, unused="github:listener:secret_scanning")["credential_leak"]
    assert "read_gaps" not in _github(path)["github:listener:secret_scanning"] and path["reader_failing"] is False


def test_every_findings_reader_covers_a_source_and_no_other_provider_does() -> None:
    covered = {
        s.provider
        for path, row in source_paths.PATH_SOURCES.items()
        for s in row
        if exposure_finding_inventory.reader_covers(s.provider, path, s.name)
    }
    listed = {s.provider for row in source_paths.PATH_SOURCES.values() for s in row}
    assert covered == exposure_finding_inventory.reader_providers() & listed


class _Intake:
    """The intake row's last run, as ``record_run`` keeps it and ``last_runs`` shows it."""

    def __init__(self, run: dict[str, Any] | None = None) -> None:
        self.run = run

    async def record_run(self, _db: Any, _iid: Any, _provider: str, run: dict[str, Any]) -> None:
        self.run = dict(run)

    async def last_runs(self, _db: Any) -> dict[str, dict[str, Any]]:
        return {INTEGRATION: exposure_findings.shown_run(self.run)} if self.run else {}


@pytest.fixture
def intake(monkeypatch: pytest.MonkeyPatch) -> _Intake:
    kept = _Intake()
    monkeypatch.setattr(sources, "platform_connected_ids", AsyncMock(return_value={"tenable": {INTEGRATION}}))
    monkeypatch.setattr(sources, "excluded_integrations", AsyncMock(return_value={}))
    monkeypatch.setattr(exposure_findings, "intake_states", AsyncMock(return_value={}))
    monkeypatch.setattr(exposure_findings, "record_run", kept.record_run)
    monkeypatch.setattr(exposure_findings, "last_runs", kept.last_runs)
    monkeypatch.setattr(integration_tools, "_get_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(schedule, "keep_slot", AsyncMock())
    monkeypatch.setattr(ctem_scanner_findings, "_store_crypto", AsyncMock())
    monkeypatch.setattr(exposure_finding_inventory, "modes", AsyncMock(return_value={}))
    monkeypatch.setattr(
        exposure_finding_inventory, "reconcile", AsyncMock(return_value=exposure_finding_inventory.Reconciled())
    )
    return kept


async def _sync(monkeypatch: pytest.MonkeyPatch, reader: Any) -> None:
    monkeypatch.setattr(tenable_findings, "FINDINGS", dataclasses.replace(tenable_findings.FINDINGS, read=reader))
    db = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(user_id=None)), commit=AsyncMock(), rollback=AsyncMock()
    )
    await ctem_scanner_findings.sync_provider(db, "tenable", ORG)  # type: ignore[arg-type]


async def _cut_in_the_export(_token: str) -> Any:
    await scanner_findings.page_read(500)
    await scanner_findings.page_read(200)  # a second list, counted on its own
    raise asyncio.CancelledError


async def test_a_read_cut_in_its_export_is_the_last_run_and_reads_interrupted(
    intake: _Intake, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake.run = exposure_findings.run_status(STARTED, finished=STARTED, read=9, written=9, routed=9)
    with pytest.raises(asyncio.CancelledError):
        await _sync(monkeypatch, _cut_in_the_export)
    cut = intake.run
    assert cut is not None and cut["started_at"] != STARTED
    assert cut["running"] is True and cut["read"] == 500 and "resume_from" not in cut
    assert exposure_findings.shown_run(cut)["error"] == ""

    later = datetime.now(UTC) + timedelta(seconds=exposure_findings.RUN_STALE_SECONDS + 60)
    shown = exposure_findings.shown_run(cut, now=later)
    assert shown["error"] == exposure_findings.INTERRUPTED_ERROR
    bound = sources.BoundSources({("tenable", "sync")})
    (path,) = signal_sources_report(bound, "new_vulnerability", reader_runs={"tenable": {INTEGRATION: shown}})["paths"]
    assert path["reader_failing"] is True


async def test_a_read_cut_routing_then_one_cut_in_its_export_still_continues_from_the_first(
    intake: _Intake, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = datetime.now(UTC) - timedelta(hours=5)
    intake.run = exposure_findings.run_status(
        first.isoformat(), finished=first.isoformat(), read=9000, running=True, routed=4000
    )
    with pytest.raises(asyncio.CancelledError):
        await _sync(monkeypatch, _cut_in_the_export)
    assert intake.run is not None and intake.run["resume_from"] == first.isoformat()

    record = AsyncMock(return_value={"recorded": 0, "closed": 0})
    monkeypatch.setattr(ctem_code_findings, "record_findings", record)

    async def _whole(_token: str) -> scanner_findings.ScannerRead:
        return scanner_findings.ScannerRead(records={"a": []})

    await _sync(monkeypatch, _whole)
    assert record.await_args is not None and record.await_args.kwargs["resume_after"] == first
    assert "running" not in intake.run and "resume_from" not in intake.run


async def test_a_long_export_that_still_receives_pages_is_not_interrupted(
    intake: _Intake, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = datetime.now(UTC)
    monkeypatch.setattr(exposure_findings, "_now", lambda: clock)
    seen: list[dict[str, Any]] = []

    async def _slow(_token: str) -> scanner_findings.ScannerRead:
        nonlocal clock
        for page in range(1, 5):
            clock += timedelta(seconds=exposure_findings.RUN_STALE_SECONDS // 2)
            await scanner_findings.page_read(page * 100)
            seen.append((await intake.last_runs(None))[INTEGRATION])
        return scanner_findings.ScannerRead(error="end of the test")

    await _sync(monkeypatch, _slow)
    assert [run["read"] for run in seen] == [100, 200, 300, 400]
    assert all(run["running"] and not run["error"] for run in seen)
