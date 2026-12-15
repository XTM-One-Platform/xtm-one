"""An assignment run holds its JSON answer to its output_schema (#3811).

A run of an agent with ``output_format`` json and an ``output_schema`` used to
publish the payload ``emit_repaired_json`` returned as soon as it parsed: a
repair that made a key out of a string's text (a broken ``\\n`` escape) and any
schema error were stored as a clean ``completed`` result. The run now goes
through the chat turn's contract (``deliver_json_answer_with_contract``, #2765,
#3376) by ``deliver_run_json_answer``: one corrective re-prompt, a payload a
lossy repair rebuilt is never published, an answer still off its schema marks
the run partial with its errors.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
from typing import Any

import pytest
from app.agents.builtin_agents import _EXPOSURE_BRIEFING_SCHEMA
from app.services.structured_output import (OUTPUT_INVALID_STOP_REASON,
                                            SCHEMA_VIOLATION_STOP_REASON,
                                            deliver_run_json_answer)
from jsonschema import ValidationError, validate

_GOOD_FINDING = {
    "title": "Two control-decay cases wait for a decision",
    "detail": "Two control-decay cases wait for a decision.",
    "severity": "high",
    "source": "ctem_case",
}


def _briefing(finding: dict[str, Any]) -> dict[str, Any]:
    return {
        "vertical": "cyber",
        "headline": "Exposure steady",
        "summary": "Nothing new this week.",
        "posture_trend": "stable",
        "coverage": {"opencti": True, "openaev": True},
        "key_findings": [finding],
        "recommended_focus": "Decide the control-decay cases.",
    }


_VALID = json.dumps(_briefing(_GOOD_FINDING))

# The model's answer as it reached the run: an unescaped quote in ``detail``
# and a broken ``\n`` escape, which the repair turns into a new ``SLA`` key and
# a ``detail`` cut short (the published finding of #3811).
_BROKEN_ESCAPE = (
    '{"vertical": "cyber", "headline": "Exposure steady", "summary": "Nothing new this week.", '
    '"posture_trend": "stable", "coverage": {"opencti": true, "openaev": true}, '
    '"key_findings": [{"title": "Two control-decay cases wait for a decision", '
    '"detail": "Two control-decay cases wait, "SLA": "n- \'Measure 370 assets against the SLA\'", '
    '"severity": "high", "source": "ctem_case"}], '
    '"recommended_focus": "Decide the control-decay cases."}'
)


class _Reprompt:
    """A corrective call that answers from a script and counts its calls."""

    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, corrective: str, answer: str) -> str | None:
        self.calls.append((corrective, answer))
        return self.answers.pop(0) if self.answers else None


def _deliver(content: str, reprompt: _Reprompt | None):
    return asyncio.run(
        deliver_run_json_answer(content, _EXPOSURE_BRIEFING_SCHEMA, log_context="test", reprompt=reprompt)
    )


def test_a_valid_answer_is_delivered_unchanged_without_a_reprompt() -> None:
    reprompt = _Reprompt(_VALID)
    outcome = _deliver(_VALID, reprompt)

    assert json.loads(outcome.payload) == json.loads(_VALID)
    assert outcome.stop_reason is None
    assert outcome.error is None
    assert reprompt.calls == []


def test_a_broken_escape_turned_into_a_key_is_not_published_and_is_reprompted_once() -> None:
    reprompt = _Reprompt(_VALID)
    outcome = _deliver(_BROKEN_ESCAPE, reprompt)

    assert len(reprompt.calls) == 1
    assert json.loads(outcome.payload) == json.loads(_VALID)
    assert outcome.stop_reason is None


def test_a_still_broken_second_answer_ends_output_invalid_with_the_error() -> None:
    reprompt = _Reprompt(_BROKEN_ESCAPE)
    outcome = _deliver(_BROKEN_ESCAPE, reprompt)

    assert len(reprompt.calls) == 1
    # Never the repaired payload with the invented key.
    assert outcome.payload is None
    assert outcome.stop_reason == OUTPUT_INVALID_STOP_REASON
    assert outcome.error and "repair" in outcome.error


def test_a_payload_off_its_schema_ends_schema_violation_with_its_errors() -> None:
    off = json.dumps({"headline": "x"})
    reprompt = _Reprompt(off)
    outcome = _deliver(off, reprompt)

    assert len(reprompt.calls) == 1
    assert json.loads(outcome.payload) == {"headline": "x"}
    assert outcome.stop_reason == SCHEMA_VIOLATION_STOP_REASON
    assert "summary" in outcome.error


def test_no_reprompt_on_a_cancelled_run_still_marks_it_partial() -> None:
    off = json.dumps({"headline": "x"})
    outcome = _deliver(off, None)

    assert outcome.stop_reason == SCHEMA_VIOLATION_STOP_REASON
    assert outcome.reprompted is False


def test_the_same_answer_without_a_closed_schema_is_not_judged_by_this_rule() -> None:
    """The rule reads ``additionalProperties: false``: on an open object the
    repaired key is the model's to keep."""
    from app.services.structured_output import repaired_undeclared_key_error

    assert repaired_undeclared_key_error(_BROKEN_ESCAPE, {"type": "object"}) is None
    assert repaired_undeclared_key_error(_VALID, _EXPOSURE_BRIEFING_SCHEMA) is None
    assert "key_findings.0.SLA" in repaired_undeclared_key_error(_BROKEN_ESCAPE, _EXPOSURE_BRIEFING_SCHEMA)


