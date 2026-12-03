"""A composed output schema declares the paths a plain one does.

The builder offers `{{a1.fields.verdict.score}}` from the schema
`POST /flows/output-schemas` answers. A schema written with `$defs` / `$ref`
(as Pydantic emits it) or composed with `allOf` is answered self-contained
(`resolved_schema`), so the builder reads one plain tree; the run publishes
`fields` for such a schema all the same.
"""

from __future__ import annotations

from app.services.flow_output_schemas import _is_object_schema, resolved_schema

VERDICT = {"type": "object", "properties": {"score": {"type": "number"}}}


def test_a_nested_ref_is_inlined_with_its_own_description():
    schema = {
        "type": "object",
        "properties": {"verdict": {"$ref": "#/$defs/Verdict", "description": "The call"}},
        "$defs": {"Verdict": VERDICT},
    }

    assert resolved_schema(schema) == {
        "type": "object",
        "properties": {
            "verdict": {
                "description": "The call",
                "type": "object",
                "properties": {"score": {"type": "number"}},
            }
        },
    }


def test_a_root_ref_declares_fields():
    schema = {"$ref": "#/definitions/Verdict", "definitions": {"Verdict": VERDICT}}

    resolved = resolved_schema(schema)

    assert resolved == VERDICT
    assert _is_object_schema(resolved)
    assert not _is_object_schema(schema)


def test_all_of_merges_properties_and_required():
    schema = {
        "allOf": [
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            {"properties": {"b": {"$ref": "#/$defs/B"}}, "required": ["a", "b"]},
        ],
        "$defs": {"B": {"type": "array", "items": {"$ref": "#/$defs/Item"}}, "Item": VERDICT},
    }

    resolved = resolved_schema(schema)

    assert resolved["type"] == "object"
    assert resolved["required"] == ["a", "b"]
    assert resolved["properties"]["a"] == {"type": "string"}
    assert resolved["properties"]["b"] == {"type": "array", "items": VERDICT}
    assert _is_object_schema(resolved)


def test_the_node_own_keywords_win_over_its_all_of():
    schema = {"type": "object", "description": "mine", "allOf": [{"description": "theirs"}]}

    assert resolved_schema(schema)["description"] == "mine"


def test_refs_inside_branches_and_items_are_inlined():
    schema = {
        "type": "object",
        "properties": {
            "hits": {"type": "array", "items": {"$ref": "#/$defs/V"}},
            "maybe": {"anyOf": [{"$ref": "#/$defs/V"}, {"type": "null"}]},
        },
        "$defs": {"V": VERDICT},
    }

    props = resolved_schema(schema)["properties"]

    assert props["hits"]["items"] == VERDICT
    assert props["maybe"]["anyOf"] == [VERDICT, {"type": "null"}]


def test_a_recursive_ref_stops_at_its_second_visit():
    schema = {
        "$ref": "#/$defs/Node",
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "child": {"$ref": "#/$defs/Node"}},
            }
        },
    }

    resolved = resolved_schema(schema)

    assert resolved["properties"]["name"] == {"type": "string"}
    assert resolved["properties"]["child"] == {}


def test_a_ref_naming_nothing_or_elsewhere_is_any():
    schema = {
        "type": "object",
        "properties": {
            "missing": {"$ref": "#/$defs/Nope"},
            "remote": {"$ref": "https://example.com/schema.json"},
            "escaped": {"$ref": "#/$defs/a~1b"},
        },
        "$defs": {"a/b": {"type": "boolean"}},
    }

    props = resolved_schema(schema)["properties"]

    assert props["missing"] == {}
    assert props["remote"] == {}
    assert props["escaped"] == {"type": "boolean"}


def test_a_ref_reused_everywhere_is_bounded():
    # Four levels, each holding the next one 40 times: 40**4 copies unbounded.
    defs: dict = {
        f"L{i}": {
            "type": "object",
            "properties": {f"p{n}": {"$ref": f"#/$defs/L{i + 1}"} for n in range(40)},
        }
        for i in range(4)
    }
    defs["L4"] = {"type": "string"}

    resolved = resolved_schema({"$ref": "#/$defs/L0", "$defs": defs})

    def count(node) -> int:
        if not isinstance(node, dict):
            return 0
        return 1 + sum(count(child) for child in (node.get("properties") or {}).values())

    assert resolved["type"] == "object"
    assert set(resolved["properties"]) == {f"p{n}" for n in range(40)}
    # Past the budget every node is `{}`, which still counts once here.
    assert count(resolved) < 2000 + 40 * 40


def test_a_union_of_objects_declares_fields_but_a_mixed_one_does_not():
    assert _is_object_schema({"anyOf": [VERDICT, {"type": "null"}]})
    assert _is_object_schema({"oneOf": [VERDICT, {"properties": {"z": {}}}]})
    assert not _is_object_schema({"anyOf": [VERDICT, {"type": "string"}]})
    assert not _is_object_schema({"anyOf": [{"type": "null"}]})
    assert not _is_object_schema({"type": "array", "anyOf": [VERDICT]})
