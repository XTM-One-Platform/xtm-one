"""A side finding the #4803 premise check refused is a verdict, never retried by the close guard (#6375).

An agent wrote a ``blind_spot`` side finding on a device every source stopped reporting: the premise
check refused it on the write (``recorded_via="tool"``), the history held it ``unrecorded``, and the
close guard retried it as a listener, which skipped the check: the close recorded the signal, opened a
"Restore coverage" case, and the close's answer said nothing. Now the refusal is stored as
``refused_premise`` (never retried, never a hold), every side finding meets the premise check whatever
its intake, the close guard records through the closer's intake, and the write answers every outcome.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import close_cancel, side_finding_record, signal_admission, signal_record
from app.services.ctem.signals import signals

NOW = datetime(2026, 12, 21, 7, 0, tzinfo=UTC)
ORG = uuid.uuid4()
GAP = {
    "subject": "laptop-1",
    "subject_kind": "asset",
    "trigger_path": "blind_spot",
    "source": "defender",
    "evidence": {"summary": "no EDR report since 18 days"},
}
REFUSAL = "silent_everywhere: asset laptop-1: every source silent"


class _Db:
    """The case history only (no database)."""

    def __init__(self, events: list[Any] | None = None) -> None:
        self.events: list[Any] = list(events or [])

    def add(self, row: Any) -> None:
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)

    async def flush(self) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self):  # type: ignore[no-untyped-def]
        yield self

    async def execute(self, statement: Any) -> Any:
        rows = sorted(self.events, key=lambda e: e.at) if "ctem_case_events" in str(statement) else []
        return SimpleNamespace(scalars=lambda: list(rows), first=lambda: None)


def _session() -> Any:
    return _Db()


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        state="analyzing",
        state_since=NOW - timedelta(days=1),
        owner_user_id=uuid.uuid4(),
        trigger_path="new_vulnerability",
        validation_plan=False,
        validations=None,
        resolution_kind=None,
    )


class _Intake:
    """record_signal with the real #4803 gate: a premise refusal unless the source is fresher elsewhere."""

    def __init__(self, *, refuse: bool, error: Exception | None = None) -> None:
        self.refuse, self.error = refuse, error
        self.calls: list[dict[str, Any]] = []
        self.rows: dict[str, Any] = {}

    async def __call__(self, db: Any, *, signal: Any, recorded_via: str, **kw: Any) -> tuple[Any, bool]:
        self.calls.append({"recorded_via": recorded_via, **kw})
        clean = signals.normalize(signal)
        checked = kw.get("check_premise") or recorded_via in ("tool", "api")
        if checked and clean.trigger_path == "blind_spot" and self.refuse:
            raise signals.SignalPremiseRefusedError(f"blind_spot refused, its premise does not hold (#4803): {REFUSAL}")
        if self.error is not None:
            raise self.error
        key = str(clean.dedupe_key)
        if key in self.rows:
            return self.rows[key], False
        row = SimpleNamespace(id=uuid.uuid4(), input=clean, case_id=uuid.uuid4())
        self.rows[key] = row
        return row, True


@pytest.fixture
def no_work(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def _gate(_db: Any, _row: Any, *, created: bool) -> Any:
        return None

    monkeypatch.setattr(close_cancel, "cancel_on_close", _nothing)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)


async def _close(db: _Db, case: Any, *, kind: str = "agent", report: list[dict[str, Any]] | None = None) -> None:
    await store.update_case(
        db,  # type: ignore[arg-type]
        case,
        actor="agent-1" if kind == "agent" else "someone",
        actor_kind=kind,
        state="resolved",
        resolution_kind="fixed",
        reason="patched",
        evidence="KB5050 installed",
        now=NOW,
        side_report=report,
    )


async def test_a_premise_refusal_is_a_verdict_the_close_never_retries(
    monkeypatch: pytest.MonkeyPatch, no_work: None
) -> None:
    """(a) A device silent everywhere: refused on the write, the close succeeds and records nothing."""
    intake = _Intake(refuse=True)
    monkeypatch.setattr(signal_record, "record_signal", intake)
    case, db = _case(), _session()
    (finding,) = side.parse([GAP])
    written: list[dict[str, Any]] = []
    event, why = await side_finding_record.record(
        db, case, finding, actor="agent-1", now=NOW, recorded_via="tool", report=written
    )
    assert why and "#4803" in why
    assert event.to_value == side.REFUSED_PREMISE and REFUSAL in (event.evidence or "")
    assert written == [
        {
            "subject": "laptop-1",
            "trigger_path": "blind_spot",
            "recorded": False,
            "signal": None,
            "status": side.REFUSED_PREMISE,
            "why": why,
        }
    ]
    assert side.unrecorded(await side.history_of(db, case.id)) == []
    calls = len(intake.calls)
    report: list[dict[str, Any]] = []
    await _close(db, case, report=report)
    assert case.state == "resolved"
    assert len(intake.calls) == calls and intake.rows == {}  # no signal, no case
    assert report == []
    assert [e.to_value for e in db.events if e.kind == side.EVENT_KIND] == [side.REFUSED_PREMISE]


