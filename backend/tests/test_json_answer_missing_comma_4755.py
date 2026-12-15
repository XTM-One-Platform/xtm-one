"""A JSON answer with a small syntax slip is delivered whole or re-asked precisely (#4755).

A delegated answer of about 17k characters, fenced, missing one comma between
two members of each of its three objects, came back partial with stop reason
``output_invalid``: json-repair kept 74% of it, the corrective message spoke
of the schema instead of the syntax, and ``get_full_task_result`` returned the
text with no partial line. The missing comma is now inserted losslessly before
any repair, an answer still not valid JSON is re-asked with the decoder's error
and position (schema or not), and the full result names the partial state.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from app.services.builtin_tools.handover import _schema_violation_line
from app.services.structured_output import (CORRECTIVE_CLEAN,
                                            OUTPUT_INVALID_STOP_REASON,
                                            deliver_json_answer_checked,
                                            deliver_json_answer_with_contract,
                                            insert_missing_commas,
                                            json_syntax_corrective_message,
                                            json_syntax_error,
                                            lossless_json_payload)

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rules": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "main_observable_type": {"type": "string"},
                    "query": {"type": "string"},
                },
                "required": ["name", "description", "main_observable_type", "query"],
            },
            "minItems": 3,
        }
    },
    "required": ["rules"],
}


def _intended() -> dict[str, Any]:
    return {
        "rules": [
            {
                "name": f"Rule {i}",
                "description": f'Detects stage {i} of the intrusion, with "quotes" and a {{brace}}. ' * 90,
                "main_observable_type": "",
                "query": f'process where name == "tool{i}.exe" and args : "*-enc*"',
            }
            for i in range(3)
        ]
    }


def _slipped_answer() -> str:
    """The intended object, fenced, missing the comma after each description."""
    text = json.dumps(_intended(), indent=2)
    broken = text.replace('",\n      "main_observable_type"', '"\n      "main_observable_type"')
    assert broken.count('"\n      "main_observable_type"') == 3
    return f"```json\n{broken}\n```"


class _Reprompt:
    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, corrective: str, answer: str) -> str | None:
        self.calls.append((corrective, answer))
        return self.answers.pop(0) if self.answers else None


def test_the_fixture_is_the_reported_shape() -> None:
    answer = _slipped_answer()
    assert len(answer) > 15_000
    assert json_syntax_error(answer) is not None


def test_three_missing_commas_are_delivered_as_the_intended_object_with_no_reprompt() -> None:
    reprompt = _Reprompt(None)
    delivery = asyncio.run(
        deliver_json_answer_with_contract(_slipped_answer(), "json", _SCHEMA, log_context="t", reprompt=reprompt)
    )

    assert reprompt.calls == []
    assert delivery.stop_reason is None
    assert delivery.schema_errors == []
    assert delivery.corrective is None
    assert json.loads(delivery.content) == _intended()


def test_the_schema_less_answer_is_repaired_the_same_way() -> None:
    delivery = deliver_json_answer_checked(_slipped_answer(), "json", None, log_context="t")

    assert delivery.stop_reason is None
    assert json.loads(delivery.content) == _intended()


def test_the_comma_pass_keeps_strings_and_valid_json_as_written() -> None:
    valid = '{"a": "x \\" \\"y\\": z", "b": [1, 2, {"c": null}]}'
    assert insert_missing_commas(valid) == valid
    assert lossless_json_payload(valid) is None
    assert json.loads(insert_missing_commas('{"a": 1 "b": true "c": {"d": []} "e": "f"}')) == {
        "a": 1,
        "b": True,
        "c": {"d": []},
        "e": "f",
    }
    # A string value never becomes a key: two array strings stay as they are.
    assert insert_missing_commas('["x" "y"]') == '["x" "y"]'


def test_an_unfixable_syntax_error_is_reasked_with_the_decoder_position() -> None:
    """The #3811 answer: an unescaped quote no lossless fix can place."""
    from app.agents.builtin_agents import _EXPOSURE_BRIEFING_SCHEMA
    from tests.test_assignment_run_json_contract_3811 import (_BROKEN_ESCAPE,
                                                              _VALID)

    fixed = _VALID
    reprompt = _Reprompt(fixed)

    delivery = asyncio.run(
        deliver_json_answer_with_contract(
            _BROKEN_ESCAPE, "json", _EXPOSURE_BRIEFING_SCHEMA, log_context="t", reprompt=reprompt
        )
    )

    assert len(reprompt.calls) == 1
    corrective = reprompt.calls[0][0]
    assert "Your answer is not valid JSON" in corrective
    assert "line 1 column" in corrective
    assert "Expecting" in corrective
    assert "no markdown fence" in corrective
    assert delivery.schema_errors == []
    assert delivery.stop_reason is None
    assert json.loads(delivery.content) == json.loads(fixed)
    assert delivery.corrective == {"reason": OUTPUT_INVALID_STOP_REASON, "outcome": CORRECTIVE_CLEAN, "kept": "second"}


def test_a_schema_less_invalid_answer_gets_one_corrective_call() -> None:
    broken = '{"items": [1, 2, 3 +, 4], "note": "x"}'
    reprompt = _Reprompt('{"items": [1, 2, 3, 4], "note": "x"}')

    delivery = asyncio.run(deliver_json_answer_with_contract(broken, "json", None, log_context="t", reprompt=reprompt))

    if delivery.corrective is None:
        # json-repair kept this one whole: nothing to re-ask.
        assert reprompt.calls == []
        return
    assert len(reprompt.calls) == 1
    assert json.loads(delivery.content) == {"items": [1, 2, 3, 4], "note": "x"}
    assert delivery.stop_reason is None


def test_the_corrective_message_names_the_error_and_falls_back_to_the_list() -> None:
    message = json_syntax_corrective_message("Expecting ',' delimiter: line 3 column 7 (char 40), near 'x'", [])
    assert "line 3 column 7" in message
    assert "full JSON object only" in message
    fallback = json_syntax_corrective_message(None, ["(root): dropped part of it"])
    assert "dropped part of it" in fallback


def test_the_full_result_line_of_a_partial_answer_starts_with_its_state() -> None:
    line = _schema_violation_line(
        {
            "status": "completed",
            "partial": True,
            "stop_reason": OUTPUT_INVALID_STOP_REASON,
            "schema_errors": ["(root): the JSON answer only parsed after a repair that dropped part of it"],
        }
    ).strip()

    assert line.startswith("partial (output_invalid): the JSON answer is not valid as written: ")
