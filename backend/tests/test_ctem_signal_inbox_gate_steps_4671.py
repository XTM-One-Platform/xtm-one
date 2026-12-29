# SPDX-License-Identifier: Apache-2.0

"""#4671: the scope gate step of a recording is named by its parts in the signal inbox's pass log.

On ctem.one (build 2f586d4) "scope gate" was the largest record step, 11 to 34 s a pass of
16 s wall over 4 workers, and one number said nothing of where it went. ``evaluate_after_record``
now adds the parts :func:`evaluate` times (reads, related, resolve, decide, inventory), the time
it did not name (``setup``: profile, primary-asset index, scenarios) and the case opening.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import signal_admission
from app.services.ctem.core.cpu_lanes import EVALUATE_TIMINGS, PASS_PHASES
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_inbox as inbox

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _db() -> Any:
    return SimpleNamespace(begin_nested=lambda: _Nested(), info={})


def _row() -> Any:
    return SimpleNamespace(
        id="row-1",
        organization_id="org",
        state="new",
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref="langfuse.example.com",
        source_provider="opencti",
        source_external_id=None,
        subject_label=None,
        evidence={},
        decision=None,
        updated_at=NOW - timedelta(hours=1),
        recorded_by="system",
    )


def _patch(monkeypatch: pytest.MonkeyPatch, *, opening: bool) -> None:
    from app.services.ctem.cases import case_open
    from app.services.ctem.scoping import opening_pause

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        timings = EVALUATE_TIMINGS.get()
        assert timings is not None
        timings["reads"] = 0.5
        timings["resolve"] = 1.25
        row.state = "watchlist"
        row.decision = {"reason_code": "below_threshold"}

    async def _is_on(_db: Any, _lens: str) -> bool:
        return opening

    async def _open(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "evaluate", _evaluate)
    monkeypatch.setattr(opening_pause, "is_on", _is_on)
    monkeypatch.setattr(case_open, "open_from_signal", _open)


async def test_the_gate_parts_are_added_to_the_record_steps_of_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, opening=True)
    phases = inbox._phases()
    token = PASS_PHASES.set(phases)
    try:
        await signal_admission.evaluate_after_record(_db(), _row(), created=True)
        await signal_admission.evaluate_after_record(_db(), _row(), created=True)
    finally:
        PASS_PHASES.reset(token)
    assert phases[inbox.RECORD_STEP_PREFIX + "gate reads"] == 1.0
    assert phases[inbox.RECORD_STEP_PREFIX + "gate resolve"] == 2.5
    assert inbox.RECORD_STEP_PREFIX + "gate setup" in phases
    assert inbox.RECORD_STEP_PREFIX + "gate case open" in phases
    # The timings of a recording never leak into the next one, nor outside the gate.
    assert EVALUATE_TIMINGS.get() is None


async def test_outside_a_pass_the_gate_adds_nothing_and_still_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, opening=False)
    row = _row()
    pending = await signal_admission.evaluate_after_record(_db(), row, created=True)
    assert row.state == "watchlist"
    assert pending is not None
    assert PASS_PHASES.get() is None


def test_add_record_seconds_is_a_no_op_outside_a_pass() -> None:
    inbox.add_record_seconds({"gate reads": 1.0})
    phases = inbox._phases()
    token = PASS_PHASES.set(phases)
    try:
        inbox.add_record_seconds({"gate reads": 1.0, "gate decide": -0.5})
    finally:
        PASS_PHASES.reset(token)
    assert phases[inbox.RECORD_STEP_PREFIX + "gate reads"] == 1.0
    assert phases[inbox.RECORD_STEP_PREFIX + "gate decide"] == 0.0
