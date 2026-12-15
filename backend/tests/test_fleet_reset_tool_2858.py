"""The ``reset_fleet`` platform tool (#2858), without a database.

It wraps :func:`app.services.fleet_reset.reset_builtin_fleet` with the REST
route's rules: administrators only, a dry run by default that writes nothing,
``confirm_name`` equal to the fleet name before a real reset, the service's
refusals answered as text (never raised), the ``fleet_reset`` audit row, and
an answer that names the new "value measured since" mark (#2580) and reads the
fleet back.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from app.services import fleet_reset, fleet_views
from app.services.builtin_tools import fleets as fleet_tools
from app.services.fleet_reset import (RESET_CONFIRM_MISMATCH,
                                      RESET_REFUSED_CUSTOM, FleetResetOutcome)
from app.services.fleet_views import AutomationCounts, FleetAutomationState
from app.services.fleets import FleetActionRefusedError


class _Session:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def flush(self) -> None:
        return None


@pytest.fixture
def world(monkeypatch):
    db = _Session()
    user = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    fleet = SimpleNamespace(
        id=uuid.uuid4(), name="CTEM", slug="ctem", is_company_managed=True, is_builtin=True, autonomy_level="full_gates"
    )
    calls: list[bool] = []
    audited: list[dict] = []

    @asynccontextmanager
    async def _factory():
        yield db

    async def _load(_db, _uid):
        return user

    async def _manageable(_db, _model, _uid, _entity_uuid, **_kw):
        return fleet, None

    async def _reset(_db, _fleet, *, actor, dry_run, request=None):
        calls.append(dry_run)
        outcome = FleetResetOutcome(automations=4, run_as_cleared=2, agents=3, bindings=5, pins=1)
        outcome.before = {"autonomy_level": "medium", "open_gates": 1, "open_items": 2, "approval_pins": {"x": "y"}}
        if not dry_run:
            outcome.autonomy_level = "full_gates"
            outcome.value_measured_since_to = "2026-11-28T19:30:00+00:00"
        return outcome

    async def _log_audit(_db, **kw):
        audited.append(kw)

    async def _state(_db, _fleet):
        return FleetAutomationState(counts=AutomationCounts(total=4, enabled=0))

    monkeypatch.setattr(fleet_tools.database, "async_session", _factory)
    monkeypatch.setattr(fleet_tools._builder, "_load_caller_user_for_builder", _load)
    monkeypatch.setattr(fleet_tools._builder, "_load_manageable_entity_for_builder", _manageable)
    monkeypatch.setattr(fleet_reset, "reset_builtin_fleet", _reset)
    monkeypatch.setattr("app.services.audit.log_audit", _log_audit)
    monkeypatch.setattr(fleet_views, "fleet_automation_state", _state)
    return SimpleNamespace(db=db, user=user, fleet=fleet, calls=calls, audited=audited)


async def _call(world, **args) -> str:
    _defs, executor = fleet_tools.build_fleet_tools(str(world.user.id))
    return await executor.handler("reset_fleet")(fleet_id=str(world.fleet.id), **args)


@pytest.mark.asyncio
async def test_the_default_is_a_dry_run_that_counts_and_audits_nothing(world):
    answer = await _call(world)
    assert world.calls == [True]
    assert answer.startswith("Dry run, nothing was saved.")
    assert "Automations set back to not set up: 4; run-as cleared: 2" in answer
    assert "confirm_name exactly 'CTEM'" in answer
    assert world.audited == []


@pytest.mark.asyncio
async def test_a_wrong_name_is_refused_before_the_service_runs(world):
    answer = await _call(world, dry_run=False, confirm_name="ctem")
    assert answer.startswith(RESET_CONFIRM_MISMATCH)
    assert world.calls == [] and world.audited == []
    assert (world.db.commits, world.db.rollbacks) == (0, 1)


@pytest.mark.asyncio
async def test_the_right_name_resets_audits_and_names_the_value_mark(world):
    answer = await _call(world, dry_run=False, confirm_name=" CTEM ")
    assert world.calls == [False]
    assert answer.startswith("Fleet **CTEM** reset to its factory state:")
    assert "Value measured since: 2026-11-28T19:30:00+00:00 (reset)" in answer
    assert "Automations: " in answer and "0 of 4 on" in answer
    assert [a["action"] for a in world.audited] == ["fleet_reset", "autonomy_level_change"]
    assert world.audited[0]["details"]["changes"]["value_measured_since"]["to"] == "2026-11-28T19:30:00+00:00"
    assert world.audited[1]["details"]["reason"] == "fleet_reset"
    assert world.db.commits == 1


@pytest.mark.asyncio
async def test_a_non_admin_is_refused_and_nothing_is_written(world):
    world.user.is_admin = False
    answer = await _call(world)
    assert answer == "Only an administrator can reset a fleet. Nothing was saved."
    assert world.calls == [] and (world.db.commits, world.db.rollbacks) == (0, 1)


@pytest.mark.asyncio
async def test_a_service_refusal_is_answered_as_text(world, monkeypatch):
    async def _refuse(_db, _fleet, **_kw):
        raise FleetActionRefusedError(422, RESET_REFUSED_CUSTOM)

    monkeypatch.setattr(fleet_reset, "reset_builtin_fleet", _refuse)
    answer = await _call(world, dry_run=False, confirm_name="CTEM")
    assert answer == f"{RESET_REFUSED_CUSTOM} Nothing was saved."
    assert world.audited == [] and world.db.commits == 0


def test_the_tool_is_in_the_fleets_suite_and_dry_runs_by_default():
    from app.services.builtin_tool_wiring import sub_suite_functions

    definitions, _executor = fleet_tools.build_fleet_tools("")
    tool = next(d for d in definitions if d.name == "reset_fleet")
    assert tool.input_schema["properties"]["dry_run"]["default"] is True
    assert tool.input_schema["required"] == ["fleet_id"]
    assert tool.source == "builtin:platform"
    assert "reset_fleet" in sub_suite_functions("fleets")
