"""Anthropic output schemas never carry the array bounds its API refuses (#4779).

``output_config.format.schema`` answers ``maxItems`` (and a ``minItems`` other
than 0 or 1) with HTTP 400 "For 'array' type, property 'maxItems' is not
supported": a delegated run whose caller bounded a list in its
``output_schema`` spent its whole budget, then died on its final generation
with a bare "HTTP 400 invalid_request_error". The bounds are stripped on the
wire and still checked client-side, and a refused request names what was
refused in the chain error.
"""

from __future__ import annotations

import json

import anthropic
import httpx
from app.llm.router import AllProvidersFailedError, FailoverLeg
from app.services.structured_output import (build_anthropic_structured_output,
                                            build_bedrock_structured_output,
                                            validate_and_parse)

_BOUNDED = {
    "type": "object",
    "properties": {
        "ids": {"type": "array", "items": {"type": "string"}, "maxItems": 5, "minItems": 2},
        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "notes": {"type": "array", "items": {"type": "string"}, "minItems": 0, "maxItems": 3},
    },
    "required": ["ids"],
}

_REFUSAL = "output_config.format.schema: For 'array' type, property 'maxItems' is not supported"


def test_anthropic_schema_drops_max_items_and_min_items_above_one() -> None:
    props = build_anthropic_structured_output(_BOUNDED)["schema"]["properties"]

    assert props["ids"] == {"type": "array", "items": {"type": "string"}}
    assert props["tags"]["minItems"] == 1
    assert props["notes"] == {"type": "array", "items": {"type": "string"}, "minItems": 0}


def test_nested_and_referenced_arrays_are_stripped_too() -> None:
    schema = {
        "type": "object",
        "properties": {"groups": {"type": "array", "maxItems": 2, "items": {"$ref": "#/$defs/group"}}},
        "$defs": {"group": {"type": "object", "properties": {"m": {"type": "array", "minItems": 4}}}},
    }

    out = build_anthropic_structured_output(schema)["schema"]

    assert "maxItems" not in out["properties"]["groups"]
    assert "minItems" not in out["$defs"]["group"]["properties"]["m"]
    assert "maxItems" not in json.dumps(out)


def test_the_caller_schema_is_left_untouched() -> None:
    before = json.dumps(_BOUNDED, sort_keys=True)
    build_anthropic_structured_output(_BOUNDED)
    assert json.dumps(_BOUNDED, sort_keys=True) == before


def test_bedrock_schema_drops_the_same_bounds() -> None:
    sent = json.loads(build_bedrock_structured_output(_BOUNDED)["textFormat"]["structure"]["jsonSchema"]["schema"])

    assert "maxItems" not in json.dumps(sent)
    assert "minItems" not in sent["properties"]["ids"]
    assert sent["properties"]["tags"]["minItems"] == 1


def test_an_answer_over_the_stripped_bound_is_still_off_schema() -> None:
    answer = json.dumps({"ids": ["a", "b", "c", "d", "e", "f"]})

    _, errors = validate_and_parse(answer, _BOUNDED)

    assert any("ids" in error and "too long" in error for error in errors)


def test_an_answer_under_the_stripped_min_items_is_still_off_schema() -> None:
    _, errors = validate_and_parse(json.dumps({"ids": ["a"]}), _BOUNDED)

    assert any("ids" in error for error in errors)


def _refused(message: str = _REFUSAL) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return anthropic.BadRequestError(message, response=httpx.Response(400, request=request), body=body)


def test_a_refused_request_names_what_was_refused() -> None:
    leg = FailoverLeg.of("anthropic", _refused(), model="claude-opus-5-5")

    assert leg.status == 400
    assert leg.message == _REFUSAL
    assert leg.outcome() == f"HTTP 400 invalid_request_error ({_REFUSAL})"
    assert leg.as_dict()["message"] == _REFUSAL


def test_the_chain_error_carries_the_provider_message() -> None:
    error = AllProvidersFailedError([("anthropic", _refused())], tried=[(None, "claude-opus-5-5")])

    assert f"claude-opus-5-5: HTTP 400 invalid_request_error ({_REFUSAL})" in str(error)


def test_the_provider_message_is_bounded_and_redacted() -> None:
    secret = "sk-ant-api03-" + "a" * 60
    leg = FailoverLeg.of("anthropic", _refused(f"bad key {secret} " + "x" * 400), model="m")

    assert leg.message is not None
    assert len(leg.message) <= 160
    assert secret not in leg.outcome()


def test_a_rate_limit_keeps_its_short_outcome() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "Number of requests exceeded"}}
    exc = anthropic.RateLimitError("slow down", response=httpx.Response(429, request=request), body=body)

    assert FailoverLeg.of("anthropic", exc, model="m").outcome() == "HTTP 429 rate_limit_error"
