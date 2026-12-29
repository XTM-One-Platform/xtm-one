# SPDX-License-Identifier: Apache-2.0

"""#7270 on PostgreSQL: a remediation decision accepted on any channel stores the end date its card showed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.api.v1 import work_items as work_items_api
from app.models.ctem_case import CtemCaseEvent
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.decisions import gate_answer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_accept_card_close_6752_postgres import (
    PATCH,
    _answer,
    _read,
    _seed,
    world,  # noqa: F401 - fixture
)
from tests.test_work_item_workspace_scope_postgres import _pointed_at_db

pytestmark = pytest.mark.integration

ACCEPT = {"key": "accept_risk", "label": "Accept the risk", "effect": "The case closes."}
#: The channels that ask the person no date.
CHANNELS = ["inbox", "chat", "link"]


def _day(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).date().isoformat()


async def _remediation_card(sessions: Any, world: Any, until: str) -> SimpleNamespace:  # noqa: F811 - the fixture
    """The case waiting on its remediation decision, whose accept option ends on *until*."""
    ids = await _seed(sessions, world, PATCH, {**ACCEPT, "accepted_until": until})
    async with sessions() as session:
        item = await session.get(WorkItem, ids.item)
        item.correlation_key = f"ctem:remediation:{ids.case}"
        waited = await session.scalar(
            select(CtemCaseEvent).where(CtemCaseEvent.case_id == ids.case, CtemCaseEvent.kind == "gate")
        )
        waited.from_value = gate_answer.REMEDIATION_GATE
        await session.commit()
    return ids


async def _answer_on_the_web(sessions: Any, ids: SimpleNamespace, until: datetime) -> None:
    async with sessions() as session:
        person = await session.get(User, ids.person)
        body = work_items_api.WorkItemAnswer(option="accept_risk", text="Compensating rule", accepted_until=until)
        await work_items_api.answer_work_item(str(ids.item), body, user=person)


@pytest.mark.parametrize("channel", CHANNELS)
async def test_the_date_of_the_card_is_the_date_stored(world: Any, channel: str) -> None:  # noqa: F811
    until = _day(200)
    async with scratch_database("ctemacceptdate", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _remediation_card(db.sessions, world, until)
        async with _pointed_at_db(db.sessions):
            await _answer(db.sessions, ids, channel, "accept_risk")
            case, _ = await _read(db.sessions, ids)
            assert case.state == "accepted_risk" and case.accepted_until is not None
            assert case.accepted_until.astimezone(UTC).date().isoformat() == until


@pytest.mark.parametrize("channel", CHANNELS)
async def test_a_card_whose_date_passed_accepts_nothing_until_a_new_date(world: Any, channel: str) -> None:  # noqa: F811
    async with scratch_database("ctemacceptdate", tables=ALL_TABLES, extensions=("vector",)) as db:
        ids = await _remediation_card(db.sessions, world, _day(-2))
        async with _pointed_at_db(db.sessions):
            with pytest.raises(Exception, match="has passed"):
                await _answer(db.sessions, ids, channel, "accept_risk")
            case, _ = await _read(db.sessions, ids)
            assert (case.state, case.accepted_reason, case.accepted_until) == ("waiting_decision", None, None)
            async with db.sessions() as session:
                item = await session.get(WorkItem, ids.item)
                assert item is not None and item.needs_human is True, "the decision still waits for the person"

            picked = datetime.fromisoformat(f"{_day(150)}T23:59:59+00:00")
            await _answer_on_the_web(db.sessions, ids, picked)
            case, _ = await _read(db.sessions, ids)
            assert case.state == "accepted_risk" and case.accepted_until == picked