def test_an_undeclared_key_on_a_finding_fails_the_exposure_briefing_schema() -> None:
    validate(_briefing(_GOOD_FINDING), _EXPOSURE_BRIEFING_SCHEMA)
    with pytest.raises(ValidationError):
        validate(_briefing({**_GOOD_FINDING, "SLA": "n- 'Measure 370 assets'"}), _EXPOSURE_BRIEFING_SCHEMA)


@pytest.mark.parametrize("path", [("next_steps",), ("coverage", "unread")])
def test_the_other_item_objects_refuse_an_undeclared_key(path: tuple[str, ...]) -> None:
    node: dict[str, Any] = _EXPOSURE_BRIEFING_SCHEMA
    for key in path:
        node = node["properties"][key]
    assert node["items"]["additionalProperties"] is False


def _run_body_source() -> str:
    from app.services import assignment_engine

    return inspect.getsource(assignment_engine)


def test_the_assignment_run_delivers_through_the_contract() -> None:
    """The run calls ``deliver_run_json_answer``, never the log-only repair, and
    keeps the case-link grounding (#3784) and the URL guard (#3519) after it."""
    source = _run_body_source()
    tree = ast.parse(source)
    called = {
        getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    assert "deliver_run_json_answer" in called
    assert "emit_repaired_json_in_thread" not in called
    start = source.index("deliver_run_json_answer(\n")
    after = source[start:]
    assert after.index("ground_case_links(") < after.index("_shown_result_summary(")
    assert "json_payload=_repaired_json is not None" in after


def test_the_reprompt_call_has_no_tools() -> None:
    from app.services import assignment_engine

    captured: dict[str, Any] = {}

    class _Llm:
        async def chat(self, **kwargs: Any):
            captured.update(kwargs)

            class _R:
                content = _VALID
                usage = {"input_tokens": 3, "output_tokens": 2}
                model = "m"

            return _R()

    usage: list[tuple[dict, str | None]] = []
    answer = asyncio.run(
        assignment_engine._reprompt_run_for_schema(
            {"llm": _Llm(), "messages": [], "model": "m", "max_tokens": 100}, usage, "fix it", "{}"
        )
    )
    assert answer == _VALID
    assert captured["tools"] is None
    assert captured["messages"][-1].content == "fix it"
    assert usage == [({"input_tokens": 3, "output_tokens": 2}, "m")]
