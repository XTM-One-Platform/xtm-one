"""A code fence inside a JSON string value never cuts the answer (#3376).

A JSON producer's answer whose string values hold a markdown fence (a KQL
block in a detection rule's description) was cut at that inner fence, the
fragment rebuilt by the repair and delivered as a completed answer. The whole
payload now wins when it parses, and a payload that only parses after a repair
that dropped part of it is delivered as written, marked output_invalid.
"""

from __future__ import annotations

import json

import pytest
from app.services.structured_output import (OUTPUT_INVALID_STOP_REASON,
                                            SCHEMA_VIOLATION_STOP_REASON,
                                            deliver_json_answer_checked,
                                            deliver_json_answer_with_contract,
                                            emit_bare_json, extract_json_text,
                                            lossy_repair_error,
                                            schema_violation_note)

_RULES = {
    "rules": [
        {
            "name": "A",
            "description": "Detects [domain-name:value = 'x.com'].\n**KQL:**\n```kql\nDnsEvents | where Name == \"x.com\"\n```\nend",
            "pattern": "[domain-name:value = 'x.com']",
            "pattern_type": "stix",
        },
        {"name": "B", "description": "y"},
    ]
}
_REPRODUCTION = "```json\n" + json.dumps(_RULES) + "\n```"


def test_the_reproduction_delivers_both_rules_unchanged():
    assert json.loads(extract_json_text(_REPRODUCTION)) == _RULES
    delivery = deliver_json_answer_checked(_REPRODUCTION, "json", None, log_context="t")
    assert json.loads(delivery.content) == _RULES
    assert delivery.schema_errors == []
    assert delivery.stop_reason is None


def test_an_unfenced_payload_with_an_inner_fence_is_kept_whole():
    raw = "Here are the rules:\n" + json.dumps(_RULES) + "\nDone."
    out = emit_bare_json(raw, log_context="t")
    assert out is not None
    assert json.loads(out) == _RULES


def test_a_payload_with_an_inner_fence_is_kept_whole_under_a_schema():
    schema = {"type": "object", "required": ["rules"], "properties": {"rules": {"type": "array", "minItems": 2}}}
    delivery = deliver_json_answer_checked(_REPRODUCTION, "json", schema, log_context="t")
    assert json.loads(delivery.content) == _RULES
    assert delivery.schema_errors == []


def test_a_cut_payload_is_delivered_as_written_and_marked_output_invalid():
    # Damaged beyond a syntax fix: the inner fence's quote breaks the string,
    # the repair can only rebuild a fragment, with fewer rules than written.
    broken = _REPRODUCTION.replace('\\"x.com\\"', '"x.com"').replace(', {"name": "B"', ', {"name": "B" "oops"')
    delivery = deliver_json_answer_checked(broken, "json", None, log_context="t")
    assert delivery.stop_reason == OUTPUT_INVALID_STOP_REASON
    assert delivery.content == broken
    assert delivery.schema_errors


def test_a_repair_that_closes_a_string_keeps_every_rule():
    rules = ", ".join(f'{{"name": "R{i}", "description": "rule number {i} with a long text"}}' for i in range(4))
    # Rule 1's string misses its closing quote: a syntax-only repair, every rule kept.
    raw = '{"rules": [' + rules.replace('"rule number 1 with a long text"', '"rule number 1 with a long text') + "]}"
    delivery = deliver_json_answer_checked(raw, "json", None, log_context="t")
    assert delivery.stop_reason is None
    assert len(json.loads(delivery.content)["rules"]) == 4


def test_a_repair_that_drops_most_of_the_payload_is_never_a_clean_delivery():
    assert lossy_repair_error('{"rules": [' + '{"n": 1}, ' * 20 + "oops]", '{"rules": [{"n": 1}]}') is not None


def test_a_syntax_only_repair_is_still_delivered_clean():
    delivery = deliver_json_answer_checked('{"rules": [1, 2,],}', "json", None, log_context="t")
    assert json.loads(delivery.content) == {"rules": [1, 2]}
    assert delivery.stop_reason is None
    assert delivery.schema_errors == []


@pytest.mark.parametrize(
    ("raw", "delivered", "lossy"),
    [
        ('{"a": 1}', '{"a": 1}', False),
        ('{"a": [1, 2,]}', '{"a": [1, 2]}', False),
        ('{"\\u0061": 1,}', '{"a": 1}', False),
        ('{"a": "' + "\\u00e9" * 40 + '",}', json.dumps({"a": "\u00e9" * 40}, ensure_ascii=False), False),
        ('{"a": "' + "x" * 200 + '", "b": [1, 2, 3', '{"a": "xx"}', True),
    ],
)
def test_lossy_repair_error(raw, delivered, lossy):
    assert (lossy_repair_error(raw, delivered) is not None) is lossy


def test_an_escaped_key_repaired_losslessly_is_delivered_clean():
    delivery = deliver_json_answer_checked('{"\\u0061": 1,}', "json", None, log_context="t")
    assert json.loads(delivery.content) == {"a": 1}
    assert delivery.stop_reason is None
    assert delivery.schema_errors == []


def test_the_note_names_output_invalid():
    note = schema_violation_note(["(root): cut"], OUTPUT_INVALID_STOP_REASON)
    assert note.startswith(f"partial ({OUTPUT_INVALID_STOP_REASON})")
    assert schema_violation_note(["x"]).startswith(f"partial ({SCHEMA_VIOLATION_STOP_REASON})")


@pytest.mark.asyncio
async def test_the_contract_carries_the_stop_reason_without_a_schema():
    raw = '{"rules": [{"name": "B" "oops", "description": "y"}]}'
    delivery = await deliver_json_answer_with_contract(raw, "json", None, log_context="t", reprompt=None)
    assert delivery.stop_reason == OUTPUT_INVALID_STOP_REASON
    assert delivery.content == raw
    assert delivery.schema_errors
