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

"""#5025: a detected but not prevented gap is no_response, asks a coherent question and offers accept_unmet."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services.builtin_tools import ctem_cases
from tests.test_ctem_accepted_residual_4384 import _accept, _propose, filed, validated  # noqa: F401 (fixtures)
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)


async def test_a_detected_not_blocked_gap_is_no_response_with_three_options(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    # #6099: Done is offered only when a response action is drafted (an undrafted card drops it).
    answer = await _propose(
        validated, root_cause="no_response", missing=["prevention"], control="Defender block mode via Intune"
    )
    assert isinstance(answer, dict) and answer["recorded"] == "detection_gap"
    [item] = filed
    ask = item["ask"]
    assert ask["question"] == "Add a prevention or response action to the existing detection?"
    assert [o["key"] for o in ask["options"]] == ["done", "accept_unmet", "declined"]
    accept = next(o for o in ask["options"] if o["key"] == "accept_unmet")
    assert "prevention" in accept["effect"] and "no re-test" in accept["effect"]
    assert item["payload"]["root_cause"] == "no_response"


async def test_accept_unmet_may_be_the_recommendation(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    await _propose(validated, root_cause="no_response", missing=["prevention"], recommendation="accept_unmet")
    assert filed[0]["ask"]["recommendation"] == "accept_unmet"


async def test_answering_accept_unmet_silences_the_next_simulation(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    await _propose(validated, root_cause="no_response", missing=["prevention"])
    assert len(filed) == 1
    # The card answered accept_unmet is recorded with action accept (the Gate answered prompt says so).
    accepted = json.loads(await _accept(validated, missing=["prevention"]))
    assert accepted["recorded"] == "accepted_control"
    again = await _propose(validated, root_cause="no_response", missing=["prevention"], inject_id="inj-9")
    assert isinstance(again, dict)
    assert again["recorded"] == "accepted_residual" and again["decision_item_id"] is None
    assert len(filed) == 1


@pytest.mark.parametrize(
    ("cause", "question"),
    [
        # #7546: no rule is drafted and nobody here can deploy one, so the card asks whether it now exists.
        ("no_rule", "Is a detection rule now deployed for this gap?"),
        ("no_log", "Repair the missing log source?"),
    ],
)
async def test_detection_absent_causes_keep_their_questions(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
    cause: str,
    question: str,
) -> None:
    answer = await _propose(validated, root_cause=cause, missing=["prevention", "detection"])
    assert isinstance(answer, dict) and answer["recorded"] == "detection_gap"
    assert filed[0]["ask"]["question"] == question


async def test_a_broken_collector_gap_files_no_card(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    """#5659: a collector miss is a product defect, never a person's card."""
    refused = await _propose(validated, root_cause="broken_collector", missing=["prevention", "detection"])
    assert isinstance(refused, str) and "no_rule or no_log" in refused
    assert filed == []


async def test_a_gap_without_missing_controls_offers_no_accept_option(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    await _propose(validated)
    assert [o["key"] for o in filed[0]["ask"]["options"]] == ["done", "declined"]


async def test_no_response_with_a_failed_detection_is_refused(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    wrong = await _propose(validated, root_cause="no_response", missing=["detection"])
    assert isinstance(wrong, str) and "no_rule" in wrong and "Nothing was written" in wrong
    assert filed == [] and validated.written() == []


async def test_a_prevention_only_inject_missed_outright_may_be_no_rule(
    validated: SimpleNamespace,  # noqa: F811
    filed: list[dict[str, Any]],  # noqa: F811
) -> None:
    # missing lists only the failed expectations: an inject with no detection expectation that was
    # missed outright also reads missing [prevention], so a detection-absent cause stands.
    answer = await _propose(validated, root_cause="no_rule", missing=["prevention"])
    assert isinstance(answer, dict) and answer["recorded"] == "detection_gap"
    assert filed[0]["ask"]["question"] == "Is a detection rule now deployed for this gap?"


def test_the_desk_and_the_tool_know_no_response() -> None:
    assert "no_response" in desk.ROOT_CAUSES
    assert "no_response" in ctem_cases._GAP_ROOT_CAUSES
    assert ctem_cases.GAP_ACCEPT_UNMET == "accept_unmet"
