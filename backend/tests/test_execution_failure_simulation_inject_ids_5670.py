"""An execution-failure accept resolves the failed simulation inject to its scenario inject (#5670).

OpenAEV copies a scenario's injects into a simulation with new ids. The Detection desk read the
failed inject on the simulation and stored that id in ``failed_inject_ids``, while the card counted
and the re-run gate excluded scenario inject ids: ``accept`` read "0 injects removed, 20 left to run"
and removed nothing. The failed id is now resolved to the scenario inject before it is stored, the
simulation id is kept apart, an unresolved failed step is never offered as an accept that removes
nothing, and ``injector_inject_ids`` is read from the scenario's rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import openaev_detection_desk
from app.services.ctem.core import card_leads
from app.services.ctem.validation import execution_failure_link as link

CASE = "0b6e0f6a-4c55-4f0b-9b8e-5670a0c0ffee"
INJECTOR = "injector-defender"
OTHER = "injector-implant"
KEY = f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}"
NOW = datetime(2026, 12, 15, 17, 0, tzinfo=UTC)


def _scenario_rows() -> list[dict[str, Any]]:
    """20 enabled scenario injects C1..C20; C1..C5 on the Defender injector."""
    return [
        {
            "inject_id": f"C{n}",
            "inject_title": f"Step {n}",
            "inject_injector_contract": {"injector_contract_id": f"contract-{n}"},
            "inject_injector": INJECTOR if n <= 5 else OTHER,
            "inject_depends_duration": n * 60,
            "inject_enabled": True,
        }
        for n in range(1, 21)
    ]


def _simulation_row(scenario_n: int, sim_id: str) -> dict[str, Any]:
    row = dict(_scenario_rows()[scenario_n - 1])
    row["inject_id"] = sim_id
    return row


ASK = {
    "question": "Repair the Defender executor?",
    "context": "1 inject TIMEOUT.",
    "options": [
        {"key": "route", "label": "Route", "effect": "The owner repairs it."},
        {"key": "fixed", "label": "Fixed", "effect": "The re-run runs."},
        {"key": "accept", "label": "Leave out the failed step", "effect": "old"},
        {"key": "accept_injector", "label": "Leave out the injector", "effect": "old"},
    ],
    "recommendation": "route",
}


def _effects(ask: dict[str, Any]) -> dict[str, str]:
    return {o["key"]: o["effect"] for o in ask["options"]}


def test_a_failed_simulation_inject_resolves_to_its_scenario_inject_and_removes_1() -> None:
    rows = _scenario_rows()
    mapping = link.resolve_simulation_injects([_simulation_row(1, "S1")], rows)
    assert mapping == {"S1": "C1"}
    payload = {"failed_inject_ids": ["S1"], "scenario_inject_ids": [r["inject_id"] for r in rows]}
    stored = link.with_resolved_injects(payload, mapping, rows, INJECTOR)
    assert stored["failed_inject_ids"] == ["C1"]
    assert stored["failed_simulation_inject_ids"] == ["S1"]
    assert link.UNRESOLVED_INJECTS_KEY not in stored
    out = link.accept_effects_at_create(KEY, ASK, stored)
    assert "1 inject removed, 19 left to run" in _effects(out)["accept"]


async def test_after_the_answer_the_gate_excludes_the_scenario_inject() -> None:
    rows = _scenario_rows()
    stored = link.with_resolved_injects(
        {"case_id": CASE, "failed_inject_ids": ["S1"]},
        link.resolve_simulation_injects([_simulation_row(1, "S1")], rows),
        rows,
        INJECTOR,
    )
    failure = SimpleNamespace(
        id=uuid.uuid4(), correlation_key=KEY, payload=stored, description="brief", ask=None, status="blocked"
    )
    blockers = [str(failure.id)]
    gate = SimpleNamespace(
        id=uuid.uuid4(),
        correlation_key=f"{link.VALIDATION_GATE_PREFIX}{CASE}",
        payload={},
        status="blocked",
        needs_human=None,
        ask={"question": "?", "context": "", "options": [{"key": "a"}, {"key": "b"}], "recommendation": "a"},
        blocked_on=blockers,
        blocked_reason=link.parked_reason(blockers),
        description="gate",
        result=None,
        completed_at=None,
        last_activity_at=None,
    )

    class _Db:
        async def execute(self, _query: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [gate]))

    released = await link.release_on_answer(cast(AsyncSession, _Db()), failure, option="accept", now=NOW)
    assert released == 1
    assert gate.payload[link.EXCLUDED_INJECTS_KEY] == ["C1"]
    assert "1 inject removed, 19 left to run" in gate.ask["context"]


def test_an_unresolved_failed_inject_is_never_offered_as_an_accept_removing_nothing() -> None:
    rows = _scenario_rows()
    stray = {"inject_id": "S9", "inject_title": "Not in the scenario", "inject_injector_contract": "contract-x"}
    mapping = link.resolve_simulation_injects([stray], rows)
    assert mapping == {"S9": None}
    stored = link.with_resolved_injects({"failed_inject_ids": ["S9"]}, mapping, rows, INJECTOR)
    assert stored["failed_inject_ids"] == []
    assert stored[link.UNRESOLVED_INJECTS_KEY] == ["S9"]
    out = link.accept_effects_at_create(KEY, {**ASK, "recommendation": "accept"}, stored)
    keys = [o["key"] for o in out["options"]]
    assert "accept" not in keys and "accept_injector" in keys
    assert card_leads.ACCEPT_UNAVAILABLE_LINE in out["context"]
    assert out["recommendation"] == "route"
    assert all("0 injects removed" not in o.get("effect", "") for o in out["options"])
    # The answer, had it been given, excludes nothing and never the whole injector.
    assert link.accept_exclusion(SimpleNamespace(payload=stored), "accept") == ([], False)


def test_one_unresolved_failed_step_among_several_drops_the_accept() -> None:
    rows = _scenario_rows()
    stray = {"inject_id": "S2", "inject_title": "Not in the scenario", "inject_injector_contract": "contract-x"}
    mapping = link.resolve_simulation_injects([_simulation_row(1, "S1"), stray], rows)
    assert mapping == {"S1": "C1", "S2": None}
    stored = link.with_resolved_injects({"failed_inject_ids": ["S1", "S2"]}, mapping, rows, INJECTOR)
    assert stored["failed_inject_ids"] == ["C1"] and stored[link.UNRESOLVED_INJECTS_KEY] == ["S2"]
    out = link.accept_effects_at_create(KEY, ASK, stored)
    # S2 would stay in the re-run while the option says the failed steps leave it.
    assert "accept" not in [o["key"] for o in out["options"]]
    assert card_leads.ACCEPT_UNAVAILABLE_LINE in out["context"]


def test_a_failed_id_outside_a_known_scope_with_no_scenario_read_is_not_offered() -> None:
    payload = {"failed_inject_ids": ["S1"], "scenario_inject_ids": [f"C{n}" for n in range(1, 21)]}
    out = link.accept_effects_at_create(KEY, ASK, payload)
    assert "accept" not in [o["key"] for o in out["options"]]
    assert card_leads.ACCEPT_UNAVAILABLE_LINE in out["context"]


def test_accept_injector_counts_every_enabled_scenario_inject_on_the_injector() -> None:
    rows = _scenario_rows()
    rows[2]["inject_enabled"] = False  # C3 disabled: not counted
    stored = link.with_resolved_injects(
        {"failed_inject_ids": ["S1"], "injector_inject_ids": ["C1"]},
        link.resolve_simulation_injects([_simulation_row(1, "S1")], rows),
        rows,
        INJECTOR,
    )
    assert stored["injector_inject_ids"] == ["C1", "C2", "C4", "C5"]
    assert (
        "4 injects removed, 15 left to run"
        in _effects(link.accept_effects_at_create(KEY, ASK, stored))["accept_injector"]
    )


def test_an_unreadable_injector_keeps_the_desk_list() -> None:
    rows = _scenario_rows()
    rows[7].pop("inject_injector")
    assert link.injector_inject_ids_of(rows, INJECTOR) is None
    stored = link.with_resolved_injects({"injector_inject_ids": ["C1", "C2"]}, {}, rows, INJECTOR)
    assert stored["injector_inject_ids"] == ["C1", "C2"]


def test_two_scenario_injects_of_one_signature_are_told_apart_by_position() -> None:
    rows = _scenario_rows()[:2]
    for row in rows:
        row["inject_title"] = "Same"
        row["inject_injector_contract"] = "contract-same"
        row["inject_depends_duration"] = 0
    sim = [{**rows[0], "inject_id": "S1"}, {**rows[1], "inject_id": "S2"}]
    assert link.resolve_simulation_injects([sim[1]], rows, sim) == {"S2": "C2"}
    # Without the simulation's injects, the tie is never guessed.
    assert link.resolve_simulation_injects([sim[1]], rows) == {"S2": None}


def test_a_failed_id_already_in_the_scenario_is_kept() -> None:
    rows = _scenario_rows()
    mapping = link.resolve_simulation_injects([{"inject_id": "C4"}], rows)
    assert mapping == {"C4": "C4"}
    stored = link.with_resolved_injects({"failed_inject_ids": ["C4"]}, mapping, rows, INJECTOR)
    assert stored["failed_inject_ids"] == ["C4"]
    assert link.FAILED_SIMULATION_INJECTS_KEY not in stored


async def test_filing_without_openaev_marks_out_of_scope_ids_unresolved() -> None:
    payload = {"failed_inject_ids": ["S1", "C2"], "scenario_inject_ids": ["C1", "C2"]}
    out = await link.resolve_failed_injects_at_create(cast(AsyncSession, None), KEY, payload, None)
    assert out["failed_inject_ids"] == ["C2"]
    assert out[link.UNRESOLVED_INJECTS_KEY] == ["S1"]
    # Any other key is returned as given.
    assert await link.resolve_failed_injects_at_create(cast(AsyncSession, None), "x:y", payload, None) is payload


def test_the_desk_names_the_simulation_and_scenario_ids() -> None:
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
    assert "simulation_id" in finished and "scenario_id" in finished
    assert "failed_simulation_inject_ids" in finished
