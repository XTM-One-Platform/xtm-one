"""The variant change catalog (dev-docs/evaluation-variants.md, D3), with no database.

What a change may be, what its value must be, which changes an LLM Only
evaluation applies, and which change lists contradict themselves. Whether a
target is the agent's and a change changes something:
``tests/test_evaluation_variants_postgres.py``.
"""

from __future__ import annotations

import pytest

from app.services.evaluation.variants.ops import (
    CATALOG,
    MAX_CHANGES_PER_VARIANT,
    REFERENCE_LABEL,
    ChangeRefusedError,
    check_change,
    check_changes,
    check_name,
    parse_target,
)

PROMPT = "6f1c0a52-3b7e-4d0a-9c1e-2a5b8d4e7f01"
SKILL = "0b9e7d14-58a2-4c3f-8e61-7d2c9a1b5e02"
ROW = "9a4d2c71-6e3b-4f8a-b215-3c7e1d9f0a03"
# A target of every element kind a variant removes (phase 3).
REMOVABLE = (
    "builtin_tool:web_search",
    f"custom_tool:{ROW}",
    f"mcp_server:{ROW}",
    f"knowledge_base:{ROW}",
    "integration:opencti",
    f"handover:{ROW}",
)


@pytest.mark.parametrize(
    ("op", "target", "value", "stored"),
    [
        ("set", "temperature", 0, {"op": "set", "target": "temperature", "value": 0.0}),
        ("set", "temperature", 1.5, {"op": "set", "target": "temperature", "value": 1.5}),
        ("set", "reasoning_effort", "high", {"op": "set", "target": "reasoning_effort", "value": "high"}),
        ("set", "max_iterations", 40, {"op": "set", "target": "max_iterations", "value": 40}),
        ("set", "persona", "Answer briefly.", {"op": "set", "target": "persona", "value": "Answer briefly."}),
        ("set", "guardrails", "Never guess.", {"op": "set", "target": "guardrails", "value": "Never guess."}),
        ("set", f"skill:{SKILL}", "Sort by date.", {"op": "set", "target": f"skill:{SKILL}", "value": "Sort by date."}),
        ("pin", "persona", 2, {"op": "pin", "target": "persona", "value": 2}),
        ("pin", f"prompt:{PROMPT}", 1, {"op": "pin", "target": f"prompt:{PROMPT}", "value": 1}),
        ("pin", f"skill:{SKILL}", 3, {"op": "pin", "target": f"skill:{SKILL}", "value": 3}),
        ("remove", "persona", None, {"op": "remove", "target": "persona"}),
        ("remove", f"prompt:{PROMPT}", None, {"op": "remove", "target": f"prompt:{PROMPT}"}),
        ("remove", f"skill:{SKILL}", None, {"op": "remove", "target": f"skill:{SKILL}"}),
        ("remove", "prompts", None, {"op": "remove", "target": "prompts"}),
        ("remove", "skills", None, {"op": "remove", "target": "skills"}),
    ],
)
def test_every_phase_one_change_is_accepted_and_stored_normalised(op, target, value, stored):
    assert check_change(op, target, value).as_dict() == stored


@pytest.mark.parametrize(
    ("op", "target", "value", "message"),
    [
        ("patch", "temperature", 1, "Unknown operation"),
        ("set", "model", "gpt", "Unknown target"),
        ("set", "skill:not-a-uuid", "x", "Unknown target"),
        ("set", "tool:" + PROMPT, "x", "Unknown target"),
        ("set", "prompts", "x", "does not apply"),
        ("pin", "temperature", 1, "does not apply"),
        ("remove", "temperature", None, "does not apply"),
        ("set", f"prompt:{PROMPT}", "x", "does not apply"),
        ("set", "temperature", None, "needs a value"),
        ("set", "temperature", 2.5, "between 0 and 2"),
        ("set", "temperature", -0.1, "between 0 and 2"),
        ("set", "temperature", True, "a number"),
        ("set", "temperature", float("nan"), "a number"),
        ("set", "temperature", "0.5", "a number"),
        ("set", "reasoning_effort", "extreme", "reasoning effort is one of"),
        ("set", "max_iterations", 0, "between 1 and 1000"),
        ("set", "max_iterations", 1001, "between 1 and 1000"),
        ("set", "max_iterations", 12.5, "whole number"),
        ("pin", "persona", 0, "at least 1"),
        ("pin", "persona", True, "whole number"),
        ("set", "persona", "   ", "non-empty text"),
        ("set", "persona", "x" * 100_001, "longer than"),
        ("remove", "persona", "x", "takes no value"),
    ],
)
def test_a_change_outside_the_catalog_is_refused_naming_it(op, target, value, message):
    with pytest.raises(ChangeRefusedError, match=message):
        check_change(op, target, value)


