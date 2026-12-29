# SPDX-License-Identifier: Apache-2.0

"""A control_decay case is measured only by a test OpenCRQ can book, recurring below the re-test delay (#2369)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services import work_item
from app.services.ctem.core import card_leads
from app.services.ctem.validation import control_measurement as measurement
from app.services.organization import profile as org_context

_PERSONA = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
_ASK = {
    "question": "Launch the validation scenario on web-01?",
    "context": "Reconciliation found no EDR source.",
    "options": [{"key": "A", "label": "Launch"}, {"key": "B", "label": "Hold"}],
    "recommendation": "A",
}


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def _rule_section() -> tuple[str, str]:
    section = _section(_PERSONA.read_text(encoding="utf-8"), "## A control_decay case: reconcile the controls first")
    return section, _section(section, "### What measures a control in OpenCRQ")


def test_the_rule_says_what_measures_a_control_and_leaves_the_route_to_the_agent() -> None:
    _section_text, persona = _rule_section()
    rule = ba.CTEM_CONTROL_MEASUREMENT_RULE
    assert rule in ba.CTEM_CONTROL_DECAY_RECONCILE
    assert ba.CTEM_CONTROL_DECAY_RECONCILE in ba.CTEM_F1_CASE_ASSIGNMENT["prompt"]
    for text in (persona, rule):
        for words in (
            "DETECTION or PREVENTION expectation result on a technique it covers",
            "a recorded organization decision on the route wins",
            "permanent or one-off",
            "no measuring source connected",
            "ctem-proof-know-how",
        ):
            assert words in text, words
    # The routes by asset type, vendors included, are know-how, not a rule.
    skill = (_PERSONA.parent.parent / "skill_content" / "ctem-proof-know-how.md").read_text(encoding="utf-8")
    for vendor in ("Aikido", "Wiz", "Zscaler"):
        assert vendor in skill and vendor not in rule and vendor not in persona


@pytest.mark.parametrize("days", [1, 2, 7, 8, 30, 45, 3650])
def test_the_recurrence_period_is_always_below_the_re_test_delay(days: int) -> None:
    period = measurement.recurrence(days)
    assert period["period_hours"] < days * 24
    assert len(period["cron"].split()) == 5


def test_the_card_line_says_permanent_or_one_off_and_what_opencrq_updates() -> None:
    line = measurement.card_line(30)
    assert line.startswith(card_leads.MEASUREMENT_LEAD)
    # The re-run period belongs to the recurring option only, never to a one-off.
    assert "recurring OpenAEV scenario repeating weekly" in line
    assert "a one-off test counts once and its evidence expires after 30 days" in line
    assert "technique test result" in line and "CVE findings" in line and "DETECTION or PREVENTION" in line
    assert "a port-only scan with no expectation and no CVE output updates nothing" in line
    # It never contradicts the persona: no fixed scenario-only recipe.
    assert "only injects with" not in line


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _case(path: str = "control_decay") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), trigger_path=path, remediation_kind="restore_control"
    )


@pytest.fixture
def _max_age(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _version(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(profile={"evidence_health": {"max_age_days": 10}})

    monkeypatch.setattr(org_context, "current_version", _version)


@pytest.mark.usefixtures("_max_age")
async def test_the_platform_completes_the_validation_card_of_a_control_decay_case() -> None:
    case = _case()
    ask = await work_item._complete_case_ask(_Db(case), f"ctem:validation:{case.id}", _ASK)
    lines = ask["context"].splitlines()
    assert lines[1] == measurement.card_line(10)
    assert "expires after 10 days" in lines[1] and "repeating weekly" in lines[1]
    assert lines[0] == _ASK["context"]
    # Written once: a second completion keeps the card as is.
    assert await work_item._complete_case_ask(_Db(case), f"ctem:validation:{case.id}", ask) == ask


@pytest.mark.usefixtures("_max_age")
async def test_other_cases_and_other_keys_keep_their_card() -> None:
    other = _case("new_vulnerability")
    assert await work_item._complete_case_ask(_Db(other), f"ctem:validation:{other.id}", _ASK) == _ASK
    decay = _case()
    assert await work_item._complete_case_ask(_Db(decay), f"ctem:review:{decay.id}", _ASK) == _ASK
    assert await work_item._complete_case_ask(_Db(decay), "ctem:validation:not-a-uuid", _ASK) == _ASK


async def test_an_unreadable_profile_leaves_the_card_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fails(_db: Any, _org: Any) -> Any:
        raise RuntimeError("database down")

    monkeypatch.setattr(org_context, "current_version", _fails)
    case = _case()
    assert await measurement.complete_gate_ask(_Db(case), f"ctem:validation:{case.id}", _ASK) == _ASK  # type: ignore[arg-type]
