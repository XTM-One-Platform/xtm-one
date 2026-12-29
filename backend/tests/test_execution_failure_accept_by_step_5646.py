"""An execution-failure accept excludes the failed step, not the whole injector (#5646).

Accept on an OpenAEV Detection desk execution-failure card merged the whole injector into the
case re-run gate's ``excluded_injectors``, sticky for the case's life: a re-test of another step
on that injector was then parked on a gate that could never run it, and its gap never closed.
``accept`` now excludes the failed inject ids alone (``excluded_inject_ids``), ``accept_injector``
keeps the injector-wide exclusion as an explicit second option, the card counts what each removes,
a gate with nothing left to run is closed instead of offered, and every re-test prompt refuses to
block on a gate that excludes its step.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import builtin_agents, openaev_detection_desk
from app.agents.retest_end_of_run import RETEST_EXCLUDED_STEP_RULE
from app.services.ctem.validation import execution_failure_link as link

CASE = "0b6e0f6a-4c55-4f0b-9b8e-5646a0c0ffee"
INJECTOR = "injector-implant"
NOW = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
STEPS = [f"inject-{n:02d}" for n in range(1, 16)]


def _row(key: str, **fields: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "correlation_key": key,
        "payload": {},
        "status": "blocked",
        "needs_human": True,
        "ask": {"question": "?", "context": "", "options": [{"key": "a"}, {"key": "b"}], "recommendation": "a"},
        "blocked_on": None,
        "blocked_reason": None,
        "description": "brief",
        "result": None,
        "completed_at": None,
        "claimed_by_agent_id": None,
        "claimed_by_run_id": None,
        "claimed_at": None,
        "last_activity_at": None,
    }
    base.update(fields)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    async def execute(self, query: Any) -> _Result:
        text = str(query.compile(compile_kwargs={"literal_binds": True}))
        fault = openaev_detection_desk.EXECUTION_FAILURE_PREFIX
        prefix = fault if fault in text else link.VALIDATION_GATE_PREFIX
        return _Result(
            [r for r in self.rows if r.correlation_key.startswith(prefix) and r.status not in ("done", "cancelled")]
        )

    async def get(self, _model: Any, item_id: Any) -> Any:
        return next((r for r in self.rows if r.id == item_id), None)


def _db(*rows: Any) -> AsyncSession:
    return cast(AsyncSession, _Db(list(rows)))


def _failure(**payload: Any) -> SimpleNamespace:
    return _row(
        f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}",
        payload={"case_id": CASE, "injector_name": "Implant", **payload},
    )


def _gate(failure: SimpleNamespace, **payload: Any) -> SimpleNamespace:
    blockers = [str(failure.id)]
    return _row(
        f"{link.VALIDATION_GATE_PREFIX}{CASE}",
        needs_human=None,
        blocked_on=blockers,
        blocked_reason=link.parked_reason(blockers),
        payload=payload,
    )


async def test_accept_on_one_failed_step_of_a_15_step_injector_removes_1_and_keeps_14() -> None:
    failure = _failure(failed_inject_ids=[STEPS[3]], injector_inject_ids=STEPS)
    gate = _gate(failure, approved_inject_ids=STEPS)
    assert await link.release_on_answer(_db(failure, gate), failure, option="accept", now=NOW) == 1
    assert gate.payload[link.EXCLUDED_INJECTS_KEY] == [STEPS[3]]
    # The injector stays in the re-run: its 14 other steps still run.
    assert link.EXCLUDED_INJECTORS_KEY not in gate.payload
    assert gate.needs_human is True and gate.status == "blocked" and gate.blocked_on is None
    assert "1 inject removed, 14 left to run" in gate.ask["context"]
    assert "the failed steps only" in gate.ask["context"]


async def test_accept_injector_on_all_enabled_steps_says_nothing_left_and_offers_no_empty_gate() -> None:
    failure = _failure(failed_inject_ids=[STEPS[0]], injector_inject_ids=STEPS)
    gate = _gate(failure, approved_inject_ids=STEPS)
    released = await link.release_on_answer(_db(failure, gate), failure, option="accept_injector", now=NOW)
    assert released == 0
    assert gate.status == "cancelled" and gate.needs_human is None and gate.ask is None
    assert gate.payload[link.EXCLUDED_INJECTORS_KEY] == [INJECTOR]
    assert sorted(gate.payload[link.EXCLUDED_INJECTS_KEY]) == sorted(STEPS)
    assert gate.result.startswith(link.NOTHING_LEFT_LEAD)
    assert "15 injects removed, nothing left to run" in gate.result


async def test_a_fault_filed_before_5646_naming_no_failed_step_keeps_the_injector_wide_accept() -> None:
    failure = _failure()
    gate = _gate(failure)
    assert await link.release_on_answer(_db(failure, gate), failure, option="accept", now=NOW) == 1
    assert gate.payload[link.EXCLUDED_INJECTORS_KEY] == [INJECTOR]
    assert "every inject of Implant" in gate.ask["context"]


def test_the_card_counts_what_each_accept_removes() -> None:
    ask = {
        "question": "Repair the implant?",
        "context": "1 inject TIMEOUT.",
        "options": [
            {"key": "route", "label": "Route", "effect": "The owner repairs it."},
            {"key": "fixed", "label": "Fixed", "effect": "The re-run runs."},
            {"key": "accept", "label": "Accept", "effect": "old"},
            {"key": "accept_injector", "label": "Accept the injector", "effect": "old"},
        ],
        "recommendation": "route",
    }
    payload = {"failed_inject_ids": [STEPS[3]], "injector_inject_ids": STEPS, "scenario_inject_ids": STEPS}
    key = f"{openaev_detection_desk.EXECUTION_FAILURE_PREFIX}{INJECTOR}:{CASE}"
    out: dict[str, Any] = link.accept_effects_at_create(key, ask, payload)
    effects = {o["key"]: o["effect"] for o in out["options"]}
    assert "1 inject removed, 14 left to run" in effects["accept"]
    assert "15 injects removed, nothing left to run" in effects["accept_injector"]
    assert effects["fixed"] == "The re-run runs." and effects["route"] == "The owner repairs it."
    # Any other item is returned as given.
    assert link.accept_effects_at_create("ctem:validation:x", ask, payload) is ask


def test_exclusion_counts_and_accept_exclusion() -> None:
    assert link.exclusion_counts([], ["a"]) is None
    assert link.exclusion_counts(["a", "b"], ["a"]) == (1, 1)
    fault = SimpleNamespace(payload={"failed_inject_ids": ["a"], "injector_inject_ids": ["a", "b"]})
    assert link.accept_exclusion(fault, "accept") == (["a"], False)
    assert link.accept_exclusion(fault, "accept_injector") == (["a", "b"], True)


def test_every_retest_prompt_refuses_to_block_on_a_gate_that_excludes_its_step() -> None:
    rule = RETEST_EXCLUDED_STEP_RULE
    assert "excluded_inject_ids" in rule and "never block on that gate" in rule
    assert "approved_inject_ids set to it" in rule and "unavailable with the reason" in rule
    prefixes = ("ctem:f1:retest:", "ctem:f2:retest:", openaev_detection_desk.RETEST_PREFIX)
    prompts = [
        a["prompt"]
        for a in builtin_agents.BUILTIN_ASSIGNMENTS
        if a.get("name") == "Re-test due" and (a.get("trigger_config") or {}).get("correlation_prefix") in prefixes
    ]
    assert len(prompts) == len(prefixes)
    assert all(p.count(rule) == 1 for p in prompts)


def test_the_desk_offers_both_accepts_and_names_the_failed_inject_ids() -> None:
    finished = next(a for a in openaev_detection_desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")[
        "prompt"
    ]
    assert openaev_detection_desk.EXECUTION_FAILURE_ACCEPT_INJECTOR in finished
    assert "failed_inject_ids" in finished and "injector_inject_ids" in finished and "scenario_inject_ids" in finished
    assert "excluded_inject_ids" in builtin_agents.CTEM_EXECUTION_FAILURE_RULE
