"""A merge keeps every ticket that is not finished, and names the finished ones it lets go of (#7250)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCase, CtemCaseEvent
from tests.test_ctem_case_merge_row_lock_7243_postgres import Sessions, _database, _merge, _seed

pytestmark = pytest.mark.integration


def _tickets(prefix: str, count: int, status: str = "open") -> list[dict[str, Any]]:
    return [{"integration": "jira", "key": f"{prefix}-{n}", "status": status} for n in range(count)]


async def _merged(
    sessions: Sessions, base: list[dict[str, Any]], *others: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str | None]]:
    """The survivor's tickets once *others* are merged into it, and the evidence of its merge events in order."""
    names = ["a", "b"][: len(others)]
    world = await _seed(sessions, *names)
    ids: list[uuid.UUID] = [getattr(world, name) for name in names]
    async with sessions() as session:
        for case_id, tickets in zip([world.base, *ids], [base, *others], strict=True):
            case = await session.get(CtemCase, case_id)
            assert case is not None
            case.tickets = tickets
        await session.commit()
    async with sessions() as session:
        await _merge(session, world, world.base, *ids)
        await session.commit()
    async with sessions() as session:
        survivor = await session.get(CtemCase, world.base)
        assert survivor is not None
        rows = await session.execute(
            select(CtemCaseEvent.from_value, CtemCaseEvent.evidence).where(
                CtemCaseEvent.case_id == world.base, CtemCaseEvent.kind == "merge"
            )
        )
        said = {source: evidence for source, evidence in rows.all()}
        return survivor.tickets, [said[str(i)] for i in ids]


async def test_two_cases_with_eleven_open_tickets_each_keep_all_twenty_two() -> None:
    async with _database() as sessions:
        base, other = _tickets("B", 11), _tickets("A", 11)
        assert await _merged(sessions, base, other) == ([*base, *other], [None])


async def test_only_finished_tickets_go_and_the_merge_event_names_them() -> None:
    async with _database() as sessions:
        done, base, one, two = _tickets("D", 4, "done"), _tickets("B", 8), _tickets("A", 6), _tickets("C", 5)
        tickets, said = await _merged(sessions, [*done, *base], one, two)
        assert tickets == [done[3], *base, *one, *two]
        assert said == [None, "Finished tickets no longer listed on the case: D-0 (done), D-1 (done), D-2 (done)"]


async def test_twenty_tickets_or_fewer_are_left_as_they_are() -> None:
    async with _database() as sessions:
        base, other = _tickets("D", 10, "done"), _tickets("A", 10, "cancelled")
        assert await _merged(sessions, base, other) == ([*base, *other], [None])


async def test_a_creation_the_merged_case_sent_and_never_saw_answered_moves_with_it() -> None:
    async with _database() as sessions:
        sync = {"pending_create": True, "attempted_at": "2026-12-29T08:00:00+00:00", "correlation": "xtm-ctem-x"}
        sent = {"integration": "jira", "key": "", "status": "open", "sync": sync}
        refused = {**sent, "sync": {"pending_create": True, "error": "HTTP 422"}}
        assert (await _merged(sessions, _tickets("B", 1), [refused], [sent]))[0] == [*_tickets("B", 1), sent]
