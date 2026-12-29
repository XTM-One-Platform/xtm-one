# SPDX-License-Identifier: Apache-2.0

"""#7249 on PostgreSQL: which decision items nobody has to answer any more (``gate_item_ended``)."""

from __future__ import annotations

import uuid

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import ctem_gate_order
from app.services.ctem_decision_groups import GROUPED_REASON_LEAD

pytestmark = pytest.mark.integration

CASE = "33333333-3333-4333-8333-333333333333"
KEY = f"ctem:validation:{CASE}"


async def test_a_decision_ends_with_its_answer_and_waits_again_when_asked_again() -> None:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with (
        scratch_database("ctemgateitemended", tables=ALL_TABLES, extensions=("vector",)) as database,
        database.sessions() as db,
    ):
        user = User(email=f"{uuid.uuid4().hex}@example.com", full_name="Owner")
        db.add(user)
        await db.flush()

        async def item(key: str = KEY, **fields: object) -> WorkItem:
            row = WorkItem(user_id=user.id, title="Re-test?", correlation_key=key, **fields)
            db.add(row)
            await db.flush()
            return row

        async def ended(row: WorkItem) -> bool:
            await db.flush()
            return await ctem_gate_order.gate_item_ended(db, CASE, row.id)

        asked = await item(status="blocked", needs_human=True)
        assert not await ended(asked)
        asked.status, asked.needs_human = "open", False
        assert await ended(asked)
        asked.status, asked.needs_human = "blocked", True
        assert not await ended(asked)
        asked.status = "cancelled"
        assert await ended(asked)

        # A decision grouped on another card still waits; an item of another case or an unknown id says nothing.
        grouped = await item(status="blocked", needs_human=False, blocked_reason=f"{GROUPED_REASON_LEAD} card")
        assert not await ended(grouped)
        assert not await ended(await item(key=f"ctem:validation:{uuid.uuid4()}", status="done", needs_human=False))
        assert not await ctem_gate_order.gate_item_ended(db, CASE, uuid.uuid4())
        assert await ctem_gate_order.open_gate_item_keys(db, CASE) == {KEY}
