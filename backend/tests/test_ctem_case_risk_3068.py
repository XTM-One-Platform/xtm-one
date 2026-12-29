"""A remediated case carries its expected loss before, planned, after and avoided (#3068).

``change_record.record_risk`` (the fleet's write of what risk quantification
read, in the currency it was read in, each figure sourced),
``ctem_cases_view.risk_for`` (before, planned, after and the loss avoided, to a
viewer who reads OpenCRQ only), and ``ctem_remediation_decision.figure_currency``
(the decision card keeps the figures' currency and compares with the profile's
threshold only through a stated reference rate, never a relabel).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import change_record
from app.services.ctem.core.scoring import STAGE_REMEDIATION
from app.services.ctem.decisions import remediation_decision as rd
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=UTC)
SCENARIO = "scenario-workstations-ransomware"
PRICED = {
    "stage": "priced",
    "scenario_id": SCENARIO,
    "currency": "usd",
    "expected_loss_before": 1_200_000,
    "sources": {"expected_loss_before": "scenario run of 29 Nov"},
}


class FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    def risk(self) -> list[CtemCaseEvent]:
        return [r for r in self.added if isinstance(r, CtemCaseEvent) and r.kind == "risk"]

    @property
    def db(self) -> Any:
        return cast(Any, self)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), title="Chrome and Edge below the fixed build")


def test_record_writes_one_risk_event_in_the_currency_read() -> None:
    db, case = FakeSession(), _case()
    change_record.record_risk(db.db, case, PRICED, actor="agent-1", now=NOW)
    (event,) = db.risk()
    assert (event.actor, event.to_value, event.from_value) == ("agent-1", "priced", SCENARIO)
    record = json.loads(event.evidence or "{}")
    assert record["currency"] == "USD"
    assert record["expected_loss_before"] == 1_200_000.0
    assert record["sources"] == {"expected_loss_before": "scenario run of 29 Nov"}
    assert audit.KIND_PHASE["risk"] == STAGE_REMEDIATION


@pytest.mark.parametrize(
    "risk",
    [
        {**PRICED, "stage": "guessed"},
        {**PRICED, "scenario_id": ""},
        {**PRICED, "currency": "dollars"},
        {**PRICED, "expected_loss_before": None},
        {**PRICED, "expected_loss_before": -1},
        {**PRICED, "expected_loss_before": True},
        {**PRICED, "sources": {}},
        "not a record",
    ],
)
def test_an_unsourced_or_malformed_figure_is_refused_and_nothing_written(risk: object) -> None:
    db, case = FakeSession(), _case()
    with pytest.raises(rules.CaseRuleError):
        change_record.record_risk(db.db, case, cast(Any, risk), now=NOW)
    assert db.risk() == []


def _event(at: datetime, record: dict[str, object]) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=uuid.uuid4(),
        actor="a",
        kind="risk",
        at=at,
        to_value=str(record["stage"]),
        evidence=json.dumps(record),
    )


def _loop_events() -> list[CtemCaseEvent]:
    priced = {"stage": "priced", "scenario_id": SCENARIO, "currency": "USD", "expected_loss_before": 1_200_000.0}
    planned = {
        "stage": "planned",
        "scenario_id": SCENARIO,
        "currency": "USD",
        "plan_id": "plan-1",
        "expected_loss_before": 1_200_000.0,
        "expected_loss_after": 300_000.0,
    }
    repriced = {
        "stage": "repriced",
        "scenario_id": SCENARIO,
        "currency": "USD",
        "scenario_url": "https://crq.example.test/scenarios/1",
        "expected_loss_after": 320_000.0,
    }
    stray = {"stage": "repriced", "scenario_id": SCENARIO, "currency": "EUR", "expected_loss_after": 1.0}
    return [
        _event(NOW + timedelta(hours=2), repriced),
        _event(NOW, priced),
        _event(NOW + timedelta(hours=3), stray),
        _event(NOW + timedelta(hours=1), planned),
    ]


def test_view_serves_before_planned_after_and_loss_avoided_in_one_currency() -> None:
    risk = view_of.risk_for(_loop_events(), view_of.ViewerView(opencrq=True))
    assert risk is not None and risk["restricted"] is False
    assert risk["currency"] == "USD"
    assert risk["expected_loss_before"] == 1_200_000.0
    assert risk["expected_loss_planned"] == 300_000.0
    assert risk["expected_loss_after"] == 320_000.0
    assert risk["loss_avoided"] == 880_000.0
    assert risk["plan_id"] == "plan-1"
    assert risk["scenario_url"] == "https://crq.example.test/scenarios/1"
    # The record in another currency is never mixed in.
    assert all(r["currency"] == "USD" for r in risk["history"])


def test_no_loss_avoided_before_the_reprice() -> None:
    events = [e for e in _loop_events() if e.to_value != "repriced"]
    risk = view_of.risk_for(events, view_of.ViewerView(opencrq=True))
    assert risk is not None
    assert risk["expected_loss_after"] is None and risk["loss_avoided"] is None


def test_a_viewer_without_opencrq_reads_no_figure() -> None:
    assert view_of.risk_for(_loop_events(), view_of.ViewerView(opencrq=False)) == {"restricted": True}
    assert view_of.risk_for([], view_of.ViewerView(opencrq=True)) is None


RATE = SimpleNamespace(rate=0.92, as_of=date(2026, 11, 28), source="ECB reference rate")


def test_figures_keep_their_currency_and_convert_only_with_a_stated_rate() -> None:
    money = rd.figure_currency("usd", "EUR", RATE)
    assert (money.code, money.rate) == ("USD", 0.92)
    assert "1 USD = 0.92 EUR" in money.line and "ECB reference rate" in money.line


def test_no_reference_rate_makes_the_threshold_comparison_unknown() -> None:
    money = rd.figure_currency("USD", "EUR", None)
    assert money.code == "USD" and money.rate is None
    options = rd.parse_options(
        [
            {
                "key": "A",
                "label": "Upgrade the browsers",
                "expected_loss_before": 10,
                "expected_loss_after": 1,
                "sources": {"expected_loss_before": "what-if", "expected_loss_after": "what-if"},
            }
        ]
    )
    decision = rd.decide(
        options, "A", gate_waits=False, gate_by="level low", approval_threshold=1_000, threshold_rate=money.rate
    )
    assert decision.waits and "unknown" in decision.reason


def test_the_threshold_compares_the_converted_figure() -> None:
    options = rd.parse_options(
        [
            {
                "key": "A",
                "label": "Upgrade the browsers",
                "expected_loss_before": 1_000,
                "expected_loss_after": 100,
                "sources": {"expected_loss_before": "what-if", "expected_loss_after": "what-if"},
            }
        ]
    )
    # 1,000 USD is 920 EUR: under a 950 EUR threshold, decided by policy.
    decision = rd.decide(
        options, "A", gate_waits=False, gate_by="level low", approval_threshold=950, threshold_rate=0.92
    )
    assert not decision.waits


def test_same_or_no_currency_is_as_before() -> None:
    assert rd.figure_currency("", "EUR") == rd.FigureCurrency(code="EUR")
    assert rd.figure_currency("eur", "EUR") == rd.FigureCurrency(code="EUR")
    with pytest.raises(rd.DecisionInputError):
        rd.figure_currency("dollars", "EUR")


def test_the_card_states_the_rate_and_the_figure_currency() -> None:
    options = rd.parse_options(
        [
            {
                "key": "A",
                "label": "Upgrade the browsers",
                "expected_loss_before": 1_000,
                "expected_loss_after": 100,
                "sources": {"expected_loss_before": "what-if", "expected_loss_after": "what-if"},
            },
            {"key": "B", "label": "Open a ticket instead"},
        ]
    )
    money = rd.figure_currency("USD", "EUR", RATE)
    ask = rd.decision_ask(
        "Chrome", options, "A", figures=True, reason="the gate waits", currency=money.code, rate_line=money.line
    )
    assert "USD" in ask["options"][0]["effect"] and "EUR" not in ask["options"][0]["effect"]
    assert "1 USD = 0.92 EUR" in ask["context"]
    hidden = rd.decision_ask(
        "Chrome", options, "A", figures=False, reason="the gate waits", currency=money.code, rate_line=money.line
    )
    assert "0.92" not in hidden["context"]
