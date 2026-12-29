# SPDX-License-Identifier: Apache-2.0

"""decide_ctem_case_remediation states its text limits and refuses every violation at once (#3609).

The rooms of an option's texts live in ``ctem_remediation_decision`` and the
effect line's room in ``decision_ask``: the tool schema reads them from there,
so an agent writes within them on the first call, and a call over several of
them is refused once, naming each field, its length and its limit.
"""

from __future__ import annotations

import pytest

from app.services.builtin_tools.ctem_cases import build_ctem_case_tools
from app.services.ctem.decisions import remediation_decision as rd
from app.services.decision_ask import MAX_EFFECT_CHARS


def _options_schema() -> dict[str, object]:
    definitions, _executor = build_ctem_case_tools(user_id="u", agent_id="a")
    (tool,) = [d for d in definitions if d.name == "decide_ctem_case_remediation"]
    return tool.input_schema["properties"]["options"]


def test_the_schema_states_every_room_from_the_rule() -> None:
    options = _options_schema()
    item = options["items"]["properties"]
    assert {name: item[name]["maxLength"] for name in rd.TEXT_LIMITS} == rd.TEXT_LIMITS
    assert item["residual_risk"]["maxLength"] == 160 and item["runbook"]["maxLength"] == 120
    assert item["label"]["maxLength"] == 120 and item["time_to_apply"]["maxLength"] == 60
    assert item["not_priced_reason"]["maxLength"] == 120
    assert options["maxItems"] == rd.MAX_OPTIONS
    assert item["preconditions"]["maxItems"] == rd.MAX_PRECONDITIONS
    assert item["preconditions"]["items"]["maxLength"] == rd.PRECONDITION_LIMIT
    assert item["sources"]["additionalProperties"]["maxLength"] == rd.SOURCE_LIMIT
    assert str(MAX_EFFECT_CHARS) in options["description"]


def _words(length: int) -> str:
    return "w" * length


def test_one_call_over_three_rooms_is_refused_once_naming_all_three() -> None:
    option = {
        "key": "A",
        "label": "Upgrade the library",
        "residual_risk": _words(170),
        "runbook": _words(130),
        "preapproved": True,
        "time_to_apply": _words(60),
        "not_priced_reason": _words(110),
    }
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.parse_options([option])
    message = str(refused.value)
    assert "option A residual_risk is 170 characters, the card holds 160" in message
    assert "option A runbook is 130 characters, the card holds 120" in message
    assert "option A effect is" in message and f"the card holds {MAX_EFFECT_CHARS}" in message
    assert message.startswith("3 texts are over their room")


def test_the_violations_of_every_option_are_listed() -> None:
    options = [
        {"key": "A", "label": "Patch", "time_to_apply": _words(61)},
        {"key": "B", "label": "Open a ticket", "preconditions": ["x" * (rd.PRECONDITION_LIMIT + 1)]},
        {"key": "C", "label": "Isolate", "sources": {"cost": "s" * (rd.SOURCE_LIMIT + 1)}, "cost": 1},
    ]
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.parse_options(options)
    message = str(refused.value)
    assert "option A time_to_apply is 61 characters, the card holds 60" in message
    assert f"option B precondition is {rd.PRECONDITION_LIMIT + 1} characters" in message
    assert f"option C sources.cost is {rd.SOURCE_LIMIT + 1} characters, at most {rd.SOURCE_LIMIT}" in message


def test_a_single_violation_keeps_its_own_wording() -> None:
    with pytest.raises(rd.DecisionInputError) as refused:
        rd.parse_options([{"key": "A", "label": "Patch", "runbook": _words(121)}])
    assert str(refused.value) == (
        "option A runbook is 121 characters, the card holds 120: write it shorter and put the detail in the case notes"
    )
