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

import json
import uuid
from typing import Any

import pytest

from app.services.builtin_tools.ctem_cases import build_ctem_case_tools
from app.services.builtin_tools.memory import build_memory_search_tool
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
        "summary": "Seen by a passive scan, confirmed by validation.",
    }
    assert validate_tool_arguments("decide_ctem_case_remediation", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced is not None
    assert coerced["options"] == [{"key": "a", "label": "A", "expected_loss_before": 1000}]
    assert validate_tool_arguments("decide_ctem_case_remediation", coerced, schema) is None


# A model's null that reaches the loop as the string "null" (#2990).


@pytest.mark.parametrize("kind", ["integer", "number", "boolean", "array", "object"])
@pytest.mark.parametrize("text", ["null", " NULL ", "Null"])
def test_a_stringified_null_on_an_optional_non_string_property_is_dropped(kind: str, text: str) -> None:
    schema = {"type": "object", "properties": {"limit": {"type": kind}}}
    args = {"limit": text}
    assert validate_tool_arguments("t", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {}
    assert args == {"limit": text}  # never mutated in place
    assert validate_tool_arguments("t", coerced, schema) is None


def test_a_required_stringified_null_is_kept_and_still_rejected() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": ["limit"]}
    args = {"limit": "null"}
    assert coerce_tool_arguments(args, schema) is args
    assert validate_tool_arguments("t", args, schema) is not None


@pytest.mark.parametrize(
    "prop",
    [
        pytest.param({"type": "string"}, id="string"),
        pytest.param({"type": ["string", "integer"]}, id="string-or-integer"),
        pytest.param({"anyOf": [{"type": "string"}, {"type": "integer"}]}, id="anyOf-string"),
    ],
)
def test_an_optional_string_keeps_the_text_null(prop: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"a": prop}}
    args = {"a": "null"}
    assert coerce_tool_arguments(args, schema) is args


def test_a_nullable_type_still_turns_the_text_null_into_none() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": ["integer", "null"]}}}
    assert coerce_tool_arguments({"limit": "null"}, schema) == {"limit": None}


def test_a_text_that_only_contains_null_is_not_dropped() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    args = {"limit": "nullable"}
    assert coerce_tool_arguments(args, schema) is args


def test_a_nested_stringified_null_is_dropped() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "cost": {"type": "number"}},
                    "required": ["key"],
                },
            }
        },
    }
    coerced = coerce_tool_arguments({"options": [{"key": "a", "cost": "null"}]}, schema)
    assert coerced == {"options": [{"key": "a"}]}
    assert validate_tool_arguments("t", coerced, schema) is None


