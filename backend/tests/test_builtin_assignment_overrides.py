"""Operator overrides of built-in assignments (#5350, slice 1).

An operator may set the execution settings of a seeded assignment of a built-in
agent (concurrency, iteration, time and wait budgets, retries); the value is kept
apart from the seeded row and laid back over it by every boot. The seeded
definition stays read-only, a reset restores the seeded value, and the
company-managed and manage gates still apply.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.agents.builtin_agents import builtin_assignment_write_allowed
from app.api.v1.helpers import writable_assignment_error
from app.api.v1.schemas.assignment import UpdateAssignmentRequest
from app.services import builtin_overrides as bo
from fastapi import HTTPException
from tests.test_builtin_assignments_never_disabled import _Result
from tests.test_builtin_hitl_endpoint_wiring import (_admin, _assignment,
                                                     _assignment_agent,
                                                     _invoke_assignment_update,
                                                     _member)

SLUG = "ctem-discovery-analyst"
NAME = "Weekly discovery assessment"


@pytest.fixture(autouse=True)
def _xtm_one_mode(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "platform_mode", "xtm_one", raising=False)


def _seed_entry(**extra) -> dict:
    return {
        "agent_slug": SLUG,
        "name": NAME,
        "description": "Test entry",
        "trigger_type": "platform_event",
        "trigger_config": {"event": "assignment.paused"},
        "prompt": "Assess the discovery stage.",
        "enabled": True,
        **extra,
    }


@pytest.fixture
def seeded(monkeypatch):
    """One seeded assignment on a built-in agent, its seed entry registered."""
    monkeypatch.setattr("app.agents.builtin_agents.BUILTIN_ASSIGNMENTS", [_seed_entry()], raising=True)
    agent = _assignment_agent()
    agent.slug = SLUG
    assignment = _assignment(agent.id)
    assignment.name = NAME
    assignment.trigger_type = "platform_event"
    assignment.trigger_config = {"event": "assignment.paused", "max_concurrent_runs": 1}
    assignment.max_iterations = None
    assignment.wait_policy = None
    assignment.timeout_seconds = 300
    return agent, assignment


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("written", "trigger_config", "expected"),
    [
        ({"max_iterations"}, None, True),
        ({"wait_policy", "timeout_seconds", "enabled"}, None, True),
        ({"trigger_config"}, {"max_concurrent_runs": 3}, True),
        ({"trigger_config"}, {"event": "assignment.paused", "max_concurrent_runs": 3}, True),
        ({"trigger_config"}, {"event": "work_item.done"}, False),
        ({"prompt"}, None, False),
        ({"max_iterations", "prompt"}, None, False),
        ({"trigger_type"}, None, False),
    ],
)
def test_the_gate_opens_the_execution_settings_only(seeded, written, trigger_config, expected):
    agent, assignment = seeded
    assert builtin_assignment_write_allowed(agent, assignment, written, trigger_config=trigger_config) is expected


def test_an_unseeded_assignment_on_a_builtin_agent_gets_no_override(seeded):
    agent, assignment = seeded
    assignment.name = "Not in the seed"
    assert builtin_assignment_write_allowed(agent, assignment, {"max_iterations"}) is False


def test_the_company_managed_gate_still_applies(seeded):
    agent, assignment = seeded
    assignment.is_company_managed = True
    err = writable_assignment_error(
        assignment,
        agent,
        _member(),
        [],
        action="edit",
        allow_builtin=builtin_assignment_write_allowed(agent, assignment, {"max_iterations"}),
    )
    assert err == "Only admins can edit company-managed assignments."


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


def test_values_are_bounded():
    assert bo.normalize_override_value("max_concurrent_runs", 3) == 3
    assert bo.normalize_override_value("max_iterations", None) is None
    assert bo.normalize_override_value("wait_policy", {"total_seconds": 600}) == {"total_seconds": 600}
    with pytest.raises(bo.OverrideError):
        bo.normalize_override_value("max_concurrent_runs", 11, trigger_type="work_item")
    with pytest.raises(bo.OverrideError):
        bo.normalize_override_value("max_concurrent_runs", True)
    with pytest.raises(bo.OverrideError):
        bo.normalize_override_value("timeout_seconds", 99999)
    with pytest.raises(bo.OverrideError):
        bo.normalize_override_value("prompt", "x")


def test_a_trigger_change_outside_the_override_keys_is_not_an_override():
    stored = {"event": "a", "max_concurrent_runs": 1}
    assert bo.override_only_trigger_change(stored, {"max_concurrent_runs": 4}) == {"max_concurrent_runs": 4}
    assert bo.override_only_trigger_change(stored, {"event": "a", "max_concurrent_runs": 4}) == {
        "max_concurrent_runs": 4
    }
    assert bo.override_only_trigger_change(stored, {"event": "b"}) is None
    assert bo.override_only_trigger_change(stored, "nope") is None


def test_apply_keeps_the_seeded_trigger_and_skips_unknown_names():
    row = SimpleNamespace(trigger_config={"event": "a"}, max_iterations=None)
    applied = bo.apply_assignment_override(row, {"max_concurrent_runs": 3, "max_iterations": 40, "gone": 1})
    assert sorted(applied) == ["max_concurrent_runs", "max_iterations"]
    assert row.trigger_config == {"event": "a", "max_concurrent_runs": 3}
    assert row.max_iterations == 40


# ---------------------------------------------------------------------------
# PUT /assignments/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_overrides_concurrency_and_wait_policy(monkeypatch, seeded):
    agent, assignment = seeded
    written: list = []

    async def _write(_db, *, agent, assignment, values, user_id, reset=()):
        written.append(values)
        bo.apply_assignment_override(assignment, values)
        return values

    monkeypatch.setattr("app.services.builtin_overrides.write_override", _write)

    await _invoke_assignment_update(
        monkeypatch,
        UpdateAssignmentRequest(trigger_config={"max_concurrent_runs": 3}, wait_policy={"total_seconds": 600}),
        agent,
        assignment,
        _admin(),
    )

    assert written == [{"max_concurrent_runs": 3, "wait_policy": {"total_seconds": 600}}]
    assert assignment.trigger_config == {"event": "assignment.paused", "max_concurrent_runs": 3}
    assert assignment.wait_policy == {"total_seconds": 600}


@pytest.mark.asyncio
async def test_the_seeded_definition_stays_read_only(monkeypatch, seeded):
    agent, assignment = seeded
    with pytest.raises(HTTPException) as exc:
        await _invoke_assignment_update(
            monkeypatch,
            UpdateAssignmentRequest(max_iterations=40, prompt="rewritten"),
            agent,
            assignment,
            _admin(),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "Cannot edit assignments on built-in agents."


@pytest.mark.asyncio
async def test_a_bad_override_is_refused_before_any_write(monkeypatch, seeded):
    agent, assignment = seeded
    with pytest.raises(HTTPException) as exc:
        await _invoke_assignment_update(
            monkeypatch,
            UpdateAssignmentRequest(timeout_seconds=99999),
            agent,
            assignment,
            _admin(),
        )
    assert exc.value.status_code == 422
    assert assignment.timeout_seconds == 300


# ---------------------------------------------------------------------------
# Store, reset, view
# ---------------------------------------------------------------------------


def _db_with_row(row):
    db = MagicMock()
    db.execute = AsyncMock(return_value=_Result(scalar=row, items=[row] if row else []))
    db.delete = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_write_then_reset_restores_the_seeded_value(seeded):
    agent, assignment = seeded
    db = _db_with_row(None)
    stored = await bo.write_override(
        db, agent=agent, assignment=assignment, values={"max_concurrent_runs": 3}, user_id=uuid.uuid4()
    )
    assert stored == {"max_concurrent_runs": 3}
    row = db.add.call_args.args[0]
    assert (row.agent_slug, row.assignment_name, row.overrides) == (SLUG, NAME, {"max_concurrent_runs": 3})
    assert assignment.trigger_config["max_concurrent_runs"] == 3

    db = _db_with_row(row)
    stored = await bo.write_override(
        db, agent=agent, assignment=assignment, values={}, reset=["max_concurrent_runs"], user_id=None
    )
    assert stored == {}
    db.delete.assert_awaited_once_with(row)
    # The seed caps an event trigger at one run: the reset gives that back now.
    assert assignment.trigger_config["max_concurrent_runs"] == 1


@pytest.mark.asyncio
async def test_an_unknown_reset_is_refused(seeded):
    agent, assignment = seeded
    with pytest.raises(bo.OverrideError):
        await bo.write_override(
            _db_with_row(None), agent=agent, assignment=assignment, values={}, reset=["prompt"], user_id=None
        )


def test_the_view_shows_seeded_override_and_effective(seeded):
    agent, assignment = seeded
    assignment.trigger_config = {"event": "assignment.paused", "max_concurrent_runs": 3}
    view = bo.override_view(agent, assignment, {"max_concurrent_runs": 3})
    assert view["max_concurrent_runs"] == {"seeded": 1, "override": 3, "effective": 3}
    assert view["timeout_seconds"] == {"seeded": 300, "effective": 300}


# ---------------------------------------------------------------------------
# Boot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_boot_lays_the_override_back(seeded):
    _agent, rewritten = seeded
    # What the seed just wrote: its own cap of one run on an event trigger.
    rewritten.trigger_config = {"event": "assignment.paused", "max_concurrent_runs": 1}
    override = SimpleNamespace(
        agent_slug=SLUG,
        assignment_name=NAME,
        overrides={"max_concurrent_runs": 3, "wait_policy": {"total_seconds": 600}},
    )
    gone = SimpleNamespace(agent_slug=SLUG, assignment_name="Retired", overrides={"max_iterations": 5})
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_Result(items=[override, gone]), _Result(scalar=rewritten, items=[rewritten])])
    db.commit = AsyncMock()

    assert await bo.reapply_builtin_assignment_overrides(db) == 1

    assert rewritten.trigger_config == {"event": "assignment.paused", "max_concurrent_runs": 3}
    assert rewritten.wait_policy == {"total_seconds": 600}
    db.commit.assert_awaited_once()
