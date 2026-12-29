"""#6271: one read of a shared ticket reaches every case following it; the overdue rule survives lap variance.

- Two open cases share ticket ITS-1 (#5937): a sync of case A alone leaves both ``in_sync`` with the same
  since, and :func:`with_read_age` flags neither.
- A failed read on A is shown on both members (error, fix_code), never ``read_overdue``.
- The scheduled pass reads a shared ticket once per lap: a member already read after the lap's start skips it.
- The threshold follows the longer of the last lap and the running one, and a read in the previous lap
  is never overdue: laps [40, 40] min, the running lap at 55 min, a read 52 min ago stays in sync.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticketing as tk
from tests.test_ctem_ticketing_shared_5937 import BASE, NOW, SYNC, Adapter, Session, _case, _link

CADENCE = timedelta(seconds=tk.DEFAULT_SYNC_SECONDS)


class FailingAdapter(Adapter):
    async def read_status(self, key: str) -> tk.RemoteTicket:
        raise tk.TicketingError("Jira answered 503", fix="check the Jira site", fix_code="check_integration")


@pytest.fixture(autouse=True)
def _no_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: object, **_k: object) -> list[str]:
        return []

    for name in ("approved_steps", "unapproved_steps"):
        monkeypatch.setattr(tk, name, _none)


def _pair(adapter: Adapter) -> tuple[CtemCase, CtemCase, Session]:
    a = _case("Patch .NET Framework on the web farm", 0)
    b = _case("Close the exposure of admin.example.com", 1)
    correlation = tk.correlation_of(a)
    for case in (a, b):
        _link(case, correlation)
        # Stamped as render_shared stamps a shared ticket (#5937), each with its own correlation kept.
        case.tickets[0]["sync"].update(shared_signature=tk.shared_signature([a, b]), body_format=tk.BODY_FORMAT)
    b.tickets[0]["sync"]["correlation"] = tk.correlation_of(b)
    old = (NOW - timedelta(hours=3)).isoformat()
    a.tickets[0]["sync"]["since"] = old
    b.tickets[0]["sync"]["since"] = old
    return a, b, Session([a, b])


@pytest.mark.asyncio
async def test_a_read_on_one_case_reaches_the_other_case_of_the_shared_ticket() -> None:
    adapter = Adapter()
    adapter.status = "in_progress"
    a, b, db = _pair(adapter)
    for case in (a, b):
        case.tickets[0]["status"] = "in_progress"
    await tk.sync_case(db, a, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    first, second = tk.managed_ticket(a)["sync"], tk.managed_ticket(b)["sync"]  # type: ignore[index]
    assert first["state"] == second["state"] == "in_sync"
    assert first["since"] == second["since"] == NOW.isoformat()
    # Each member keeps its own correlation and its shared stamp.
    assert second["correlation"] == tk.correlation_of(b) and first["correlation"] == tk.correlation_of(a)
    assert second["shared_signature"] == first["shared_signature"] and second["body_format"] == tk.BODY_FORMAT
    lap = tk.SyncLap(started_at=NOW - timedelta(minutes=50), last_seconds=40 * 60)
    for case in (a, b):
        sync = tk.with_read_age(case, now=NOW + timedelta(minutes=30), lap=lap)[0]["sync"]
        assert sync["state"] == "in_sync" and "read_overdue" not in sync


@pytest.mark.asyncio
async def test_a_member_whose_status_differs_is_left_to_its_own_read() -> None:
    """The shared read never moves a member's status: its own read moves it and asks its re-test."""
    adapter = Adapter()
    adapter.status = "in_progress"
    a, b, db = _pair(adapter)
    a.tickets[0]["status"] = "in_progress"
    before = dict(tk.managed_ticket(b)["sync"])  # type: ignore[index]
    await tk.sync_case(db, a, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert tk.managed_ticket(b)["status"] == "open"  # type: ignore[index]
    assert tk.managed_ticket(b)["sync"]["since"] == before["since"]  # type: ignore[index]


@pytest.mark.asyncio
async def test_a_failed_read_on_one_case_is_shown_on_both_and_never_read_overdue() -> None:
    adapter = FailingAdapter()
    a, b, db = _pair(adapter)
    outcome = await tk.sync_case(db, a, adapter, SYNC, integration="jira", base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert outcome.error
    for case in (a, b):
        sync = tk.with_read_age(case, now=NOW + timedelta(days=1), lap=None)[0]["sync"]
        assert sync["state"] == "out_of_date" and sync["fix_code"] == "check_integration"
        assert "503" in sync["error"] and "read_overdue" not in sync
    # A later successful read on A clears the failure on both members.
    good = Adapter()
    await tk.sync_case(db, a, good, SYNC, integration="jira", base_url=BASE, now=NOW + timedelta(minutes=5))  # type: ignore[arg-type]
    for case in (a, b):
        sync = tk.managed_ticket(case)["sync"]  # type: ignore[index]
        assert sync["state"] == "in_sync" and "error" not in sync and "fix_code" not in sync


@pytest.mark.asyncio
async def test_the_pass_reads_a_shared_ticket_once_per_lap() -> None:
    class Counting(Adapter):
        reads = 0

        async def read_status(self, key: str) -> tk.RemoteTicket:
            Counting.reads += 1
            return await super().read_status(key)

    adapter = Counting()
    a, b, db = _pair(adapter)
    lap_start = NOW - timedelta(minutes=10)
    for case in (a, b):
        await tk.sync_case(db, case, adapter, SYNC, integration="jira", base_url=BASE, now=NOW, read_after=lap_start)  # type: ignore[arg-type]
    assert Counting.reads == 1
    assert tk.managed_ticket(b)["sync"]["since"] == NOW.isoformat()  # type: ignore[index]
    # The next lap reads it again.
    later = NOW + timedelta(minutes=45)
    await tk.sync_case(db, b, adapter, SYNC, integration="jira", base_url=BASE, now=later, read_after=later)  # type: ignore[arg-type]
    assert Counting.reads == 2


def test_a_read_in_the_previous_lap_is_not_overdue_when_the_running_lap_runs_longer() -> None:
    """Laps of 40 min, the running one at 55 min: a read 52 min ago (previous lap) stays in sync."""
    now = NOW + timedelta(hours=6)
    lap = tk.SyncLap(started_at=now - timedelta(minutes=55), last_seconds=40 * 60)
    case = _case("one", 0)
    _link(case, "c")
    case.tickets[0]["sync"]["since"] = (now - timedelta(minutes=52)).isoformat()
    sync = tk.with_read_age(case, now=now, lap=lap)[0]["sync"]
    assert sync["state"] == "in_sync" and "read_overdue" not in sync


def test_a_case_not_read_in_the_last_two_laps_reads_overdue() -> None:
    now = NOW + timedelta(hours=6)
    lap = tk.SyncLap(started_at=now - timedelta(minutes=55), last_seconds=40 * 60)
    case = _case("one", 0)
    _link(case, "c")
    # Before the previous lap started (95 min ago) and past the threshold (55 min + the margin).
    case.tickets[0]["sync"]["since"] = (now - timedelta(minutes=100)).isoformat()
    sync = tk.with_read_age(case, now=now, lap=lap)[0]["sync"]
    assert sync["state"] == "out_of_date" and sync["read_overdue"] is True


def test_the_threshold_follows_the_running_lap_when_it_is_longer() -> None:
    now = NOW + timedelta(hours=6)
    lap = tk.SyncLap(started_at=now - timedelta(minutes=55), last_seconds=40 * 60)
    assert tk.read_overdue_after(lap, now) == timedelta(minutes=55) + tk.LAP_MARGIN_CADENCES * CADENCE
    shorter = tk.SyncLap(started_at=now - timedelta(minutes=5), last_seconds=40 * 60)
    assert tk.read_overdue_after(shorter, now) == timedelta(minutes=40) + tk.LAP_MARGIN_CADENCES * CADENCE


def test_lap_floor_is_the_previous_lap_start() -> None:
    assert tk.lap_floor(None) is None
    assert tk.lap_floor(tk.SyncLap(started_at=NOW, last_seconds=None)) == NOW
    assert tk.lap_floor(tk.SyncLap(started_at=NOW, last_seconds=600)) == NOW - timedelta(minutes=10)
