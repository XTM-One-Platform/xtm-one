"""The seeded "Overdue work items" listener re-reads what an item names (#3483).

An overdue item's description is a snapshot taken when it was filed: the
listener re-reads the objects it references before restating them, writes a
value that moved as current and flags the item's text as outdated, without
rewriting its description. Existing listeners take the prompt at upgrade.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.fleets import FLEET_PAST_DUE_NAME, ensure_fleet_past_due_listener, fleet_past_due_prompt
from app.services.work_item_past_due import PAST_DUE_EVENT


def _fleet() -> Any:
    return cast(Any, SimpleNamespace(id=uuid.uuid4(), name="Desk"))


def _prompt() -> str:
    return fleet_past_due_prompt(_fleet())


def test_the_prompt_re_reads_the_referenced_objects_before_restating_them() -> None:
    prompt = _prompt()
    assert "re-read with their own tools the objects it references" in prompt
    assert "a CTEM case, a linked decision, a pull request" in prompt
    assert "never repeat a value from its text" in prompt
    # Second occurrence (#3483 comment): a run read only the linked decision and relayed
    # the case's old target; every referenced object, through a decision too, is re-read.
    assert "every one of them, the objects a linked decision names included" in prompt
    assert "before restating or summarising what it asks" in prompt
    # The re-read comes before the note that makes the item move.
    assert prompt.index("re-read with their own tools") < prompt.index("add a note naming the overdue date")


def test_a_value_that_moved_is_written_as_current_and_the_item_flagged_outdated() -> None:
    prompt = _prompt()
    assert "write the current value in your note and say the item's text is outdated" in prompt
    assert "never rewrite its description" in prompt


def test_nothing_else_now_scopes_the_writes_only() -> None:
    prompt = _prompt()
    assert "Nothing else." not in prompt
    assert "Reads are free; no other write than the ones above." in prompt


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    async def execute(self, _stmt: object) -> Any:
        rows = self._rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


@pytest.mark.asyncio
async def test_an_existing_listener_takes_the_re_read_prompt_on_upgrade() -> None:
    old = SimpleNamespace(
        name=FLEET_PAST_DUE_NAME,
        trigger_type="platform_event",
        trigger_config={"event": PAST_DUE_EVENT, "scope": "fleet"},
        prompt="Read it with get_work_item. Nothing else.",
        ai_label=True,
    )
    fleet = _fleet()
    agent = cast(Any, SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False))
    assert not await ensure_fleet_past_due_listener(cast(Any, _Db([old])), fleet, agent)
    assert old.prompt == fleet_past_due_prompt(fleet)
    assert "re-read with their own tools the objects it references" in old.prompt
