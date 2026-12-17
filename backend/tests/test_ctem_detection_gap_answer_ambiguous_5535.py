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

"""#5535: an answer that matches several detection gaps is refused, never written on one of them."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from app.agents import openaev_detection_desk as desk
from app.models.ctem_case import CtemCaseEvent
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_detection_gap_dedupe_4380 import items, validated  # noqa: F401 (fixtures)

TECHNIQUE = "T1555.003"


async def _propose(case_env: SimpleNamespace, root_cause: str) -> None:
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
    )


async def _answer(case_env: SimpleNamespace, outcome: str, **kw: Any) -> str:
    return await case_env.call(
        "record_ctem_case_detection_gap",
        action="answer",
        case_id=str(case_env.case.id),
        inject_id="inj-a",
        asset_id="host-1",
        outcome=outcome,
        **kw,
    )


def _answers(case_env: SimpleNamespace) -> list[tuple[str, str]]:
    return [
        (str(r.from_value), str(r.to_value))
        for r in case_env.db.added
        if isinstance(r, CtemCaseEvent) and str(r.to_value or "").startswith("answered:")
    ]


async def test_an_answer_without_root_cause_on_two_gaps_is_refused_with_the_candidates(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_response")
    await _propose(case_env, "no_log")
    declined = json.loads(await _answer(case_env, "declined", technique=TECHNIQUE, root_cause="no_response"))
    assert declined["gap"]["key"] == "host-1:T1555.003:no_response"
    before = _answers(case_env)
    assert before == [("host-1:T1555.003:no_response", "answered:declined")]

    refused = await _answer(case_env, "accept_unmet")
    assert "matches 2 detection gaps" in refused and "Nothing was written" in refused
    assert "host-1:T1555.003:no_response" in refused and "host-1:T1555.003:no_log" in refused
    assert "answered declined" in refused and "unanswered" in refused
    # The technique alone does not tell them apart either.
    assert "matches 2" in await _answer(case_env, "accept_unmet", technique=TECHNIQUE)
    assert _answers(case_env) == before

    landed = json.loads(await _answer(case_env, "accept_unmet", technique=TECHNIQUE, root_cause="no_log"))
    assert landed["gap"]["key"] == "host-1:T1555.003:no_log"
    assert landed["gap"]["answer"]["outcome"] == "accept_unmet"
    assert _answers(case_env) == [*before, ("host-1:T1555.003:no_log", "answered:accept_unmet")]


async def test_the_same_outcome_on_an_answered_gap_is_refused(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_response")
    json.loads(await _answer(case_env, "declined"))
    before = _answers(case_env)
    again = await _answer(case_env, "declined", technique=TECHNIQUE, root_cause="no_response")
    assert "already answered declined" in again and "nothing was written" in again
    assert _answers(case_env) == before


async def test_a_single_gap_is_answered_by_its_inject_as_before(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
) -> None:
    case_env = validated
    await _propose(case_env, "no_rule")
    # #6045: a Done on a no_rule gap names the rule read back in the EDR.
    answered = json.loads(
        await _answer(case_env, "done", rule_id="rule-1", evidence="rule-1 read back: enabled, query as approved.")
    )
    assert answered["gap"]["key"] == "host-1:T1555.003:no_rule" and answered["gap"]["answer"]["outcome"] == "done"
