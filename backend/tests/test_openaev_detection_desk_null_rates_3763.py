"""A coverage rate nothing measured is null, never a measured 0% (#3763)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from app.agents import openaev_detection_desk as desk
from app.agents.builtin_roi_units import BUILTIN_ROI_UNITS
from app.services import roi
from app.services.structured_output import coerce_types, validate_and_parse

_CONTROLS = ("prevention", "detection", "logging")
_PERSONAS = Path(desk.__file__).resolve().parent / "seed_data" / "agent_persona"


def _report(**coverage: object) -> dict:
    return {
        "headline": "Detection holds, logging was not measured this week.",
        "coverage": coverage,
        "closed_gaps": ["T1059 on srv-1"],
        "open_gaps": [],
        "gaps_item_not_live": [],
        "gaps_without_item": [],
        "missing_context": ["No executed pair carried a logging expectation."],
    }


def _report_errors(report: dict) -> list[str]:
    return [e.message for e in Draft7Validator(desk._REPORT_SCHEMA).iter_errors(report)]


def test_a_null_rate_is_a_valid_report() -> None:
    assert _report_errors(_report(prevention=80, detection=55.5, logging=None)) == []


def test_a_measured_zero_stays_valid() -> None:
    assert _report_errors(_report(prevention=0, detection=0, logging=0)) == []


def test_a_rate_left_out_still_fails_because_every_rate_is_required() -> None:
    errors = _report_errors(_report(prevention=80, detection=55))
    assert any("'logging' is a required property" in e for e in errors)


@pytest.mark.parametrize("schema_name", ["_REPORT_SCHEMA", "_GAP_SCHEMA"])
def test_every_rate_says_what_null_and_zero_mean(schema_name: str) -> None:
    coverage = getattr(desk, schema_name)["properties"]["coverage"]["properties"]
    for control in _CONTROLS:
        rate = coverage[control]
        assert rate["type"] == ["number", "null"], control
        assert "empty denominator" in rate["description"], control
        assert "0 only when measured and none met" in rate["description"], control
    assert coverage["measured"]["additionalProperties"] == {"type": "integer"}


def test_the_gap_analyst_keeps_a_null_rate_through_coercion() -> None:
    answer = {
        "simulation": "Weekly APT29 (sim-1)",
        "gaps": [],
        "not_executed": [],
        "execution_failures": [],
        "coverage": {"prevention": "75", "detection": 50, "logging": None, "measured": {"logging": 0}},
        "missing_context": [],
    }
    coerced = coerce_types(answer, desk._GAP_SCHEMA)
    assert coerced["coverage"]["logging"] is None
    # A nullable number still coerces a numeric string.
    assert coerced["coverage"]["prevention"] == 75.0
    parsed, errors = validate_and_parse(json.dumps(answer), desk._GAP_SCHEMA)
    assert errors == []
    assert parsed["coverage"]["logging"] is None


def test_a_null_rate_counts_nothing_in_the_roi() -> None:
    declaration = BUILTIN_ROI_UNITS[desk.COVERAGE_REPORTER]
    with_null = _report(prevention=None, detection=None, logging=None)
    assert roi.count_units(declaration, with_null) == len(with_null["closed_gaps"])
    assert roi.count_units(declaration, {**with_null, "closed_gaps": []}) == 0


def test_the_prompts_say_null_never_zero() -> None:
    reporter = (_PERSONAS / f"{desk.COVERAGE_REPORTER}.md").read_text(encoding="utf-8")
    analyst = (_PERSONAS / f"{desk.GAP_ANALYST}.md").read_text(encoding="utf-8")
    for text in (reporter, analyst):
        assert "`null`" in text and "never `0`" in text and "coverage.measured" in text
    weekly = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Weekly coverage report")
    assert "null, never 0" in weekly["prompt"]
