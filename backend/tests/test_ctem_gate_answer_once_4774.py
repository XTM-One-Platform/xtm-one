"""A gate answer the platform recorded is not written again by the "Gate answered" run (#4774).

``ctem_gate_answer.apply_answer`` records a person's answer with their user id; the
"Gate answered" run then called ``update_ctem_case gate`` with a display name or its
own id as ``by``, and the duplicate guard compared ``by`` as text, so one decision
showed as answered twice. The guard now matches an ``answered`` write on the answer.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_case_loop as loop
from app.services.builtin_tools import ctem_cases as tools_module
from tests.test_ctem_case_tools import env  # noqa: F401 - fixture
from tests.test_ctem_case_tools_budget import history  # noqa: F401 - fixture

GATE = "ctem.validation.non_readonly"
PERSON_ID = str(uuid.uuid4())


def _gates(history: SimpleNamespace) -> list[CtemCaseEvent]:  # noqa: F811
    return [r for r in history.db.added if isinstance(r, CtemCaseEvent) and r.kind == "gate"]


def _platform_answer(history: SimpleNamespace, option: str) -> None:  # noqa: F811
    """What ``apply_answer`` writes: the wait, then the answer by the person's user id."""
    loop.record_gate(history.db, history.case, key=GATE, outcome="waited", by="full_gates")
    loop.record_gate(
        history.db, history.case, key=GATE, outcome="answered", by=PERSON_ID, option=option, actor=PERSON_ID
    )


async def _run_writes(history: SimpleNamespace, **gate: str) -> dict[str, Any]:  # noqa: F811
    answer = await history.call(
        "update_ctem_case", case_id=str(history.case.id), gate={"key": GATE, "outcome": "answered", **gate}
    )
    updated: dict[str, Any] = json.loads(answer)["updated"]
    return updated


async def test_the_run_writing_the_recorded_answer_by_name_is_unchanged(history: SimpleNamespace) -> None:  # noqa: F811
    _platform_answer(history, "approve")
    updated = await _run_writes(history, by="Jane Doe", option="approve")
    assert updated["unchanged"] == ["gate"]
    assert [g.to_value for g in _gates(history)] == ["waited", "answered"]


async def test_the_run_writing_it_with_its_own_id_is_unchanged(history: SimpleNamespace) -> None:  # noqa: F811
    _platform_answer(history, "approve")
    updated = await _run_writes(history, by=str(uuid.uuid4()), option="APPROVE")
    assert updated["unchanged"] == ["gate"]
    assert len(_gates(history)) == 2


async def test_a_free_text_answer_mapped_to_a_closing_option_is_recorded_once(
    history: SimpleNamespace,  # noqa: F811
) -> None:
    # The platform records a free-text answer with no option; the run maps it to close_not_exposed.
    _platform_answer(history, "")
    updated = await _run_writes(history, by=str(uuid.uuid4()), option="close_not_exposed")
    assert updated["unchanged"] == ["gate"]
    assert [g.to_value for g in _gates(history)] == ["waited", "answered"]


async def test_another_option_after_the_answer_is_still_recorded(history: SimpleNamespace) -> None:  # noqa: F811
    _platform_answer(history, "approve")
    updated = await _run_writes(history, by="Jane Doe", option="decline")
    assert updated["changed"] == ["gate"]
    assert [g.evidence for g in _gates(history)] == [None, "approve", "decline"]


async def test_a_new_wait_then_answer_cycle_is_still_recorded(history: SimpleNamespace) -> None:  # noqa: F811
    _platform_answer(history, "approve")
    loop.record_gate(history.db, history.case, key=GATE, outcome="waited", by="full_gates")
    updated = await _run_writes(history, by="Jane Doe", option="approve")
    assert updated["changed"] == ["gate"]
    assert [g.to_value for g in _gates(history)] == ["waited", "answered", "waited", "answered"]


def test_same_gate_matches_an_answer_on_the_option_not_on_who_answered() -> None:
    def ev(to: str, reason: str | None = None, evidence: str | None = None) -> Any:
        return SimpleNamespace(kind="gate", from_value=GATE, to_value=to, reason=reason, evidence=evidence)

    answered = [ev("waited"), ev("answered", PERSON_ID, "approve")]
    assert tools_module._same_gate(answered, {"key": GATE, "outcome": "answered", "by": "Jane", "option": "approve"})
    assert not tools_module._same_gate(answered, {"key": GATE, "outcome": "answered", "by": "Jane", "option": "x"})
    # Other outcomes keep the #2092 rule: the same decision, who included.
    passed = [ev("passed_automatically", "level low")]
    assert tools_module._same_gate(passed, {"key": GATE, "outcome": "passed_automatically", "by": "level low"})
    assert not tools_module._same_gate(passed, {"key": GATE, "outcome": "passed_automatically", "by": "level high"})


def test_the_gate_answered_prompt_does_not_rewrite_a_recorded_answer() -> None:
    from app.agents.builtin_agents import (CTEM_F1_ASSIGNMENTS,
                                           CTEM_F2_GATE_ASSIGNMENT)

    prompts = [CTEM_F2_GATE_ASSIGNMENT["prompt"]]
    prompts += [a["prompt"] for a in CTEM_F1_ASSIGNMENTS if a["name"] == "Gate answered"]
    assert len(prompts) == 2
    for prompt in prompts:
        assert "already answered, do not write it again" in prompt
