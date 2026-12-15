# SPDX-License-Identifier: Apache-2.0

"""#5564: the remediation options are priced when a figure is at hand; the Risk step is never a gate.

``decide_ctem_case_remediation`` accepts unpriced options. With OpenCRQ readable, a risk record
already on the case prices the recommended option; with none, the card says the Risk step was
skipped instead of implying OpenCRQ had no figure. OpenCRQ unreadable and an answered decision
are unchanged, and both seeded loop prompts say the Risk step may be skipped.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_cases_store as store
from app.services import ctem_remediation_decision as rd
from tests.test_ctem_case_tools import (SUMMARY,  # noqa: F401 - fixture
                                        _remediation_env, env)

_UNPRICED = [
    {"key": "A", "label": "Upgrade the browser", "not_priced_reason": "No OpenCRQ figure read for this case yet"},
    {"key": "B", "label": "Defer to the patch cycle", "not_priced_reason": "Expected loss unknown"},
]


def _risk_event(case_id: Any, record: dict[str, Any]) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case_id,
        actor="risk-quantifier",
        kind="risk",
        at=datetime.now(UTC),
        from_value=record["scenario_id"],
        to_value=record["stage"],
        evidence=json.dumps(record),
    )


async def _decide(env: SimpleNamespace, **extra: Any) -> dict[str, Any]:  # noqa: F811
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=_UNPRICED,
        recommendation="A",
        **extra,
    )
    assert not answer.startswith("Refused"), answer
    body: dict[str, Any] = json.loads(answer)
    return body


async def test_unpriced_options_are_accepted_and_the_card_says_the_risk_step_was_skipped(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None)
    body = await _decide(env)
    assert body["decided"] is False and body["decision_item_id"] == "item-1"
    effects = [o["effect"] for o in created[0]["ask"]["options"]]
    assert all(f"not priced: {rd.RISK_STEP_SKIPPED}" in e for e in effects), effects
    assert all("No OpenCRQ figure" not in e for e in effects)


async def test_a_risk_record_on_the_case_prices_the_recommended_option(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None)
    records: list[dict[str, Any]] = [
        {
            "stage": "priced",
            "scenario_id": "s-1",
            "currency": "USD",
            "expected_loss_before": 12000.0,
            "expected_loss_after": None,
            "sources": {"expected_loss_before": "scenario run"},
        },
        {
            "stage": "planned",
            "scenario_id": "s-1",
            "currency": "USD",
            "expected_loss_before": None,
            "expected_loss_after": 3000.0,
            "sources": {"expected_loss_after": "plan"},
        },
    ]

    async def _events(_db: object, case_ids: list[Any]) -> dict[Any, list[Any]]:
        return {cid: [_risk_event(cid, r) for r in records] for cid in case_ids}

    monkeypatch.setattr(store, "events_of", _events)
    await _decide(env)
    effects = {o["key"]: o["effect"] for o in created[0]["ask"]["options"]}
    assert "expected loss 12,000 USD before, 3,000 USD after" in effects["A"], effects
    assert rd.RISK_STEP_SKIPPED not in effects["A"]
    assert rd.RISK_STEP_SKIPPED not in effects["B"]


async def test_opencrq_unreadable_files_the_unpriced_decision_as_before(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="wait", threshold=None, opencrq=False)
    body = await _decide(env)
    assert body["figures_shown"] is False and body["decision_item_id"] == "item-1"
    effects = [o["effect"] for o in created[0]["ask"]["options"]]
    assert all(rd.RISK_STEP_SKIPPED not in e and "expected loss" not in e for e in effects), effects


async def test_an_answered_decision_is_unaffected(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _remediation_env(monkeypatch, pin="wait", threshold=None)
    body = await _decide(env, answered_by="user-1", answered_option="B")
    assert body == {"decided": True, "option": "B", "by": "user-1"}


def test_pricing_keeps_given_figures_and_another_currency() -> None:
    priced = rd.RemediationOption(key="A", label="Upgrade", cost=10.0)
    risk = {"currency": "EUR", "expected_loss_before": 5.0, "expected_loss_after": 1.0}
    kept = rd.price_from_case_risk([priced], "A", "", risk)
    assert kept.options == [priced] and not kept.priced_from_case
    bare = rd.RemediationOption(key="A", label="Upgrade")
    other = rd.price_from_case_risk([bare], "A", "USD", risk)
    assert other.options == [bare] and not other.priced_from_case and not other.risk_step_skipped


@pytest.mark.parametrize("name", ["CTEM_CASE_ASSIGNMENT_NAME", "CTEM_LOOP_REMINDER"])
def test_both_loop_prompts_price_when_a_figure_is_at_hand_and_never_gate(name: str) -> None:
    from app.agents import builtin_agents as ba

    (found,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == getattr(ba, name)]
    assert ba.CTEM_PRICE_OPTIONS_RULE in found["prompt"]
    rule = ba.CTEM_PRICE_OPTIONS_RULE
    assert "price the options when a figure is at hand; the Risk step may be skipped" in rule
    assert "never a precondition to filing the decision" in rule


def test_the_orchestrator_persona_makes_the_risk_step_optional() -> None:
    from pathlib import Path

    from app.agents import builtin_agents as ba

    persona = (
        Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    ).read_text()
    step = persona[persona.index("4. **Risk.**") : persona.index("5. **Mobilization.**")]
    assert "Price the options when a figure is at hand; the Risk step may be skipped" in step
    assert "never a precondition to filing the decision" in step
    assert not step.startswith("4. **Risk.** Delegate to the Risk Quantifier")