def test_search_memory_with_a_stringified_null_limit_validates() -> None:
    """The reproduction of #2990 on the real tool schema."""
    definitions, _executor = build_memory_search_tool(agent_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()))
    schema = next(d.input_schema for d in definitions if d.name == "search_memory")
    args = {"query": "x", "limit": "null"}
    assert validate_tool_arguments("search_memory", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {"query": "x"}
    assert validate_tool_arguments("search_memory", coerced, schema) is None


# #3012: a model's null (or scalar) that reached the loop JSON-encoded twice,
# the string holding the quote characters: '"null"', '"5"'.


@pytest.mark.parametrize("kind", ["integer", "number", "boolean", "array", "object"])
@pytest.mark.parametrize("text", ['"null"', ' "NULL" ', '" null "'])
def test_a_json_quoted_null_on_an_optional_non_string_property_is_dropped(kind: str, text: str) -> None:
    schema = {"type": "object", "properties": {"limit": {"type": kind}}}
    args = {"limit": text}
    assert validate_tool_arguments("t", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {}
    assert args == {"limit": text}  # never mutated in place
    assert validate_tool_arguments("t", coerced, schema) is None


def test_search_memory_with_a_json_quoted_null_limit_validates() -> None:
    """The reproduction of #3012 on the real tool schema."""
    definitions, _executor = build_memory_search_tool(agent_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()))
    schema = next(d.input_schema for d in definitions if d.name == "search_memory")
    args = {"query": "x", "limit": '"null"'}
    assert validate_tool_arguments("search_memory", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {"query": "x"}
    assert validate_tool_arguments("search_memory", coerced, schema) is None


@pytest.mark.parametrize(
    ("kind", "text", "expected"),
    [
        ("integer", '"5"', 5),
        ("number", '"2.5"', 2.5),
        ("boolean", '"true"', True),
    ],
)
def test_a_json_quoted_scalar_is_unwrapped_once_and_coerced(kind: str, text: str, expected: Any) -> None:
    schema = {"type": "object", "properties": {"limit": {"type": kind}}}
    coerced = coerce_tool_arguments({"limit": text}, schema)
    assert coerced == {"limit": expected}
    assert validate_tool_arguments("t", coerced, schema) is None


def test_a_json_quoted_null_on_a_nullable_type_becomes_none() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": ["integer", "null"]}}}
    assert coerce_tool_arguments({"limit": '"null"'}, schema) == {"limit": None}


@pytest.mark.parametrize(
    "prop",
    [
        pytest.param({"type": "string"}, id="string"),
        pytest.param({"type": ["string", "integer"]}, id="string-or-integer"),
    ],
)
def test_an_optional_string_keeps_the_json_quoted_null(prop: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"a": prop}}
    args = {"a": '"null"'}
    assert coerce_tool_arguments(args, schema) is args


def test_a_required_json_quoted_null_is_kept_and_still_rejected() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": ["limit"]}
    args = {"limit": '"null"'}
    assert coerce_tool_arguments(args, schema) is args
    assert validate_tool_arguments("t", args, schema) is not None


@pytest.mark.parametrize("text", ['"nullable"', '"', '""', '"null', '"\\u006eull" x'])
def test_a_quoted_text_that_is_not_a_quoted_null_is_kept(text: str) -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    args = {"limit": text}
    assert coerce_tool_arguments(args, schema) is args


_TWICE_QUOTED_NULL = json.dumps(json.dumps("null"))  # '"\\"null\\""', #3047


@pytest.mark.parametrize("kind", ["integer", "number", "boolean", "array", "object"])
def test_a_null_quoted_twice_on_an_optional_non_string_property_is_dropped(kind: str) -> None:
    schema = {"type": "object", "properties": {"limit": {"type": kind}}}
    args = {"limit": _TWICE_QUOTED_NULL}
    assert validate_tool_arguments("t", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {}
    assert args == {"limit": _TWICE_QUOTED_NULL}  # never mutated in place
    assert validate_tool_arguments("t", coerced, schema) is None


def test_search_memory_with_a_null_quoted_twice_limit_validates() -> None:
    """The reproduction of #3047 on the real tool schema."""
    definitions, _executor = build_memory_search_tool(agent_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()))
    schema = next(d.input_schema for d in definitions if d.name == "search_memory")
    args = {"query": "x", "limit": _TWICE_QUOTED_NULL}
    assert validate_tool_arguments("search_memory", args, schema) is not None
    coerced = coerce_tool_arguments(args, schema)
    assert coerced == {"query": "x"}
    assert validate_tool_arguments("search_memory", coerced, schema) is None


def test_a_scalar_quoted_twice_is_unwrapped_and_coerced() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    coerced = coerce_tool_arguments({"limit": json.dumps(json.dumps("5"))}, schema)
    assert coerced == {"limit": 5}
    assert validate_tool_arguments("t", coerced, schema) is None


def test_an_optional_string_keeps_the_null_quoted_twice() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    args = {"a": _TWICE_QUOTED_NULL}
    assert coerce_tool_arguments(args, schema) is args


def test_a_required_null_quoted_twice_is_kept_and_still_rejected() -> None:
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": ["limit"]}
    args = {"limit": _TWICE_QUOTED_NULL}
    assert coerce_tool_arguments(args, schema) is args
    assert validate_tool_arguments("t", args, schema) is not None


def test_unwrapping_stops_at_its_level_bound() -> None:
    """A null quoted past the bound is not read as null: the validator reports it."""
    text = "null"
    for _ in range(5):
        text = json.dumps(text)
    schema = {"type": "object", "properties": {"limit": {"type": "integer"}}}
    args = {"limit": text}
    assert coerce_tool_arguments(args, schema) == args
    assert validate_tool_arguments("t", args, schema) is not None


def test_a_nested_json_quoted_null_is_dropped() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "cost": {"type": "number"}},
                    "required": ["key"],
                },
            }
        },
    }
    coerced = coerce_tool_arguments({"options": [{"key": "a", "cost": '"null"'}]}, schema)
    assert coerced == {"options": [{"key": "a"}]}
    assert validate_tool_arguments("t", coerced, schema) is None
