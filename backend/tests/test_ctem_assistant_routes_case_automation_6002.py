"""#6002: case automation goes to the built-in CTEM loop, never to a second, unsupervised one.

A. The CTEM Assistant's persona knows the seeded CTEM loop: a request to automate work
   on CTEM cases or signals is answered with the loop role that covers it and delegated
   to the Loop Orchestrator (the entry handover the loop fleet seeds), never built.
B. The agent builder refuses a ``platform_event`` trigger on ``ctem_case.*`` /
   ``ctem_signal.*`` for an agent outside the seeded loop fleets, naming the covering
   role, unless ``confirm_outside_ctem_loop`` says a person was told and still wants it.
   No assignment means no run, so such an agent files nothing into a person's bell.
C. ``cancel_orphaned_close_work`` also heals an open item of another key prefix linked
   to a closed case (``payload.ctem_case_id`` or the case id ending its key); an item
   filed after the close stays open.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from app.agents.builtin_fleets import CTEM_LOOP_FLEET
from app.services import ctem_cases_store as store
from app.services import platform_events
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _assert_cancelled, _case
from tests.test_ctem_recompute_close_cancels_work_3560 import _HealDb, work  # noqa: F401 (fixture)

_PERSONA = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona" / "ctem-assistant.md"


# -- A. Persona and routing ------------------------------------------------------


def test_the_ctem_assistant_routes_case_automation_to_the_loop() -> None:
    text = _PERSONA.read_text(encoding="utf-8")
    assert "## The CTEM loop already automates the cases" in text
    assert "Loop Orchestrator" in text
    assert "do NOT create an agent or an assignment" in text
    assert "DELEGATE to the Loop Orchestrator" in text
    for need in ("SLA breach", "verifies fixed closures", "reopened cases"):
        assert need in text, need


def test_the_ctem_assistant_holds_the_delegate_handover_to_the_loop() -> None:
    """The route the persona names exists: one hop, seeded by the loop fleet."""
    assert {"from": "ctem-assistant", "type": "delegate"} in CTEM_LOOP_FLEET["entry_handovers"]
    assert CTEM_LOOP_FLEET["orchestrator"] == "ctem-threat-response-orchestrator"


# -- B. Builder guard ---------------------------------------------------------------


def _outside(monkeypatch: pytest.MonkeyPatch, inside: bool = False) -> None:
    async def _fleet(_agent_id: object) -> bool:
        return inside

    monkeypatch.setattr(platform_events, "_in_builtin_fleet", _fleet)


async def test_an_sla_breach_trigger_outside_the_loop_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _outside(monkeypatch)
    err = await platform_events.ctem_loop_duplicate_error(
        "platform_event", {"event": "ctem_case.sla_breached"}, uuid.uuid4()
    )
    assert err is not None
    assert "Loop Orchestrator" in err and platform_events.CTEM_LOOP_CONFIRM_ARG in err
    assert "Nothing was saved." in err


async def test_a_signal_trigger_names_the_relevance_role(monkeypatch: pytest.MonkeyPatch) -> None:
    _outside(monkeypatch)
    err = await platform_events.ctem_loop_duplicate_error(
        "platform_event", {"event": ["ctem_signal.recorded", "ctem_case.validation_finished"]}, uuid.uuid4()
    )
    assert err is not None and "Relevance" in err and "Validation" in err


async def test_the_confirmation_lets_it_through(monkeypatch: pytest.MonkeyPatch) -> None:
    _outside(monkeypatch)
    assert (
        await platform_events.ctem_loop_duplicate_error(
            "platform_event", {"event": "ctem_case.sla_breached"}, uuid.uuid4(), confirmed=True
        )
        is None
    )


async def test_a_seeded_fleet_member_and_other_events_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    _outside(monkeypatch, inside=True)
    assert (
        await platform_events.ctem_loop_duplicate_error(
            "platform_event", {"event": "ctem_case.sla_breached"}, uuid.uuid4()
        )
        is None
    )
    _outside(monkeypatch)
    assert (
        await platform_events.ctem_loop_duplicate_error(
            "platform_event", {"event": "work_item.note_added"}, uuid.uuid4()
        )
        is None
    )
    assert await platform_events.ctem_loop_duplicate_error("schedule", {"cron": "0 9 * * *"}, uuid.uuid4()) is None


def test_create_and_update_assignment_run_the_guard() -> None:
    from app.services.builtin_tools import agent_builder

    src = inspect.getsource(agent_builder.build_agent_builder_tool)
    assert src.count("ctem_loop_duplicate_error(") == 2
    assert src.count('"confirm_outside_ctem_loop": _CONFIRM_OUTSIDE_CTEM_LOOP_SCHEMA') == 2


# -- C. Heal by payload.ctem_case_id or the case id in any key -----------------------


async def test_the_heal_cancels_items_of_another_prefix_linked_to_the_case(work: dict[str, Any]) -> None:  # noqa: F811
    case = _case(state="resolved", state_since=NOW)
    work["bind"](case)
    earlier = NOW - timedelta(days=2)
    rows: list[tuple[str, Any, Any]] = [
        (f"sla-brief:{case.id}", {}, earlier),
        (f"case-triage:{uuid.uuid4()}", {"ctem_case_id": str(case.id)}, earlier),
    ]
    assert await store.cancel_orphaned_close_work(_HealDb(rows, [case]), now=NOW) == 1  # type: ignore[arg-type]
    _assert_cancelled(work, case, "resolved")


async def test_the_heal_leaves_an_item_of_another_prefix_filed_after_the_close(
    work: dict[str, Any],  # noqa: F811
) -> None:
    case = _case(state="resolved", state_since=NOW - timedelta(days=1))
    work["bind"](case)
    rows: list[tuple[str, Any, Any]] = [(f"sla-brief:{case.id}", {}, NOW)]
    assert await store.cancel_orphaned_close_work(_HealDb(rows, [case]), now=NOW) == 0  # type: ignore[arg-type]
    assert {i.status for i in work["items"]} == {"blocked"}


def test_the_heal_reads_the_case_of_any_key_prefix() -> None:
    case_id = uuid.uuid4()
    assert store._orphan_case_id(f"sla-brief:{case_id}", None) == case_id
    assert store._orphan_case_id("dev:x", {"ctem_case_id": str(case_id)}) == case_id
    assert store._orphan_case_id("dev:not-a-uuid", {}) is None
    assert store._orphan_case_id(str(case_id), {}) is None
