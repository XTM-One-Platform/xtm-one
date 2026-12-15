# SPDX-License-Identifier: Apache-2.0
"""#5481: a caseless window close never starts a case loop run.

A finished OpenAEV simulation no case references raises ``ctem_case.validation_finished``
with ``case_id`` null (``ctem_validation_window.caseless_data``, #3620). That close is for the
CTEM readers (``object_type`` ``openaev_simulation``); the seeded "Case opened or reopened"
listeners of both case fleets require a ``case_id``, so it starts none of them, while a
per-case close still starts its case's run, ordered by ``case_id``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.agents.builtin_agents import (CTEM_CASE_ORDERING_KEY,
                                       CTEM_CASE_PRESENT_FILTER,
                                       CTEM_F1_CASE_ASSIGNMENT,
                                       CTEM_F2_CASE_ASSIGNMENT)
from app.services import ctem_openaev_events as aev
from app.services import ctem_validation_window as window_mod
from app.services import platform_events
from app.services.integration_event_filters import payload_filter_reason

CASE_LISTENERS = (CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT)
NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
WINDOW = {"simulation_id": "sim-9", "scenario_id": "s9", "assets": [{"id": "a1"}], "started_at": NOW.isoformat()}


def _caseless_close() -> dict[str, Any]:
    return {**window_mod.caseless_data(WINDOW), **window_mod.finish_data(WINDOW, NOW)}


def _heard(payload: dict[str, Any]) -> list[str]:
    return [
        a["agent_slug"] for a in CASE_LISTENERS if payload_filter_reason(payload, a["trigger_config"]["filter"]) is None
    ]


def test_every_case_listener_requires_a_case() -> None:
    for assignment in CASE_LISTENERS:
        config = assignment["trigger_config"]
        assert CTEM_CASE_PRESENT_FILTER in config["filter"]["all"]
        assert platform_events.trigger_config_error("platform_event", config) is None


@pytest.mark.parametrize("owner", [None, "ctem-loop", "ctem-vuln-prioritization"])
def test_a_caseless_close_starts_no_case_run(owner: str | None) -> None:
    payload = _caseless_close()
    assert payload["case_id"] is None
    if owner:
        payload["owner_fleet"] = owner
    assert _heard(payload) == []


@pytest.mark.parametrize(
    ("owner", "slug"),
    [
        (None, "ctem-threat-response-orchestrator"),
        ("ctem-loop", "ctem-threat-response-orchestrator"),
        ("ctem-vuln-prioritization", "ctem-vuln-prioritization-orchestrator"),
    ],
)
def test_a_case_close_still_starts_its_case_run_ordered_by_case(owner: str | None, slug: str) -> None:
    payload: dict[str, Any] = {
        "case_id": "c-1",
        "trigger_path": "relevant_threat",
        **window_mod.finish_data(WINDOW, NOW),
    }
    if owner:
        payload["owner_fleet"] = owner
    assert _heard(payload) == [slug]
    for assignment in CASE_LISTENERS:
        assert assignment["trigger_config"]["ordering_key"] == CTEM_CASE_ORDERING_KEY == "case_id"


async def test_the_caseless_close_is_still_raised_for_the_ctem_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_cases(db: Any, resource_id: str, scenario_id: str | None = None) -> list[Any]:
        return []

    async def kept(resource_id: str) -> dict[str, Any]:
        return dict(WINDOW)

    async def no_scenario(integration_id: Any, resource_id: str) -> str:
        return "s9"

    monkeypatch.setattr(aev, "matching_cases", no_cases)
    monkeypatch.setattr(aev, "read_window", kept)
    monkeypatch.setattr(aev, "simulation_scenario", no_scenario)
    delivery = {"_openaev_event": {"resource_type": "SIMULATION", "resource_id": "sim-9", "message": "done"}}
    [(name, data, eid)] = await aev.route(None, "simulation_finished", delivery, now=NOW)  # type: ignore[arg-type]
    assert name == aev.CASE_VALIDATION_FINISHED and eid == "ctem-window-sim-9-finished"
    # The CTEM readers decide on the simulation object, never on a case.
    assert data["case_id"] is None and data["object_type"] == window_mod.SIMULATION_OBJECT
    assert name in platform_events.VIEWER_CHECKED_EVENTS
    assert _heard(data) == []
