"""The case risk header reads one scenario, the newest record's (#5436).

``ctem_cases_view.risk_of`` used to read ``before`` from the oldest record of the
currency and ``scenario_id`` from the newest, whatever their scenario: a case
re-priced on scenario B showed A's loss next to B's id, and ``loss_avoided``
subtracted figures of two scenarios. The header is now scoped to the newest
record's scenario; earlier scenarios stay in ``history`` and are named in
``superseded_scenarios``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _event(hours: int, record: dict[str, object]) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=uuid.uuid4(),
        actor="a",
        kind="risk",
        at=NOW + timedelta(hours=hours),
        to_value=str(record["stage"]),
        evidence=json.dumps(record),
    )


def _priced(scenario: str, before: float, after: float | None = None, **extra: object) -> dict[str, object]:
    record: dict[str, object] = {
        "stage": "priced",
        "scenario_id": scenario,
        "currency": "USD",
        "expected_loss_before": before,
        **extra,
    }
    if after is not None:
        record["expected_loss_after"] = after
    return record


def test_a_case_priced_on_a_second_scenario_reads_that_scenario_in_its_header() -> None:
    events = [
        _event(0, _priced("scn-a", 14_093.0, scenario_url="https://crq.example.test/a", plan_id="plan-a")),
        _event(48, _priced("scn-b", 15_583.0, 13_539.0)),
    ]
    risk = view_of.risk_of(events)
    assert risk is not None
    assert risk["scenario_id"] == "scn-b"
    assert risk["expected_loss_before"] == 15_583.0
    # A's link and plan never stand for B.
    assert risk["scenario_url"] is None and risk["plan_id"] is None
    assert [r["scenario_id"] for r in risk["history"]] == ["scn-a", "scn-b"]
    assert risk["superseded_scenarios"] == [{"scenario_id": "scn-a", "at": events[0].at.isoformat()}]


def test_loss_avoided_never_mixes_two_scenarios() -> None:
    events = [
        _event(0, _priced("scn-a", 14_093.0)),
        _event(1, {"stage": "planned", "scenario_id": "scn-a", "currency": "USD", "expected_loss_after": 9_000.0}),
        _event(2, {"stage": "repriced", "scenario_id": "scn-a", "currency": "USD", "expected_loss_after": 9_500.0}),
        _event(48, _priced("scn-b", 15_583.0)),
        _event(50, {"stage": "repriced", "scenario_id": "scn-b", "currency": "USD", "expected_loss_after": 13_539.0}),
    ]
    risk = view_of.risk_of(events)
    assert risk is not None
    assert risk["expected_loss_before"] == 15_583.0
    assert risk["expected_loss_after"] == 13_539.0
    assert risk["loss_avoided"] == 15_583.0 - 13_539.0
    # A's plan is not B's plan.
    assert risk["expected_loss_planned"] is None
    assert risk["repriced_at"] == events[-1].at.isoformat()


def test_a_newer_scenario_with_no_reprice_yet_has_no_after_and_no_avoided() -> None:
    events = [
        _event(0, _priced("scn-a", 14_093.0)),
        _event(2, {"stage": "repriced", "scenario_id": "scn-a", "currency": "USD", "expected_loss_after": 9_500.0}),
        _event(48, _priced("scn-b", 15_583.0)),
    ]
    risk = view_of.risk_of(events)
    assert risk is not None
    assert risk["expected_loss_after"] is None and risk["loss_avoided"] is None and risk["repriced_at"] is None


def test_a_single_scenario_case_names_no_superseded_scenario() -> None:
    events = [
        _event(0, _priced("scn-a", 1_000.0)),
        _event(1, {"stage": "repriced", "scenario_id": "scn-a", "currency": "USD", "expected_loss_after": 400.0}),
    ]
    risk = view_of.risk_of(events)
    assert risk is not None
    assert risk["superseded_scenarios"] == []
    assert risk["loss_avoided"] == 600.0


def test_a_record_in_another_currency_stays_out_and_never_decides_the_scenario() -> None:
    events = [
        _event(0, _priced("scn-a", 1_000.0)),
        _event(5, {**_priced("scn-b", 9.0), "currency": "EUR"}),
    ]
    risk = view_of.risk_of(events)
    assert risk is not None
    assert risk["scenario_id"] == "scn-a" and risk["expected_loss_before"] == 1_000.0
    assert risk["superseded_scenarios"] == []
    assert all(r["currency"] == "USD" for r in risk["history"])
