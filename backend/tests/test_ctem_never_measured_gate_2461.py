# SPDX-License-Identifier: Apache-2.0

"""A never_measured gate says what closes the case; the recommendation stays the agent's (#2461, #6474)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services import work_item
from app.services.ctem.core import card_leads
from app.services.ctem.scoping import control_signals
from app.services.ctem.validation import control_measurement as measurement
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.organization import profile as org_context

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"

# The gate of the issue: an unauthenticated OpenAEV scan recommended first, the structural option second.
_SCAN_FIRST = {
    "question": "How should web-01 be measured for the first time?",
    "context": "No version-reading scanner is connected for web-01.",
    "options": [
        {
            "key": "A",
            "label": "Run an OpenAEV vulnerability scan",
            "effect": "One-off unauthenticated scan; a clean result does not close the case.",
        },
        {
            "key": "B",
            "label": "Connect a vulnerability scanner",
            "effect": "Permanent version-reading scanning of web-01; its first result closes the case.",
        },
        {"key": "C", "label": "Hold", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _case(state: str = "never_measured") -> SimpleNamespace:
    if state == "never_measured":  # rolled up per group since #3202
        title = control_signals.first_measurement_title("Data theft", 1)
    else:
        title = control_signals.CONTROL_DECAY_TITLES[state].format(asset="web-01")
    return SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), trigger_path="control_decay", title=title)


@pytest.fixture
def _max_age(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _version(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(profile={"evidence_health": {"max_age_days": 10}})

    monkeypatch.setattr(org_context, "current_version", _version)


def test_the_title_tail_matches_the_platform_title_of_a_never_measured_case() -> None:
    assert measurement.is_never_measured(_case())
    assert not measurement.is_never_measured(_case("expired"))
    assert not measurement.is_never_measured(_case("attested_only"))
    other = SimpleNamespace(trigger_path="new_vulnerability", title=_case().title)
    assert not measurement.is_never_measured(other)


def test_the_rule_asks_each_option_for_its_closing_outcome() -> None:
    rule = ba.CTEM_CONTROL_MEASUREMENT_RULE
    assert f"'{measurement.CLOSES_WORDS}'" in rule and f"'{measurement.NOT_CLOSING_WORDS}'" in rule
    assert "a clean unauthenticated scan" in rule
    assert '"closes the case" or "does not close the case"' in _PERSONA.read_text(encoding="utf-8")


def test_the_card_line_says_what_closes_a_never_measured_case() -> None:
    line = measurement.never_measured_line(10)
    assert line.startswith(card_leads.MEASUREMENT_LEAD)
    assert "DETECTION or PREVENTION" in line and "CVE findings from a scan that reads versions" in line
    assert f"its pass {measurement.NOT_CLOSING_WORDS}" in line
    assert "expires after 10 days" in line
    assert len(line) < measurement._MAX_CONTEXT_CHARS


@pytest.mark.usefixtures("_max_age")
async def test_the_agent_recommendation_is_stored_unchanged_with_a_warning() -> None:
    case = _case()
    healthcheck.take_warnings()
    ask = await work_item._complete_case_ask(_Db(case), f"ctem:validation:{case.id}", _SCAN_FIRST)
    assert ask["context"].splitlines()[1] == measurement.never_measured_line(10)
    assert (ask["recommendation"], ask["options"]) == ("A", _SCAN_FIRST["options"])
    assert healthcheck.take_warnings() == [measurement.not_closing_warning(_SCAN_FIRST)]
    assert measurement.not_closing_warning(dict(_SCAN_FIRST, recommendation="B")) is None
    # Written once, and a second write of the same card keeps it.
    assert await work_item._complete_case_ask(_Db(case), f"ctem:validation:{case.id}", ask) == ask


@pytest.mark.usefixtures("_max_age")
async def test_an_expired_case_keeps_the_general_line_and_its_recommendation() -> None:
    case = _case("expired")
    ask = await work_item._complete_case_ask(_Db(case), f"ctem:validation:{case.id}", _SCAN_FIRST)
    assert ask["context"].splitlines()[1] == measurement.card_line(10)
    assert ask["recommendation"] == "A"
