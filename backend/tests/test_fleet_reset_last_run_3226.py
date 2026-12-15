"""A fleet's last run and run figures count from its latest factory reset (#3226).

The reset stamps ``fleets.value_measured_since`` (#2580). The Fleets list card
(``fleet_views.fleet_card_facts``) shows no last run from before that mark, the
health and the About run figures read only the runs since it
(``fleet_views.runs_since_reset``), and the list exposes the mark as ``reset_at``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.api.v1.schemas.fleet import FleetResponse
from app.services.fleet_views import (before_reset, fleet_card_facts,
                                      fleet_reset_at, runs_since_reset)
from sqlalchemy import true


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, *answers):
        self._answers = list(answers)

    async def execute(self, _query):
        return _Result(self._answers.pop(0))


RESET = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def _fleet(mark=None):
    return SimpleNamespace(id=uuid.uuid4(), is_builtin=True, value_measured_since=mark)


def _session(fleet, agent, last_run):
    return _Session(
        [(fleet.id, agent)],
        [(agent, "ctem-loop-orchestrator", True, "Loop", False, None)],
        [(agent, last_run)],
    )


@pytest.mark.asyncio
async def test_a_run_from_before_the_reset_never_dates_the_card():
    fleet, agent = _fleet(RESET), uuid.uuid4()
    facts = await fleet_card_facts(_session(fleet, agent, RESET - timedelta(hours=16)), [fleet], run_scope=True)
    assert facts[fleet.id].last_run_at is None
    assert facts[fleet.id].automations.enabled == 0


@pytest.mark.asyncio
async def test_a_run_after_the_reset_dates_the_card_again():
    fleet, agent = _fleet(RESET), uuid.uuid4()
    after = RESET + timedelta(minutes=5)
    facts = await fleet_card_facts(_session(fleet, agent, after), [fleet], run_scope=True)
    assert facts[fleet.id].last_run_at == after


@pytest.mark.asyncio
async def test_a_fleet_never_reset_keeps_its_last_run():
    fleet, agent = _fleet(None), uuid.uuid4()
    old = RESET - timedelta(days=3)
    facts = await fleet_card_facts(_session(fleet, agent, old), [fleet], run_scope=True)
    assert facts[fleet.id].last_run_at == old


def test_the_reset_mark_is_the_value_mark():
    assert fleet_reset_at(_fleet(RESET)) == RESET
    assert fleet_reset_at(_fleet(None)) is None
    assert before_reset(_fleet(RESET), RESET - timedelta(seconds=1))
    assert not before_reset(_fleet(RESET), RESET)
    assert not before_reset(_fleet(None), RESET - timedelta(days=1))


def test_the_run_scope_is_narrowed_to_the_runs_since_the_reset():
    scope = true()
    assert runs_since_reset(_fleet(None), scope) is scope
    narrowed = runs_since_reset(_fleet(RESET), scope)
    assert narrowed is not scope
    assert "assignment_runs.created_at >=" in str(narrowed)


def test_the_fleet_response_exposes_reset_at():
    assert "reset_at" in FleetResponse.model_fields
    assert FleetResponse.model_fields["reset_at"].default is None
