# SPDX-License-Identifier: Apache-2.0

"""The AttackIQ paths used in more than one place: the agent tools, the CTEM read and the re-test (#6849)."""

from __future__ import annotations

ASSESSMENTS = "/v1/assessments"
RESULTS = "/v1/results"
TESTS = "/v1/tests"


def assessment(assessment_id: object) -> str:
    return f"{ASSESSMENTS}/{assessment_id}"


def running(assessment_id: object) -> str:
    return f"{assessment(assessment_id)}/is_on_demand_running"


def runs(assessment_id: object) -> str:
    return f"/v1/public/assessment/{assessment_id}/runs"


def launch(assessment_id: object) -> str:
    return f"{assessment(assessment_id)}/run_all"


def test(test_id: object) -> str:
    return f"{TESTS}/{test_id}"
