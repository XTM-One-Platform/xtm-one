# SPDX-License-Identifier: Apache-2.0

"""A signal inbox pass says where its time went (#4671 item 4).

On ctem.one after #4730 (build 7b93fbd, 10 Dec 2026) a pass ran every ~17 s but recorded 23 to 32
deliveries, against 36 to 50 a pass before: the drain is bound by the work inside the pass budget
and nothing said which part (claim, fold, no-op settlement, recording, delete) grew. The pass now
logs its phases, summed over its workers, and the seconds a recording costs. No DB: doubles only.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import pytest

from app.services.ctem.cases import inbox_drain
from app.services.ctem.core.cpu_lanes import PASS_PHASES
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox


def test_phase_line_names_every_phase_and_the_cost_of_a_recording() -> None:
    phases = {"gate": 0.01, "claim": 0.2, "fold": 0.05, "noop": 0.0, "record": 12.0, "settle": 0.1}
    line = inbox.phase_line(phases, {"recorded": 28, "retried": 2}, workers=4, wall=16.2)
    assert line == (
        "gate 0.01s, claim 0.20s, fold 0.05s, noop 0.00s, record 12.00s, settle 0.10s; "
        "4 worker(s), 16.2s wall, 0.40s per recording"
    )


def test_phase_line_without_a_recording_reads_zero_per_recording() -> None:
    line = inbox.phase_line(inbox._phases(), {"recorded": 0}, workers=1, wall=0.0)
    assert line.endswith("1 worker(s), 0.0s wall, 0.00s per recording")


async def test_a_pass_logs_its_phases_and_every_worker_adds_to_the_same_ones(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org = uuid.uuid4()

    async def primary() -> Any:
        return org

    seen: list[Any] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        phases = PASS_PHASES.get()
        seen.append(phases)
        assert phases is not None
        inbox._lap(phases, "record", time.monotonic() - 0.5)
        counts = inbox._counts()
        if len(seen) <= 2:
            counts["recorded"] = 5
            counts["deferred"] = 1
        return counts

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {("profile", org): (time.monotonic(), "profile")})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    monkeypatch.setattr(inbox, "drain_workers", lambda: 2)
    with caplog.at_level(logging.INFO, logger=inbox_drain.__name__):
        totals = await inbox_drain.drain_within(5.0)
    assert totals["recorded"] == 10
    # Both workers wrote into the one dict of the pass.
    assert len(seen) == 2 and seen[0] is seen[1]
    assert seen[0]["record"] == pytest.approx(1.0, abs=0.2)
    lines = [r.getMessage() for r in caplog.records if "pass phases" in r.getMessage()]
    assert len(lines) == 1 and "2 worker(s)" in lines[0] and "per recording" in lines[0]
    # Outside a pass nothing is bound.
    assert PASS_PHASES.get() is None


async def test_a_pass_that_settled_nothing_logs_no_phases(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org = uuid.uuid4()

    async def primary() -> Any:
        return org

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        return inbox._counts()

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {("profile", org): (time.monotonic(), "profile")})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    monkeypatch.setattr(inbox, "drain_workers", lambda: 1)
    with caplog.at_level(logging.INFO, logger=inbox_drain.__name__):
        await inbox_drain.drain_within(5.0)
    assert not [r for r in caplog.records if "pass phases" in r.getMessage()]


def test_phase_line_lists_the_record_steps_largest_first_then_the_process_cpu() -> None:
    phases = inbox._phases()
    phases["record"] = 6.0
    phases[inbox.RECORD_STEP_PREFIX + "commit"] = 0.5
    phases[inbox.RECORD_STEP_PREFIX + "scope gate"] = 4.0
    line = inbox.phase_line(phases, {"recorded": 4}, workers=4, wall=16.0, cpu=13.9)
    assert line.endswith("1.50s per recording; record steps: scope gate 4.00s, commit 0.50s; process CPU 13.9s")


def test_a_record_step_adds_to_the_pass_under_way_and_nothing_outside_one() -> None:
    phases = inbox._phases()
    token = PASS_PHASES.set(phases)
    try:
        lap = inbox.record_step("signal", time.monotonic() - 0.25)
        inbox.record_step("signal", lap - 0.25)
    finally:
        PASS_PHASES.reset(token)
    assert phases[inbox.RECORD_STEP_PREFIX + "signal"] == pytest.approx(0.5, abs=0.1)
    started = time.monotonic()
    assert inbox.record_step("signal", started) >= started


async def test_a_recording_names_its_listener_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings
    from app.services.ctem.cases import source_events
    from app.services.ctem.signals import signal_listeners as listeners

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda self: False), raising=False)
    monkeypatch.setattr(listeners, "match", lambda *args: None)
    phases = inbox._phases()
    token = PASS_PHASES.set(phases)
    try:
        assert await source_events.note_event("opencti", "create", {}, verified=True) is False
    finally:
        PASS_PHASES.reset(token)
    assert inbox.RECORD_STEP_PREFIX + "match" in phases


def test_a_lap_outside_a_pass_only_moves_the_clock() -> None:
    started = time.monotonic()
    assert inbox._lap(None, "claim", started) >= started