async def test_a_held_finding_retried_at_close_meets_the_premise_check(
    monkeypatch: pytest.MonkeyPatch, no_work: None
) -> None:
    """A finding held unrecorded (written before this fix, or paused) is retried through the closer's intake
    and the premise check: refused there, it becomes the verdict and the close goes on."""
    intake = _Intake(refuse=True)
    monkeypatch.setattr(signal_record, "record_signal", intake)
    case = _case()
    held = side._event(case.id, "agent-1", side.parse([GAP])[0], now=NOW - timedelta(hours=1), ref=None, why="paused")
    db = _Db([held])
    report: list[dict[str, Any]] = []
    await _close(db, case, kind="user", report=report)
    assert case.state == "resolved" and intake.rows == {}
    assert intake.calls[-1]["recorded_via"] == "api" and intake.calls[-1]["check_premise"] is True
    (event,) = [e for e in db.events if e.kind == side.EVENT_KIND]
    assert event is held and event.to_value == side.REFUSED_PREMISE
    assert report[0]["status"] == side.REFUSED_PREMISE and report[0]["recorded"] is False


async def test_the_sweeps_listener_retry_meets_the_premise_check_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intake = _Intake(refuse=True)
    monkeypatch.setattr(signal_record, "record_signal", intake)
    case = _case()
    held = side._event(case.id, "agent-1", side.parse([GAP])[0], now=NOW - timedelta(hours=1), ref=None, why="paused")
    db = _Db([held])
    assert await side_finding_record.record_pending_before_close(db, case, actor="system", now=NOW) == []  # type: ignore[arg-type]
    assert intake.calls[-1]["recorded_via"] == "listener" and intake.calls[-1]["check_premise"] is True
    assert intake.rows == {} and held.to_value == side.REFUSED_PREMISE


async def test_a_real_gap_is_recorded_on_the_write_and_the_close_adds_nothing(
    monkeypatch: pytest.MonkeyPatch, no_work: None
) -> None:
    """(b) Another source fresher than the sensor: recorded at once, the close records nothing more."""
    intake = _Intake(refuse=False)
    monkeypatch.setattr(signal_record, "record_signal", intake)
    case, db = _case(), _session()
    written: list[dict[str, Any]] = []
    event, why = await side_finding_record.record(
        db, case, side.parse([GAP])[0], actor="agent-1", now=NOW, recorded_via="tool", report=written
    )
    assert why is None and event.to_value == side.RECORDED
    (row,) = intake.rows.values()
    assert written[0]["recorded"] is True and written[0]["signal"] == f"signal:{row.id}"
    assert written[0]["case_id"] == str(row.case_id)
    calls = len(intake.calls)
    report: list[dict[str, Any]] = []
    await _close(db, case, report=report)
    assert case.state == "resolved" and len(intake.calls) == calls and report == []
    assert [e.to_value for e in db.events if e.kind == side.EVENT_KIND] == [side.RECORDED]


async def test_a_finding_unrecorded_for_another_reason_is_still_retried_and_answered(
    monkeypatch: pytest.MonkeyPatch, no_work: None
) -> None:
    """(c) Unrecorded for another reason (a pause): retried at close, the outcome answered with its ids."""
    paused = _Intake(refuse=False, error=signals.SignalIntakePausedError("signal intake is paused", kept=False))
    monkeypatch.setattr(signal_record, "record_signal", paused)
    case, db = _case(), _session()
    event, why = await side_finding_record.record(
        db, case, side.parse([GAP])[0], actor="agent-1", now=NOW, recorded_via="tool"
    )
    assert why and event.to_value == side.UNRECORDED
    assert len(side.unrecorded(await side.history_of(db, case.id))) == 1
    reopened = _Intake(refuse=False)
    monkeypatch.setattr(signal_record, "record_signal", reopened)
    report: list[dict[str, Any]] = []
    await _close(db, case, report=report)
    assert case.state == "resolved"
    (row,) = reopened.rows.values()
    assert reopened.calls[0]["recorded_via"] == "tool"
    assert report == [
        {
            "subject": "laptop-1",
            "trigger_path": "blind_spot",
            "recorded": True,
            "signal": f"signal:{row.id}",
            "case_id": str(row.case_id),
        }
    ]


def test_the_closer_intake_follows_its_kind() -> None:
    assert side.CLOSER_INTAKE.get("agent") == "tool"
    assert side.CLOSER_INTAKE.get("user") == "api"
    assert side.CLOSER_INTAKE.get("system", "listener") == "listener"


# -- the second observation: a stopped inventory sync is never read as a silent device ----------------


def _days(n: float) -> datetime:
    return NOW - timedelta(days=n)


def test_a_source_whose_sync_stopped_never_proves_the_device_silent() -> None:
    others = {"intune": _days(17.6), "openaev": _days(17.8)}
    kwargs: dict[str, Any] = {"now": NOW, "stale_days": 30, "subject": "asset laptop-1", "sensor_source": "defender"}
    # Every source's sync is fresh elsewhere: the device itself is silent, the premise refuses.
    alive = {"intune": _days(0.1), "openaev": _days(0.2)}
    verdict = rescope.silent_everywhere(_days(18), others, alive=alive, **kwargs)
    assert verdict is not None and verdict.reason == rescope.SILENT_EVERYWHERE
    # Intune saw no device since this one: its sync stopped, so nothing is refused on that doubt.
    lagging = {"intune": _days(17.5), "openaev": _days(0.2)}
    assert rescope.sync_lagging(others, lagging) == ["intune"]
    assert rescope.silent_everywhere(_days(18), others, alive=lagging, **kwargs) is None
    # A source the census does not know is never counted as lagging (the #4803 rule as before).
    assert rescope.sync_lagging(others, {}) == []
    assert rescope.silent_everywhere(_days(18), others, **kwargs) is not None
