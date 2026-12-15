"""An optional field answered null is delivered as absent, not off the schema (#3541).

The schema footer told the model to "use null for optional fields", while
Draft 7 validation rejected that null on a property typed ``"string"`` or
``"number"``: a complete answer ended ``partial`` with ``schema_violation``.
Coercion now drops an optional key answered null when its schema does not
admit null, the footer and the corrective re-prompt say to omit the key, a
required key answered null still fails, and the run record of a partial
delegated answer names the failing fields.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from app.services.roi_records import structured_output_of
from app.services.structured_output import (OMIT_OPTIONAL_RULE,
                                            build_schema_prompt,
                                            deliver_json_answer_with_contract,
                                            schema_corrective_message,
                                            validate_and_parse)
from app.services.sub_agent import delegated_run_schema_errors

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["a"],
    "properties": {
        "a": {"type": "string"},
        "b": {"type": "string"},
        "c": {"type": "object", "properties": {"d": {"type": "number"}}},
    },
}


class _Reprompt:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, corrective: str, _answer: str) -> str | None:
        self.calls.append(corrective)
        return None


@pytest.mark.asyncio
async def test_optional_nulls_are_dropped_and_the_answer_is_delivered_whole() -> None:
    reprompt = _Reprompt()
    delivery = await deliver_json_answer_with_contract(
        '{"a": "x", "b": null, "c": {"d": null}}', "json", _SCHEMA, log_context="test", reprompt=reprompt
    )

    assert reprompt.calls == []
    assert delivery.schema_errors == []
    assert json.loads(delivery.content) == {"a": "x", "c": {}}


def test_optional_nulls_in_array_items_are_dropped() -> None:
    schema = {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["k"],
                    "properties": {"k": {"type": "string"}, "v": {"type": "integer"}},
                },
            }
        },
    }
    data, errors = validate_and_parse('{"rows": [{"k": "a", "v": null}]}', schema)

    assert errors == []
    assert data == {"rows": [{"k": "a"}]}


def test_a_required_key_answered_null_still_fails() -> None:
    data, errors = validate_and_parse('{"a": null}', _SCHEMA)

    assert data == {"a": None}
    assert errors
    assert any(error.startswith("Validation error at a:") for error in errors)


@pytest.mark.parametrize(
    "prop",
    [
        {"type": ["string", "null"]},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"oneOf": [{"type": "null"}, {"type": "number"}]},
        {"enum": ["x", None]},
        {},
    ],
)
def test_a_property_that_admits_null_keeps_it(prop: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"b": prop}}
    data, errors = validate_and_parse('{"b": null}', schema)

    assert errors == []
    assert data == {"b": None}


def test_the_schema_prompt_says_to_omit_optional_fields() -> None:
    prompt = build_schema_prompt(_SCHEMA)

    assert "Use null for optional fields" not in prompt
    assert "Omit optional fields you cannot determine (use null only where the schema allows it)." in prompt


def test_the_corrective_message_says_to_omit_optional_fields() -> None:
    message = schema_corrective_message(["Validation error at a: None is not of type 'string'"])

    assert OMIT_OPTIONAL_RULE in message


def test_the_run_record_of_a_partial_answer_names_the_failing_fields() -> None:
    errors = ["Validation error at a: None is not of type 'string'"]
    task = SimpleNamespace(metadata_json={"partial": True, "schema_errors": errors})

    error = delegated_run_schema_errors(task)

    assert error is not None
    assert error.startswith("Off the output schema (partial answer):")
    assert "Validation error at a: None is not of type 'string'" in error


def test_the_schema_errors_leave_the_result_parseable_for_roi() -> None:
    """The errors go to the run's ``error``: the result stays the JSON answer ROI parses."""
    answer = '{"a": null}'
    task = SimpleNamespace(metadata_json={"partial": True, "schema_errors": ["Validation error at a"]})

    assert delegated_run_schema_errors(task) is not None
    assert structured_output_of(answer) == {"a": None}


def test_the_run_record_of_a_clean_answer_has_no_error() -> None:
    assert delegated_run_schema_errors(SimpleNamespace(metadata_json={})) is None
    assert delegated_run_schema_errors(None) is None
