"""A dismissed Platform Health finding resolves once its check passes, so a later failure is seen (#6611,
dev-docs/platform-health.md section 3): two passing reads end the dismissal whatever its duration, a pass
made before the dismissal does not count, and a new failure opens, scores and alerts like any other."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from app.models.health_check import STATUS_DISMISSED, STATUS_OPEN, STATUS_RESOLVED, HealthCheckFinding
from app.services.health import engine
from app.services.health.engine import CheckResult, dismiss_finding, record_results, restore_finding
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


@DURATIONS
@pytest.mark.asyncio
async def test_two_passing_reads_resolve_a_dismissed_finding_and_a_new_failure_opens(days: int | None) -> None:
    db = _store()
    row = await _dismissed(db, days)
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


@DURATIONS
@pytest.mark.asyncio
async def test_a_new_episode_after_a_dismissal_ended_is_mailed(mails: list[dict[str, Any]], days: int | None) -> None:
    db = _store()
    await _dismissed(db, days)
    # Still failing while dismissed: silent. Then two passes, and a new outage longer than the alert window.
    for step, failing in enumerate([True] * 6 + [False] * 2 + [True] * 5, start=2):
        await _pass(db, [_worker_absent(failing)], T0 + step * PASS)
        if step < 14:
            assert mails == []
    assert len(mails) == 1
