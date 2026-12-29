"""The new-signal recheck reads the open cases of an organization once a pass, not once a row (#6221).

Seen on ctem.one (19 Dec 2026, build 1.261219.0-dev.f499f47): after the prefetch fix of #6232 the
remaining cost of a recheck pass was the decision step, 0.15-0.25 s a row. Every held row of an EDR
burst is ``watchlist`` and :func:`join_held_signal` looked for the open case covering its fix with one
read of every open case of the organization (``covering_case`` -> ``_open_cases``) per row. A pass now
reads them once (:func:`open_cases_per_pass`); a case the pass opens is seen by the next row, a rolled
back row drops the read, and opening a case always reads fresh under its key lock (no duplicate case).
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_open
from app.services.ctem.scoping import case_join, open_cases, pending_events
from tests.test_ctem_case_upgrade_family_3197 import NOW, _db, _opening_on, _Session, _signal  # noqa: F401 (fixture)

PACKAGE, REPO = "tar", "acme/web"
#: The measured cost of one read of every open case of the organization on ctem.one (19 Dec 2026).
OPEN_CASES_READ_SECONDS = 0.2


class _TimedSession(_Session):
    """The fake session of #3197 whose read of the open cases costs what it cost on ctem.one."""

    def __init__(self) -> None:
        super().__init__()
        self.open_case_reads = 0

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        if "ctem_cases.state IN" in str(_statement):
            self.open_case_reads += 1
            await asyncio.sleep(OPEN_CASES_READ_SECONDS)
        return await super().execute(_statement, *_a, **_k)


def _held(fixed: str) -> Any:
    signal = _signal(fixed, package=PACKAGE)
    signal.state = "watchlist"
    signal.decision = {
        "outcome": "watchlist",
        "state": "watchlist",
        "reason_code": "score_missing",
        "reason_params": {},
    }
    return signal


async def _open_case(session: _Session, fixed: str = "8.0.2") -> Any:
    case = await case_open.open_from_signal(
        _db(session), _signal(fixed, package=PACKAGE), events=pending_events.PendingEvents(), now=NOW
    )
    assert case is not None
    return case


@pytest.mark.asyncio
async def test_a_25_row_batch_of_held_rows_joins_in_under_5_seconds_with_one_open_case_read() -> None:
    session = _TimedSession()
    case = await _open_case(session)
    session.open_case_reads = 0
    rows = [_held("8.0.0") for _ in range(25)]
    started = time.monotonic()
    with open_cases.open_cases_per_pass():
        for index, row in enumerate(rows):
            joined = await case_join.join_held_signal(_db(session), row, now=NOW + timedelta(seconds=index))
            assert joined is case
    took = time.monotonic() - started
    # One read for the batch; per row it was 25 reads, 25 x 0.2 s = 5 s on the decide step alone.
    assert session.open_case_reads == 1
    assert took < 5.0
    assert all(row.case_id == case.id for row in rows)


@pytest.mark.asyncio
async def test_outside_a_pass_every_join_reads_the_open_cases_as_before() -> None:
    session = _TimedSession()
    await _open_case(session)
    session.open_case_reads = 0
    for row in [_held("8.0.0") for _ in range(3)]:
        await case_join.join_held_signal(_db(session), row, now=NOW)
    assert session.open_case_reads == 3


@pytest.mark.asyncio
async def test_a_case_opened_inside_the_pass_is_joined_by_the_next_held_row() -> None:
    session = _TimedSession()
    with open_cases.open_cases_per_pass():
        # The pass reads the open cases first (none), then opens one: the next row must see it.
        assert await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW) is None
        case = await _open_case(session)
        joined = await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW + timedelta(minutes=1))
    assert joined is case
    assert len(session.cases) == 1


@pytest.mark.asyncio
async def test_opening_a_case_reads_the_open_cases_fresh_inside_a_pass() -> None:
    session = _TimedSession()
    with open_cases.open_cases_per_pass():
        assert await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW) is None
        reads = session.open_case_reads
        first = await _open_case(session)
        assert session.open_case_reads > reads
        # A second opening of the same fix joins the first, never a second case.
        second = await _open_case(session)
    assert second is first and len(session.cases) == 1


@pytest.mark.asyncio
async def test_a_rolled_back_row_drops_the_pass_read() -> None:
    session = _TimedSession()
    await _open_case(session)
    session.open_case_reads = 0
    with open_cases.open_cases_per_pass():
        await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW)
        open_cases.forget_pass_open_cases()
        await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW)
    assert session.open_case_reads == 2


@pytest.mark.asyncio
async def test_a_case_closed_during_the_pass_is_no_longer_joined() -> None:
    session = _TimedSession()
    case = await _open_case(session)
    with open_cases.open_cases_per_pass():
        assert await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW) is case
        case.state = "resolved"
        assert await case_join.join_held_signal(_db(session), _held("8.0.0"), now=NOW) is None
