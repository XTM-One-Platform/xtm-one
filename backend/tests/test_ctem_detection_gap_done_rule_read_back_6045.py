# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#6045: a Done on a rule gap is recorded, and its re-test filed, only with the rule read back in the EDR."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_detection_gap_dedupe_4380 import items, validated  # noqa: F401 (fixtures)

TECHNIQUE = "T1110.003"


async def _propose(case_env: SimpleNamespace, root_cause: str, **kw: Any) -> None:
    await case_env.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id="exercise-1",
        decision_key=f"{desk.REMEDIATION_PREFIX}inj-a:host-1",
        inject_id="inj-a",
        asset_id="host-1",
        technique=TECHNIQUE,
        root_cause=root_cause,
        **kw,
    )


async def _answer(case_env: SimpleNamespace, outcome: str, root_cause: str, **kw: Any) -> str:
    return await case_env.call(
        "record_ctem_case_detection_gap",
        action="answer",
        case_id=str(case_env.case.id),
        inject_id="inj-a",
        asset_id="host-1",
        technique=TECHNIQUE,
        root_cause=root_cause,
        outcome=outcome,
        **kw,
    )


def _answers(case_env: SimpleNamespace) -> list[CtemCaseEvent]:
    return [
        r for r in case_env.db.added if isinstance(r, CtemCaseEvent) and str(r.to_value or "").startswith("answered:")
    ]


async def test_a_no_rule_done_without_the_rule_read_back_is_refused_and_writes_nothing(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_rule")
    refused = await _answer(case_env, "done", "no_rule")
    assert "read the new or changed rule back in the EDR" in refused
    assert "Nothing was written" in refused and "no re-test is filed" in refused
    # A rule id alone, with nothing read, is not a read-back either.
    assert "Nothing was written" in await _answer(case_env, "done", "no_rule", rule_id="rule-9")
    assert _answers(case_env) == []
    case = json.loads(await case_env.call("get_ctem_case", case_id=str(case_env.case.id)))
    [gap] = case["detection_gaps"]
    assert gap["answer"] is None


async def test_a_no_rule_done_with_the_rule_read_back_is_recorded_with_the_rule(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_rule")
    answered = json.loads(
        await _answer(
            case_env,
            "done",
            "no_rule",
            rule_id="rule-42",
            evidence="Defender custom rule rule-42 read back: enabled, sliding window query as approved.",
        )
    )
    assert answered["gap"]["answer"]["outcome"] == "done"
    [event] = _answers(case_env)
    assert json.loads(event.evidence)["rule_id"] == "rule-42"
    assert "enabled" in json.loads(event.evidence)["rule_read_back"]


async def test_a_matching_defect_done_needs_the_changed_rule_read_back(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    case_env.db.added.append(
        CtemCaseEvent(
            case_id=case_env.case.id,
            actor="desk",
            kind="detection_gap",
            from_value=f"host-1:{TECHNIQUE}:matching_defect",
            to_value="matching_defect",
            evidence=json.dumps({"technique": TECHNIQUE, "inject_id": "inj-a", "asset_id": "host-1"}),
        )
    )
    # A matching_defect proposal is a product defect event; a gap of that cause (#5659 legacy) is
    # seeded by hand, as a case recorded before it, so the answer path meets it.
    refused = await _answer(case_env, "done", "matching_defect")
    assert "Nothing was written" in refused and "(matching_defect)" in refused
    assert _answers(case_env) == []
    landed = json.loads(
        await _answer(
            case_env,
            "done",
            "matching_defect",
            rule_id="rule-7",
            evidence="rule-7 read back: enabled, alert title now carries the process name as approved.",
        )
    )
    assert landed["gap"]["answer"]["outcome"] == "done"
    assert json.loads(_answers(case_env)[0].evidence)["rule_id"] == "rule-7"


async def test_the_guard_covers_only_applied_answers_on_rule_gaps(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_log")
    # A no_log gap is fixed by a log source, never a rule: Done is recorded as before.
    landed = json.loads(await _answer(case_env, "done", "no_log"))
    assert landed["gap"]["answer"]["outcome"] == "done"


async def test_a_declined_rule_gap_needs_no_read_back(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_rule")
    landed = json.loads(await _answer(case_env, "declined", "no_rule"))
    assert landed["gap"]["answer"]["outcome"] == "declined"


def test_the_gate_answered_prompt_reads_the_rule_back_before_the_retest() -> None:
    answered = next(a for a in desk.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Gate answered")
    prompt = answered["prompt"]
    assert "#6045" in prompt and "read the new or changed rule back in the EDR" in prompt
    assert prompt.index("#6045") < prompt.index("Answered done (and recorded)")
