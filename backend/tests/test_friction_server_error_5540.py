"""A tool error a product answered with an HTTP 5xx is harness, never platform_acceptable (#5540).

Reproduction: CTEM loop members disposed tool_error frictions of an OpenAEV 500
(``manage_openaev_expectation`` target results) and an OpenCTI 500 as
``platform_acceptable -> accepted``, so the product defect never reached the
fleet's gaps register.
"""

from __future__ import annotations

import asyncio

import pytest
from app.agents.builtin_agents import (BUILTIN_AGENTS,
                                       CTEM_FRICTION_CLASSIFICATION_RULE,
                                       CTEM_LOOP_GAPS_KEY,
                                       CTEM_SEED_GUARDRAILS)
from app.services import frictions
from tests.test_frictions import (AGENT, RUN, USER,  # noqa: F401 - fixtures
                                  published, store)

SERVER_500 = (
    "Error: OpenAEV server error (500) while trying to read expectation target results. "
    "OpenAEV answered: Internal Server Error."
)
NOT_FOUND = "Error: OpenCTI resource not found for read entity after delete."


def _record(evidence: str, kind: str = "tool_error") -> dict:
    scope = frictions.make_scope(AGENT, user_id=USER, run_id=RUN)
    friction, _ = asyncio.run(
        frictions.record_friction(scope, kind=kind, tool="manage_openaev_expectation", evidence=evidence)
    )
    return friction


def _dispose(friction: dict, friction_class: str, disposition: str, ref: str = "") -> dict:
    return asyncio.run(
        frictions.dispose_friction(
            friction["id"],
            agent_id=AGENT,
            user_id=USER,
            friction_class=friction_class,
            disposition=disposition,
            ref=ref,
        )
    )


@pytest.mark.parametrize(
    "evidence",
    [
        SERVER_500,
        "Error: OpenCTI returned HTTP 502 while trying to delete entity.",
        "Error: the module answered status 503: Service Unavailable",
        "Error: status_code: 504 gateway timeout",
    ],
)
def test_a_5xx_is_recognised(evidence: str) -> None:
    assert frictions.carries_server_error(evidence)


@pytest.mark.parametrize(
    "evidence",
    [NOT_FOUND, "Error: OpenAEV returned HTTP 404 while trying to read inject.", "took 500 ms", "5000 rows"],
)
def test_a_non_5xx_is_left_alone(evidence: str) -> None:
    assert not frictions.carries_server_error(evidence)


def test_a_500_tool_error_cannot_be_disposed_platform_acceptable(store):  # noqa: F811
    friction = _record(SERVER_500)
    with pytest.raises(ValueError, match="harness"):
        _dispose(friction, "platform_acceptable", "accepted")
    assert store.rows[0].disposition_kind is None


def test_a_500_tool_error_is_disposed_harness_to_the_gaps_register(store):  # noqa: F811
    friction = _record(SERVER_500)
    done = _dispose(friction, "harness", "shared_state", CTEM_LOOP_GAPS_KEY)
    assert done["class"] == "harness" and done["disposition"]["kind"] == "shared_state"


def test_a_not_found_read_back_after_a_delete_may_still_be_accepted(store):  # noqa: F811
    friction = _record(NOT_FOUND)
    done = _dispose(friction, "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"


def test_a_resume_mentioning_500_is_not_a_tool_error(store):  # noqa: F811
    friction = _record("resumed after a rollout, HTTP 500 on the old worker", kind="turn_resumed")
    done = _dispose(friction, "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"


def test_every_seeded_ctem_agent_carries_the_classification_rule() -> None:
    ctem = [a for a in BUILTIN_AGENTS if "ctem" in (a.get("tags") or [])]
    assert ctem
    assert CTEM_FRICTION_CLASSIFICATION_RULE in CTEM_SEED_GUARDRAILS
    for agent in ctem:
        assert CTEM_FRICTION_CLASSIFICATION_RULE in (agent.get("guardrails") or ""), agent["slug"]


def test_the_rule_names_harness_the_gaps_key_and_the_exceptions() -> None:
    rule = CTEM_FRICTION_CLASSIFICATION_RULE
    assert rule.startswith("\n- "), "one guardrail line of its own"
    assert "HTTP 5xx" in rule and "harness" in rule and CTEM_LOOP_GAPS_KEY in rule
    assert "never platform_acceptable" in rule
    assert "rollout or restart resume" in rule and "not-found" in rule
