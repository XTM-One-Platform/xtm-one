"""The seeded fleet health rows report a refresh only when they were stale (#4389).

The boot backfill commits only when something changed; an existing listener
whose prompt or trigger an upgrade rewrote must count, and one already current
must not, so a quiet boot writes nothing.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.services.fleets import (FLEET_HEALTH_ANSWERED_NAME,
                                 FLEET_PAST_DUE_NAME,
                                 ensure_fleet_health_answered,
                                 ensure_fleet_health_check,
                                 ensure_fleet_past_due_listener,
                                 fleet_health_answered_prompt,
                                 fleet_health_answered_trigger,
                                 fleet_health_check_gate,
                                 fleet_health_check_prompt,
                                 fleet_past_due_prompt, fleet_past_due_trigger)


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, _stmt: object) -> Any:
        rows = self.rows
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows, first=lambda: rows[0]))

    def add(self, _row: Any) -> None:  # pragma: no cover - an existing row is never re-added
        raise AssertionError("no new row expected")


def _fleet() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), name="Desk", health_check=None)


def _agent() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False)


@pytest.mark.asyncio
async def test_a_stale_answer_listener_is_reported_then_quiet() -> None:
    fleet, agent = _fleet(), _agent()
    row = SimpleNamespace(
        name=FLEET_HEALTH_ANSWERED_NAME,
        trigger_type="platform_event",
        trigger_config=fleet_health_answered_trigger(),
        prompt="stale",
        ai_label=False,
    )
    db = cast(Any, _Db([row]))
    refreshed: list[Any] = []
    assert not await ensure_fleet_health_answered(db, fleet, agent, refreshed=refreshed)
    assert refreshed == [row] and row.prompt == fleet_health_answered_prompt(fleet)
    again: list[Any] = []
    assert not await ensure_fleet_health_answered(db, fleet, agent, refreshed=again)
    assert again == []


@pytest.mark.asyncio
async def test_a_stale_overdue_listener_takes_the_trigger_and_is_reported_then_quiet() -> None:
    fleet, agent = _fleet(), _agent()
    row = SimpleNamespace(
        name=FLEET_PAST_DUE_NAME,
        trigger_type="platform_event",
        trigger_config={k: v for k, v in fleet_past_due_trigger().items() if k != "filter"},
        prompt=fleet_past_due_prompt(fleet),
        ai_label=False,
    )
    db = cast(Any, _Db([row]))
    refreshed: list[Any] = []
    assert not await ensure_fleet_past_due_listener(db, fleet, agent, refreshed=refreshed)
    assert refreshed == [row] and row.trigger_config == fleet_past_due_trigger()
    again: list[Any] = []
    assert not await ensure_fleet_past_due_listener(db, fleet, agent, refreshed=again)
    assert again == []


@pytest.mark.asyncio
async def test_a_current_health_check_is_not_reported_and_a_renamed_fleet_is() -> None:
    fleet, agent = _fleet(), _agent()
    row = SimpleNamespace(
        activation_check=fleet_health_check_gate(fleet.id), prompt=fleet_health_check_prompt(fleet), ai_label=False
    )
    db = cast(Any, _Db([row]))
    quiet: list[Any] = []
    assert not await ensure_fleet_health_check(db, fleet, agent, refreshed=quiet)
    assert quiet == []
    fleet.name = "Renamed desk"
    refreshed: list[Any] = []
    assert not await ensure_fleet_health_check(db, fleet, agent, refreshed=refreshed)
    assert refreshed == [row] and "'Renamed desk'" in row.prompt
