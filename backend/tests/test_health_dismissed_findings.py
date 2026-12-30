"""How a dismissed Platform Health finding ends (dev-docs/platform-health.md section 3).

Dismissed until it resolves, two passing reads end it, a pass made before the dismissal does not count, and a new
failure opens, scores and alerts like any other (#6611). Dismissed until a date, it holds until that date unless
the problem gets worse than the one dismissed (#7406)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from app.models.health_check import STATUS_DISMISSED, STATUS_OPEN, STATUS_RESOLVED, HealthCheckFinding
from app.services.health import engine
from app.services.health.engine import (
    CheckResult,
    Measure,
    clearly_worse,
    dismiss_finding,
    record_results,
    restore_finding,
)
from tests.test_health_restart_grace import PASS, T0, _open_row, _pass, _store, _worker_absent, mails

__all__ = ["mails"]  # the outbox fixture, shared with the alert window's tests

DURATIONS = pytest.mark.parametrize("days", [None, 30], ids=["until it resolves", "30 days"])


@pytest.fixture(autouse=True)
def _production_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "OPEN_AFTER_FAILS", 2)


async def _read(db: Any, *failing: bool, step: int) -> HealthCheckFinding:
    """One pass per value, the first at *step*; the finding after them."""
    for offset, fails in enumerate(failing):
        await record_results(db, [_worker_absent(fails)], now=T0 + (step + offset) * PASS)
    return _open_row(db, _worker_absent(True))


async def _dismissed(db: Any, days: int | None = None) -> HealthCheckFinding:
    """A finding opened by two failing reads (steps 0 and 1), then dismissed at step 1."""
    row = await _read(db, True, True, step=0)
    assert row.status == STATUS_OPEN
    now = T0 + PASS
    until = now + timedelta(days=days) if days else None
    return await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=now, until=until)


@pytest.mark.asyncio
async def test_two_passing_reads_resolve_a_dismissed_finding_and_a_new_failure_opens() -> None:
    db = _store()
    row = await _dismissed(db)
    await _read(db, False, step=2)
    assert (row.status, row.pass_streak) == (STATUS_DISMISSED, 1)
    await _read(db, False, step=3)
    assert (row.status, row.resolved_at, row.dismissal) == (STATUS_RESOLVED, T0 + 3 * PASS, None)

    await _read(db, True, step=4)
    assert row.status == STATUS_RESOLVED  # one failing read is not sustained yet
    await _read(db, True, step=5)
    assert (row.status, row.opened_at, row.last_seen) == (STATUS_OPEN, T0 + 5 * PASS, T0 + 5 * PASS)


@DURATIONS
@pytest.mark.asyncio
async def test_a_dismissed_finding_that_keeps_failing_or_passes_once_stays_dismissed(days: int | None) -> None:
    db = _store()
    row = await _dismissed(db, days)
    await _read(db, True, True, True, False, True, False, step=2)
    assert row.status == STATUS_DISMISSED
    assert row.dismissal is not None and row.dismissal["reason"] == "Known"


@pytest.mark.asyncio
async def test_a_pass_before_the_dismissal_does_not_count() -> None:
    db = _store()
    row = await _read(db, True, True, False, step=0)
    assert (row.status, row.pass_streak) == (STATUS_OPEN, 1)
    await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=T0 + 2 * PASS)
    await _read(db, False, step=3)
    assert row.status == STATUS_DISMISSED
    await _read(db, False, step=4)
    assert row.status == STATUS_RESOLVED


@pytest.mark.asyncio
async def test_a_restored_finding_keeps_its_evidence_date_and_counts_its_passes_again() -> None:
    db = _store()
    row = await _dismissed(db)
    await _read(db, False, step=2)
    await restore_finding(db, row.id)
    assert (row.status, row.dismissal, row.pass_streak, row.last_seen) == (STATUS_OPEN, None, 0, T0 + PASS)
    await _read(db, False, step=3)
    assert row.status == STATUS_OPEN
    await _read(db, False, step=4)
    assert row.status == STATUS_RESOLVED
    with pytest.raises(ValueError, match="Only a dismissed finding"):
        await restore_finding(db, row.id)


@pytest.mark.asyncio
async def test_a_result_not_read_changes_nothing() -> None:
    db = _store()
    row = await _dismissed(db)
    unread = CheckResult(
        check_id=row.check_id, module="xtm_one", category="availability", severity="info", failing=False, not_read=True
    )
    for step in range(2, 6):
        counts = await record_results(db, [unread], now=T0 + step * PASS)
        assert counts == {"opened": 0, "updated": 0, "resolved": 0}
    assert (row.status, row.pass_streak, row.severity) == (STATUS_DISMISSED, 0, "critical")


@pytest.mark.asyncio
async def test_a_new_episode_after_a_dismissal_ended_is_mailed(mails: list[dict[str, Any]]) -> None:
    db = _store()
    await _dismissed(db)
    # Still failing while dismissed: silent. Then two passes, and a new outage longer than the alert window.
    for step, failing in enumerate([True] * 6 + [False] * 2 + [True] * 5, start=2):
        await _pass(db, [_worker_absent(failing)], T0 + step * PASS)
        if step < 14:
            assert mails == []
    assert len(mails) == 1


# ── Dismissed until a date (#7406) ──────────────────────────────────────────


async def _reads(db: Any, *results: CheckResult, step: int) -> HealthCheckFinding:
    """One pass per result, the first at *step*; the finding after them."""
    for offset, result in enumerate(results):
        await record_results(db, [result], now=T0 + (step + offset) * PASS)
    return _open_row(db, _worker_absent(True))


def _sized(value: float, *, failing: bool = True, severity: str = "warning", percent: bool = False) -> CheckResult:
    return replace(_worker_absent(failing), severity=severity, measure=Measure(value, percent=percent))


async def _dismissed_until(db: Any, result: CheckResult, days: int = 90) -> HealthCheckFinding:
    row = await _reads(db, result, result, step=0)
    assert row.status == STATUS_OPEN
    until = T0 + PASS + timedelta(days=days)
    return await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=T0 + PASS, until=until)


@pytest.mark.asyncio
async def test_until_a_date_a_new_outage_of_similar_size_stays_dismissed_and_silent(
    mails: list[dict[str, Any]],
) -> None:
    db = _store()
    row = await _dismissed(db, 90)
    # Two passes, then an outage far longer than the alert window: neither listed as open nor mailed.
    for step, failing in enumerate([False] * 2 + [True] * 12, start=2):
        await _pass(db, [_worker_absent(failing)], T0 + step * PASS)
        assert row.status == STATUS_DISMISSED
    assert row.dismissal is not None and row.dismissal["reason"] == "Known"
    assert mails == []


@pytest.mark.asyncio
async def test_until_a_date_a_rise_in_severity_opens_the_finding_and_is_mailed(mails: list[dict[str, Any]]) -> None:
    db = _store()
    row = await _dismissed_until(db, replace(_worker_absent(True), severity="warning"))
    await _reads(db, _worker_absent(False), _worker_absent(False), _worker_absent(True), step=2)
    assert row.status == STATUS_DISMISSED  # one worse read is not sustained yet
    await _reads(db, _worker_absent(True), step=5)
    assert (row.status, row.dismissal, row.severity) == (STATUS_OPEN, None, "critical")
    assert (row.opened_at, row.alerted_at) == (T0 + 5 * PASS, None)
    for step in range(6, 13):
        await _pass(db, [_worker_absent(True)], T0 + step * PASS)
    assert len(mails) == 1


@pytest.mark.asyncio
async def test_until_a_date_a_clearly_worse_value_opens_the_finding() -> None:
    db = _store()
    row = await _dismissed_until(db, _sized(10))
    await _reads(db, _sized(0, failing=False), _sized(0, failing=False), _sized(19), _sized(19), step=2)
    assert row.status == STATUS_DISMISSED
    # A single peak, then back: not sustained. The value compared stays the one dismissed, never the last read.
    await _reads(db, _sized(20), _sized(19), _sized(20), step=6)
    assert row.status == STATUS_DISMISSED
    await _reads(db, _sized(20), step=9)
    assert (row.status, row.dismissal, row.opened_at) == (STATUS_OPEN, None, T0 + 9 * PASS)


@pytest.mark.asyncio
async def test_until_it_resolves_a_worse_problem_stays_dismissed() -> None:
    db = _store()
    row = await _reads(db, _sized(10), _sized(10), step=0)
    await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=T0 + PASS)
    await _reads(db, *[_sized(100, severity="critical")] * 3, step=2)
    assert row.status == STATUS_DISMISSED


@pytest.mark.asyncio
async def test_a_worse_read_during_a_restart_does_not_end_the_dismissal() -> None:
    db = _store()
    row = await _dismissed_until(db, _sized(10))
    await _reads(db, *[replace(_sized(100), in_grace=True)] * 3, step=2)
    assert row.status == STATUS_DISMISSED


@pytest.mark.asyncio
async def test_at_the_end_date_a_failing_check_reopens_and_a_passing_one_resolves() -> None:
    after = 24 * 60 // 5 + 2  # the passes of one day
    failing, passing, back = _store(), _store(), _store()
    row = await _dismissed(failing, 1)
    await _read(failing, True, True, step=after)
    assert (row.status, row.dismissal) == (STATUS_OPEN, None)

    row = await _dismissed(passing, 1)
    await _read(passing, False, False, step=2)
    assert row.status == STATUS_DISMISSED
    await _read(passing, False, step=after)
    assert (row.status, row.dismissal) == (STATUS_RESOLVED, None)

    # It passed until the date, then fails: a new problem, opened on its second failing read like any other.
    row = await _dismissed(back, 1)
    await _read(back, False, False, step=2)
    await _read(back, True, step=after)
    assert row.status == STATUS_RESOLVED
    await _read(back, True, step=after + 1)
    assert row.status == STATUS_OPEN


@pytest.mark.asyncio
async def test_a_dismissal_made_before_the_rule_takes_the_first_value_read() -> None:
    db = _store()
    row = await _dismissed_until(db, _worker_absent(True))
    assert row.dismissal is not None
    row.dismissal = {k: v for k, v in row.dismissal.items() if k not in ("severity", "measure")}
    await _reads(db, *[_sized(10, severity="critical")] * 3, step=2)
    assert row.status == STATUS_DISMISSED
    assert row.dismissal["measure"] == {"value": 10, "percent": False}
    await _reads(db, *[_sized(20, severity="critical")] * 2, step=5)
    assert row.status == STATUS_OPEN


@pytest.mark.parametrize(
    ("before", "now", "percent", "worse"),
    [
        (10, 19, False, False),
        (10, 20, False, True),
        (0, 50, False, False),  # nothing to compare with
        (3, 6, True, False),  # doubled, by 3 points only
        (20, 39, True, False),
        (20, 40, True, True),
        (60, 79, True, False),
        (60, 80, True, True),  # halfway to 100
        (95, 100, True, False),
    ],
)
def test_clearly_worse(before: float, now: float, percent: bool, worse: bool) -> None:
    assert clearly_worse(Measure(before, percent).stored(), Measure(now, percent).stored()) is worse


def test_values_of_different_kinds_or_missing_are_never_worse() -> None:
    assert not clearly_worse(Measure(10).stored(), Measure(90, percent=True).stored())
    assert not clearly_worse(None, Measure(90).stored())
    assert not clearly_worse(Measure(10).stored(), None)