@pytest.mark.parametrize("target", REMOVABLE)
def test_every_phase_three_element_is_removed_and_nothing_else_is_done_to_it(target):
    assert check_change("remove", target).as_dict() == {"op": "remove", "target": target}
    for op, value in (("set", "x"), ("pin", 1)):
        with pytest.raises(ChangeRefusedError, match="does not apply"):
            check_change(op, target, value)
    with pytest.raises(ChangeRefusedError, match="LLM Only"):
        check_change("remove", target, llm_only=True)


@pytest.mark.parametrize(
    "target",
    ["builtin_tool:", "builtin_tool:Web Search", "integration:open/cti", "custom_tool:a-name", "handover:analyst"],
)
def test_an_element_named_out_of_its_kind_s_form_is_unknown(target):
    """A row of this instance is a UUID; a built-in group or a provider, a lowercase name."""
    with pytest.raises(ChangeRefusedError, match="Unknown target"):
        check_change("remove", target)


def test_only_a_row_of_this_instance_is_bound_to_it():
    """A built-in group or a provider is named the same on every instance: an export carries it."""
    bound = {raw for raw in (*REMOVABLE, f"prompt:{PROMPT}", "temperature") if parse_target(raw).instance_bound}
    assert bound == {
        f"custom_tool:{ROW}",
        f"mcp_server:{ROW}",
        f"knowledge_base:{ROW}",
        f"handover:{ROW}",
        f"prompt:{PROMPT}",
    }


def test_llm_only_applies_the_persona_and_the_temperature_only():
    applied = {pair for pair, spec in CATALOG.items() if spec.llm_only}
    assert applied == {("set", "temperature"), ("set", "persona"), ("pin", "persona"), ("remove", "persona")}
    assert check_change("set", "temperature", 0.2, llm_only=True).value == 0.2
    with pytest.raises(ChangeRefusedError, match="LLM Only"):
        check_change("set", "guardrails", "Never guess.", llm_only=True)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ([], "at least one"),
        ([{"op": "set", "target": "temperature", "value": 0.1}] * (MAX_CHANGES_PER_VARIANT + 1), "at most"),
        (
            [{"op": "set", "target": "persona", "value": "A"}, {"op": "remove", "target": "persona"}],
            "Two changes on 'persona'",
        ),
        (
            [{"op": "remove", "target": "skills"}, {"op": "set", "target": f"skill:{SKILL}", "value": "B"}],
            "'skills' and one of its skills",
        ),
        (
            [{"op": "pin", "target": f"prompt:{PROMPT}", "value": 1}, {"op": "remove", "target": "prompts"}],
            "'prompts' and one of its prompts",
        ),
    ],
)
def test_a_change_list_that_contradicts_itself_is_refused(changes, message):
    with pytest.raises(ChangeRefusedError, match=message):
        check_changes(changes)


def test_changes_on_distinct_targets_make_one_variant():
    changes = check_changes(
        [
            {"op": "set", "target": "temperature", "value": 0.2},
            {"op": "remove", "target": f"skill:{SKILL}"},
            {"op": "pin", "target": f"prompt:{PROMPT}", "value": 2},
        ]
    )
    assert [change.target.key for change in changes] == ["temperature", f"skill:{SKILL}", f"prompt:{PROMPT}"]


@pytest.mark.parametrize("name", [REFERENCE_LABEL, " as configured ", "AS CONFIGURED", "  "])
def test_a_variant_never_takes_the_reference_label_or_no_name(name):
    with pytest.raises(ChangeRefusedError):
        check_name(name)


def test_a_name_is_trimmed():
    assert check_name("  Low temperature ") == "Low temperature"


def test_a_target_key_round_trips():
    for raw in ("temperature", "skills", f"skill:{SKILL}", f"prompt:{PROMPT}", *REMOVABLE):
        assert parse_target(raw).key == raw
