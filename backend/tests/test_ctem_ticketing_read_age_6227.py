"""The read age of a case's ticket follows the lap of the scheduled pass (#6227).

The pass reads each ticketed case once per lap, and a lap lasts several passes on an
instance with more ticketed cases than one batch. #5415 called a ticket out of date
after three cadences whatever the lap, so on such an instance every case read amber
"Out of date" for most of each lap, and a failed read looked the same.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest

from app.services.ctem.ticketing import ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing import NOW, FakeAdapter, _ticketed
from tests.test_ctem_ticketing_sync_reach import _session, _TicketedSession, _world

CADENCE = timedelta(seconds=tk.DEFAULT_SYNC_SECONDS)


def _read_at(when: Any) -> Any:
    case = _ticketed(uuid.uuid4(), "ITS-1")
    case.tickets[0]["sync"]["since"] = when.isoformat()
    return case


def test_a_ticket_read_16_minutes_ago_mid_lap_reads_healthy() -> None:
    """The regression of #6227: read 16 min ago, the lap running for 40 min (longer): in sync, no flag."""
    now = NOW + timedelta(hours=2)
    case = _read_at(now - timedelta(minutes=16))
    lap = tk.SyncLap(started_at=now - timedelta(minutes=40), last_seconds=45 * 60)
    sync = tk.with_read_age(case, now=now, lap=lap)[0]["sync"]
    assert sync["state"] == "in_sync"
    assert "read_overdue" not in sync and "stale" not in sync


def test_a_ticket_not_read_beyond_the_last_lap_and_its_margin_reads_overdue() -> None:
    """Not read in the running lap and older than the last complete lap plus the margin: overdue."""
    now = NOW + timedelta(hours=4)
    last = 45 * 60
    lap = tk.SyncLap(started_at=now - timedelta(minutes=5), last_seconds=last)
    limit = tk.read_overdue_after(lap, now)
    assert limit == timedelta(seconds=last) + tk.LAP_MARGIN_CADENCES * CADENCE
    late = tk.with_read_age(_read_at(now - limit - timedelta(seconds=1)), now=now, lap=lap)[0]["sync"]
    assert late["state"] == "out_of_date" and late["read_overdue"] is True
    fresh = tk.with_read_age(_read_at(now - limit + timedelta(seconds=1)), now=now, lap=lap)[0]["sync"]
    assert fresh["state"] == "in_sync"


def test_a_ticket_read_in_the_running_lap_is_never_overdue() -> None:
    """A read at or after the start of the running lap stays in sync, however long the lap runs."""
    now = NOW + timedelta(days=1)
    lap = tk.SyncLap(started_at=now - timedelta(hours=5), last_seconds=60)
    sync = tk.with_read_age(_read_at(now - timedelta(hours=4)), now=now, lap=lap)[0]["sync"]
    assert sync["state"] == "in_sync"


def test_a_failed_read_keeps_its_error_and_is_never_flagged_overdue() -> None:
    """A read ``_mark`` wrote with an error stays out_of_date with its fix code, never read_overdue."""
    case = _read_at(NOW)
    case.tickets[0]["sync"].update(state="out_of_date", error="503", fix_code="check_integration")
    sync = tk.with_read_age(case, now=NOW + timedelta(days=2), lap=None)[0]["sync"]
    assert sync["state"] == "out_of_date" and sync["fix_code"] == "check_integration"
    assert "read_overdue" not in sync


def test_a_lap_of_one_pass_keeps_the_three_cadence_threshold() -> None:
    """Fewer ticketed cases than one batch: the lap is one pass, the floor of #5415 holds."""
    lap = tk.SyncLap(started_at=NOW, last_seconds=20)
    assert tk.read_overdue_after(lap, NOW) == tk.READ_OVERDUE_CADENCES * CADENCE
    assert tk.read_overdue_after(None, NOW) == tk.READ_OVERDUE_CADENCES * CADENCE


def test_before_a_lap_completed_the_running_lap_stands_for_it() -> None:
    lap = tk.SyncLap(started_at=NOW, last_seconds=None)
    later = NOW + timedelta(hours=1)
    assert tk.read_overdue_after(lap, later) == timedelta(hours=1) + tk.LAP_MARGIN_CADENCES * CADENCE


def test_next_lap_starts_records_and_restarts() -> None:
    first = tk.next_lap(None, NOW, ended=False)
    assert first == tk.SyncLap(started_at=NOW, last_seconds=None)
    assert tk.next_lap(first, NOW + CADENCE, ended=False) is None
    ended = tk.next_lap(first, NOW + timedelta(minutes=50), ended=True)
    assert ended == tk.SyncLap(started_at=NOW + timedelta(minutes=50), last_seconds=50 * 60)


@pytest.mark.asyncio
async def test_the_scheduled_pass_records_its_lap_when_the_walk_wraps(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pass whose walk reaches a case at or before the cursor ends the lap and records its length."""
    org = uuid.uuid4()
    adapter = FakeAdapter()
    cases = [_ticketed(org, f"ITS-{n}") for n in range(1, 4)]
    for case in cases:
        key = case.tickets[0]["key"]
        adapter.tickets[key] = tk.RemoteTicket(key=key, url="u", status="open", external_status="To Do")
    calls = _world(monkeypatch, org, adapter, team=False)
    ordered = sorted(c.id for c in cases)
    calls["cursor"] = ordered[1]
    laps: dict[str, tk.SyncLap | None] = {"lap": tk.SyncLap(started_at=NOW - timedelta(minutes=30), last_seconds=None)}

    async def _read_lap() -> tk.SyncLap | None:
        return laps["lap"]

    async def _write_lap(lap: tk.SyncLap) -> None:
        laps["lap"] = lap

    monkeypatch.setattr(tk, "read_sync_lap", _read_lap)
    monkeypatch.setattr(tk, "write_sync_lap", _write_lap)
    counts = await ticket_sync.sync_cases(_session(_TicketedSession(cases)), now=NOW, commit_each=True)
    assert counts["lap_complete"] == 1
    assert laps["lap"] == tk.SyncLap(started_at=NOW, last_seconds=30 * 60)
