"""The detection desk Coverage Reporter reads the desk's work items, never writes them (#3764).

The weekly coverage report lists each open gap with its remediation item. The item id was
copied from the desk's shared state and never checked: a remediation item cancelled, deleted
with its CTEM case or never filed stayed reported as live. The Reporter now holds the
work-item reads (``list_work_items``, ``get_work_item``) and no work-item write, and its
report sorts the open gaps into three lists apart.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jsonschema  # type: ignore[import-untyped]

from app.agents import openaev_detection_desk as desk
from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.seed import _sync_agent_fields
from app.models.agent import Agent
from app.services import assignment_engine
from app.services.builtin_tools import filter_builtin_tools

_WRITES = ("create_work_item", "update_work_item", "claim_work_item", "complete_work_item")
_PERSONA = Path(desk.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{desk.COVERAGE_REPORTER}.md"


def _definition() -> dict[str, Any]:
    return next(a for a in BUILTIN_AGENTS if a["slug"] == desk.COVERAGE_REPORTER)


def _seeded(row: Agent | None = None) -> Agent:
    data = _definition()
    agent = row or Agent(slug=data["slug"], name=data["name"])
    _sync_agent_fields(agent, data)
    return agent


async def _offered(agent: Agent) -> list[str]:
    """The coordination functions a run offers *agent*: wired as the run wires them (the gate's
    executor, #8682), then narrowed by its allow list as the run's turn narrows them."""
    holder = SimpleNamespace(
        id=uuid.uuid4(),
        name=agent.name,
        builtin_tool_ids=agent.builtin_tool_ids,
        builtin_allowed_tools=agent.builtin_allowed_tools,
        is_company_managed=False,
        integration_bindings={},
    )
    run = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4(), is_company_managed=False)
    assignment = SimpleNamespace(id=uuid.uuid4(), name="Weekly coverage report", integration_bindings={})
    build: Any = assignment_engine._activation_check_executor
    executor = await build(
        None,
        tool="list_work_items",
        run=run,
        agent=holder,
        assignment=assignment,
        effective_user_id=run.user_id,
    )
    kept = filter_builtin_tools(executor.all_tools, agent.builtin_allowed_tools)
    return [definition.name for definition in kept]


def _coordination(agent: Agent) -> list[str]:
    allowed = agent.builtin_allowed_tools or {}
    return list(allowed.get("coordination") or [])


def test_the_reporter_is_seeded_with_the_work_item_reads_and_no_write() -> None:
    agent = _seeded()
    allowed = _coordination(agent)
    assert "coordination" in (agent.builtin_tool_ids or [])
    assert {"list_work_items", "get_work_item"} <= set(allowed)
    assert not set(_WRITES) & set(allowed)
    assert "delegate_to_assignment" not in allowed
    # The shared-state reads it had before stay.
    assert {"get_shared_state", "list_shared_state"} <= set(allowed)


async def test_the_reporter_is_offered_the_reads_and_never_a_write() -> None:
    offered = await _offered(_seeded())
    assert "list_work_items" in offered
    assert "get_work_item" in offered
    assert "get_shared_state" in offered
    for name in _WRITES:
        assert name not in offered, name


def test_an_existing_reporter_row_gets_the_new_scope_at_seed_sync() -> None:
    row = Agent(slug=desk.COVERAGE_REPORTER, name="Coverage Reporter")
    row.builtin_tool_ids = ["coordination", "files"]
    row.builtin_allowed_tools = {"coordination": ["get_shared_state", "set_shared_state"]}
    agent = _seeded(row)
    assert {"list_work_items", "get_work_item"} <= set(_coordination(agent))
    assert not set(_WRITES) & set(_coordination(agent))


def test_the_report_lists_a_cancelled_item_and_a_gap_without_item_apart() -> None:
    schema = _definition()["output_schema"]
    report = {
        "headline": "Two open gaps have no live remediation item.",
        "coverage": {"prevention": 0.5, "detection": 0.4, "logging": 0.9},
        "closed_gaps": [],
        "open_gaps": ["T1059 on srv-1: no rule (item a1b2c3d4, in progress)"],
        "gaps_item_not_live": ["T1003 on dc-1: no log (item e5f6a7b8, cancelled)"],
        "gaps_without_item": ["T1021 on srv-2: broken collector"],
        "missing_context": [],
    }
    jsonschema.validate(report, schema)
    for field in ("gaps_item_not_live", "gaps_without_item"):
        assert field in schema["required"], field
        missing = {k: v for k, v in report.items() if k != field}
        try:
            jsonschema.validate(missing, schema)
        except jsonschema.ValidationError:
            continue
        raise AssertionError(f"a report without {field} validated")


def test_the_persona_reads_the_live_items_and_sorts_the_gaps() -> None:
    persona = _PERSONA.read_text(encoding="utf-8")
    assert f'list_work_items(correlation_key_prefix="{desk.REMEDIATION_PREFIX}")' in persona
    assert f'list_work_items(correlation_key_prefix="{desk.RETEST_PREFIX}")' in persona
    for field in ("`open_gaps`", "`gaps_item_not_live`", "`gaps_without_item`"):
        assert field in persona, field
    assert "cancelled" in persona
    assert "never write them" in persona
