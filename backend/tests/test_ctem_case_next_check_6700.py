# SPDX-License-Identifier: Apache-2.0
"""The next check of a case says what the loop waits for, in words a person reads (#6700).

A stored text naming a code word was drawn as a date alone; cutting the clause that holds the code word
could say the opposite. A value is written in words, a sentence naming a tool goes whole, and a loop
reminder carries ``waiting_for``, the sentence written for the person, beside the agent's own ``action``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.models.ctem_case import CASE_STATES, RESOLUTION_KINDS, VALIDATION_RESULTS
from app.models.ctem_signal import SIGNAL_STATES
from app.services.ctem.cases import case_header_rewrite as header
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.core.case_header_text import (
    VALUE_WORDS,
    header_text,
    needs_rewrite,
    rewrite_refusal,
    sentence_ends,
)

FIXTURE = Path(__file__).resolve().parents[2] / "frontend" / "tests_e2e" / "fixtures" / "case-header-texts.json"
TEXTS: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
WAITING = "The new server has been scanned once with no clear result. The next scan is read then."
STEP = "Read the scan with list_openaev_findings, record it with record_ctem_case_validation"


@pytest.mark.parametrize("case", TEXTS["cases"], ids=lambda c: c["why"])
def test_the_shared_list_of_header_texts(case: dict[str, Any]) -> None:
    assert header_text(case["raw"]) == case["text"]


def test_the_values_are_those_of_the_models_and_no_tool_is_one() -> None:
    """A new state or verdict with an underscore must be told from a tool, in the backend and the frontend list."""
    assert list(VALUE_WORDS) == TEXTS["values"]
    known = {v for v in (*CASE_STATES, *RESOLUTION_KINDS, *VALIDATION_RESULTS, *SIGNAL_STATES) if "_" in v}
    assert known <= set(VALUE_WORDS)


def test_a_rewrite_is_refused_as_strictly_as_before() -> None:
    """The header writes a stored value in words; a rewritten text must already be in words."""
    for text in ("Close it once it reads not_exposed", "Read the scan. Then call get_ctem_case", "Read the scan."):
        assert rewrite_refusal("next_check_action", text) is not None
    assert rewrite_refusal("next_check_action", "Close it once it reads not exposed") is None


def test_a_code_word_needs_a_rewrite_and_a_final_period_does_not() -> None:
    assert needs_rewrite("Close it once it reads not_exposed")
    assert needs_rewrite(STEP)
    assert not needs_rewrite(WAITING)


def test_waiting_for_is_served_first() -> None:
    assert stall.reminder_action({"action": STEP, "waiting_for": WAITING}, header_text) == WAITING.rstrip(".")


@pytest.mark.parametrize("waiting_for", ["", None, 3, "Wait for get_ctem_case", "collect the task result"])
def test_an_unusable_waiting_for_falls_back_to_the_next_field(waiting_for: object) -> None:
    payload = {"waiting_for": waiting_for, "action": "Read the next scan"}
    assert stall.reminder_action(payload, header_text) == "Read the next scan"
    payload = {"waiting_for": waiting_for, "action": STEP, "note": "", "reason": "The scan runs at night"}
    assert stall.reminder_action(payload, header_text) == "The scan runs at night"
    assert stall.reminder_action({"waiting_for": waiting_for, "action": STEP}, header_text) is None


def test_the_cut_falls_at_the_end_of_a_sentence_else_of_a_word() -> None:
    first = "The server has been scanned once with no clear result."
    cut = stall.cut_text(f"{first} {'The next scan is read then ' * 12}")
    assert cut == f"{first} \u2026"
    words = stall.cut_text("word " * 100)
    assert len(words) <= stall.NEXT_CHECK_ACTION_MAX and words.endswith("word\u2026")
    exact = "x" * stall.NEXT_CHECK_ACTION_MAX
    assert stall.cut_text(exact) == exact


def test_sentence_ends_keeps_versions_and_abbreviations_whole() -> None:
    text = "Read nginx 1.25.3 on the edge, e.g. Paris. Then ask."
    assert [text[:end] for end in sentence_ends(text)] == ["Read nginx 1.25.3 on the edge, e.g. Paris.", text]


@pytest.mark.asyncio
async def test_a_rewrite_shows_on_the_page_and_leaves_the_agent_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Served first, ``waiting_for`` is what a rewrite writes; ``action`` is the step the agent carries out."""
    timer = SimpleNamespace(payload={"action": STEP, "waiting_for": "Wait for get_ctem_case", "task_id": "t1"})

    async def _armed(_db: Any, _case_id: Any) -> Any:
        return timer

    monkeypatch.setattr(header, "armed_reminder", _armed)
    case = SimpleNamespace(id=uuid.uuid4(), product_label="Edge server")
    added: list[Any] = []
    assert header.header_texts(case, [], timer.payload)["needs_rewrite"] == ["next_check_action"]  # type: ignore[arg-type]

    text = "The next scan of the server is read tonight"
    db = SimpleNamespace(add=added.append)
    await header.rewrite(db, case, [], {"next_check_action": text}, actor="agent")  # type: ignore[arg-type]

    assert timer.payload == {"action": STEP, "waiting_for": text, "task_id": "t1"}
    check = stall.next_check_of(datetime.now(UTC), timer.payload, None, header_text)
    assert check is not None and check["action"] == text
    after = header.header_texts(case, [], timer.payload)  # type: ignore[arg-type]
    assert after["texts"]["next_check_action"] == text and after["needs_rewrite"] == []
    assert len(added) == 1


def test_every_prompt_that_arms_a_loop_reminder_asks_for_the_sentence() -> None:
    """A reminder armed again with the same action keeps a sentence, true for the new wait."""
    arming = [a for a in ba.BUILTIN_ASSIGNMENTS if "arm" in a["prompt"] and "`ctem-loop-reminder:" in a["prompt"]]
    assert ba.CTEM_LOOP_REMINDER in {a["name"] for a in arming}
    assert [a["name"] for a in arming if ba.CTEM_WAITING_FOR_RULE not in a["prompt"]] == []
    rule = ba.CTEM_WAITING_FOR_RULE
    assert "each time you arm the reminder" in rule
    # A person is announced only when the reminder's own step asks one.
    assert "only when the reminder's own action says to ask one" in rule
    assert "and waiting_for" in ba.CTEM_DELEGATE_THEN_ARM_RULE
    seeds = Path(ba.__file__).parent / "seed_data" / "agent_persona"
    persona = (seeds / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    assert "every reminder carries `waiting_for`" in persona and "at each re-arm" in persona
