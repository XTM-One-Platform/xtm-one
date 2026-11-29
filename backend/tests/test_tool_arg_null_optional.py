"""An explicit ``null`` on an optional, non-nullable tool argument reads as absent.

The failure this pins (#2941): a model called ``decide_ctem_case_remediation``
with ``"not_priced_reason": null`` inside an option and was told
``None is not of type 'string'``; the tool was not executed, the model dropped
the field and retried, one full turn lost for an intent that was never
ambiguous. The coercion pass now drops such a key before validation, at the
top level and inside nested objects and array items. A required key, or a
schema that may admit ``null``, keeps its ``None`` for the validator.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.builtin_tools.ctem_cases import build_ctem_case_tools
from app.tools.agent_loop import coerce_tool_arguments, validate_tool_arguments

_PLAIN = {"type": "object", "properties": {"a": {"type": "string"}}}


def test_a_null_on_an_optional_plain_property_is_dropped() -> None:
    args = {"a": None}
    coerced = coerce_tool_arguments(args, _PLAIN)
    assert coerced == {}
    assert args == {"a": None}  # never mutated in place
    assert validate_tool_arguments("t", coerced, _PLAIN) is None


def test_the_other_keys_are_kept_and_still_coerced() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "n": {"type": "integer"}},
    }
    assert coerce_tool_arguments({"a": None, "n": "3"}, schema) == {"n": 3}


@pytest.mark.parametrize(
    "prop",
    [
        pytest.param({"type": ["string", "null"]}, id="null-in-type-list"),
        pytest.param({"type": "null"}, id="null-type"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "null"}]}, id="anyOf-null-branch"),
        pytest.param({"oneOf": [{"type": "integer"}, {"type": "null"}]}, id="oneOf-null-branch"),
        pytest.param({"anyOf": [{"$ref": "#/$defs/M"}, {"type": "string"}]}, id="ref-branch"),
        pytest.param({"enum": ["x", None]}, id="enum-holding-null"),
        pytest.param({"const": None}, id="const-null"),
        pytest.param({}, id="no-type"),
        pytest.param({"$ref": "#/$defs/M"}, id="ref"),
        pytest.param({"allOf": [{"type": "string"}]}, id="allOf"),
    ],
)
def test_a_schema_that_may_admit_null_keeps_the_null(prop: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"a": prop}, "$defs": {"M": {"type": "object"}}}
    args = {"a": None}
    assert coerce_tool_arguments(args, schema) is args


def test_a_required_null_is_kept_and_still_rejected() -> None:
    schema = {**_PLAIN, "required": ["a"]}
    args = {"a": None}
    assert coerce_tool_arguments(args, schema) is args
    assert validate_tool_arguments("t", args, schema) is not None


def test_nested_objects_and_array_items_drop_their_optional_nulls() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "label": {"type": "string"},
                        "cost": {"type": "number"},
                        "note": {"type": "string"},
                    },
                    "required": ["key", "label"],
                },
            },
            "meta": {
                "type": "object",
                "properties": {"tag": {"type": "string"}, "keep": {"type": ["string", "null"]}},
            },
        },
    }
    args = {
        "options": [
            {"key": "a", "label": "A", "cost": None, "note": None},
            {"key": "b", "label": "B", "cost": "5"},
        ],
        "meta": {"tag": None, "keep": None},
    }
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {
        "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B", "cost": 5}],
        "meta": {"keep": None},
    }
    assert validate_tool_arguments("t", coerced, schema) is None


def test_a_required_nested_null_is_kept() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                    "required": ["key"],
                },
            }
        },
    }
    args = {"options": [{"key": None}]}
    assert coerce_tool_arguments(args, schema) is args
    assert validate_tool_arguments("t", args, schema) is not None


def test_identity_is_preserved_without_nulls() -> None:
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"k": {"type": "string"}}},
            }
        },
    }
    args = {"items": [{"k": "x"}]}
    assert coerce_tool_arguments(args, schema) is args


def test_decide_ctem_case_remediation_option_nulls_validate() -> None:
    """The reproduction of #2941 on the real tool schema."""
    definitions, _executor = build_ctem_case_tools(user_id=str(uuid.uuid4()), agent_id=str(uuid.uuid4()))
    schema = next(d.input_schema for d in definitions if d.name == "decide_ctem_case_remediation")
    option_props = schema["properties"]["options"]["items"]["properties"]
    nullable_free = [
        name for name in ("cost", "expected_loss_after", "runbook", "residual_risk") if name in option_props
    ]
    args = {
        "case_id": str(uuid.uuid4()),
        "options": [
            {
                "key": "a",
                "label": "A",
                "expected_loss_before": 1000,
                **{name: None for name in nullable_free},
                **({"not_priced_reason": None} if "not_priced_reason" in option_props else {}),
            }
        ],
        "recommendation": "a",
    }
    assert validate_tool_arguments("decide_ctem_case_remediation", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced is not None
    assert coerced["options"] == [{"key": "a", "label": "A", "expected_loss_before": 1000}]
    assert validate_tool_arguments("decide_ctem_case_remediation", coerced, schema) is None
