# SPDX-License-Identifier: Apache-2.0

"""#7270: the end date shown on an accept option is the date stored, and a passed one is never replaced by a default.

A remediation decision wrote its end date in the label alone: the answer stored today + 90 days. The option now
carries ``accepted_until`` from the tool to the card, its effect says it, and each channel stores it.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.decisions import gate_answer as answer
from app.services.ctem.decisions import remediation_decision as decision
from tests.test_ctem_case_tools import SUMMARY, _remediation_env, env  # noqa: F401 - fixture

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
CASE = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
KEY = f"ctem:remediation:{CASE}"
FAR = "2027-06-30"
PATCH = {"key": "A", "label": "Patch the gateway", "effect": "The patch is planned."}


def _day(until: datetime | None) -> date | None:
    return until.date() if until else None


def _accept(**fields: Any) -> dict[str, Any]:
    return {"key": "accept_risk", "label": "Accept the risk", "effect": "The case closes.", **fields}


# 1. The card carries and shows the date ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "stored", "shown"),
    [
        (FAR, FAR, f"accepted until {FAR}"),
        ("none", "none", "accepted with no end date"),
        (None, "2027-03-29", "accepted until 2027-03-29"),
    ],
)
def test_the_remediation_ask_carries_and_shows_the_end_date(given: str | None, stored: str, shown: str) -> None:
    raw = [PATCH, {"key": "accept_risk", "label": "Accept the risk", "accepted_until": given}]
    options = decision.with_accept_dates(decision.parse_options(raw), now=NOW)
    assert [o.accepted_until for o in options] == ["", stored]
    assert decision.option_effect(options[1], figures=False, currency="").startswith(shown)


def test_a_date_that_passed_or_is_on_another_option_is_refused_at_filing() -> None:
    passed = decision.parse_options([PATCH, {**_accept(), "accepted_until": "2026-12-28"}])
    with pytest.raises(decision.DecisionInputError, match="has passed"):
        decision.with_accept_dates(passed, now=NOW)
    with pytest.raises(decision.DecisionInputError, match="does not accept the risk"):
        decision.parse_options([{**PATCH, "accepted_until": FAR}, _accept()])
    with pytest.raises(decision.DecisionInputError, match="YYYY-MM-DD"):
        decision.parse_options([PATCH, {**_accept(), "accepted_until": "end of June"}])


@pytest.mark.parametrize("gate", ["remediation", "mobilize"])
def test_a_card_filed_by_hand_gets_the_default_and_says_it(gate: str) -> None:
    ask = {"question": "Q?", "options": [PATCH, _accept()]}
    dated = answer.with_accept_dates(f"ctem:{gate}:{CASE}", ask, now=NOW)
    assert dated["options"][0] == PATCH
    assert dated["options"][1]["accepted_until"] == "2027-03-29"
    assert "2027-03-29" in dated["options"][1]["effect"]
    # Written once: a second pass changes nothing.
    assert answer.with_accept_dates(f"ctem:{gate}:{CASE}", dated, now=NOW + timedelta(days=5)) == dated


def test_a_rewrite_keeps_the_date_the_card_showed_while_it_is_to_come() -> None:
    before = {"options": [_accept(accepted_until=FAR)]}
    ask = {"options": [PATCH, _accept()]}
    kept = answer.with_accept_dates(KEY, ask, now=NOW, before=before)
    assert kept["options"][1]["accepted_until"] == FAR
    later = datetime(2027, 7, 1, 12, 0, tzinfo=UTC)
    renewed = answer.with_accept_dates(KEY, ask, now=later, before=before)
    assert renewed["options"][1]["accepted_until"] == "2027-09-29"


def test_a_card_that_is_not_a_case_decision_is_left_alone() -> None:
    ask = {"options": [_accept()]}
    assert answer.with_accept_dates("dev:other", ask, now=NOW) is ask
    assert answer.with_accept_dates(f"ctem:accept-risk:{CASE}", ask, now=NOW) is ask


async def test_the_tool_files_the_date_as_data(
    env: SimpleNamespace,  # noqa: F811 - the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _remediation_env(monkeypatch, pin="person", threshold=0)
    until = (datetime.now(UTC) + timedelta(days=200)).date().isoformat()
    options = [
        {"key": "A", "label": "Disable HTTP/2", "not_priced_reason": "No figure yet", "irreversible": True},
        {"key": "accept_risk", "label": "Accept the risk", "accepted_until": until, "residual_risk": "high"},
    ]
    said = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=options,
        recommendation="A",
    )
    assert json.loads(said)["decided"] is False, said
    accept = created[0]["ask"]["options"][1]
    assert accept["accepted_until"] == until and accept["effect"].startswith(f"accepted until {until}")


# 2. The answer stores that date --------------------------------------------------------------------------------


@pytest.mark.parametrize("carried", [True, False])
def test_an_answer_with_no_date_stores_the_one_of_the_option(carried: bool) -> None:
    _, until = answer.option_acceptance(
        answer.REMEDIATION_GATE, _accept(accepted_until=FAR), text="ok", accepted_until=None, now=NOW, carried=carried
    )
    assert until == datetime(2027, 6, 30, 23, 59, 59, tzinfo=UTC)


def test_the_date_the_person_sends_wins_over_a_passed_one() -> None:
    picked = datetime(2027, 8, 1, 23, 59, 59, tzinfo=UTC)
    _, until = answer.option_acceptance(
        answer.REMEDIATION_GATE,
        _accept(accepted_until="2026-12-01"),
        text="Compensating rule",
        accepted_until=picked,
        now=NOW,
        carried=False,
    )
    assert until == picked


@pytest.mark.parametrize("carried", [True, False])
@pytest.mark.parametrize("gate", [answer.REMEDIATION_GATE, answer.ACCEPT_RISK_GATE, "ctem.mobilize"])
def test_a_passed_date_is_refused_never_replaced(gate: str, carried: bool) -> None:
    with pytest.raises(rules.CaseRuleError, match="2026-12-28, has passed"):
        answer.option_acceptance(
            gate, _accept(accepted_until="2026-12-28"), text="ok", accepted_until=None, now=NOW, carried=carried
        )


def _applied(option: dict[str, Any], said: dict[str, Any], answered_at: datetime) -> tuple[date | None, bool]:
    _, until, no_end = answer._applied_acceptance(
        answer.REMEDIATION_GATE, option, said, text="ok", answered_at=answered_at, now=NOW, proposed=None
    )
    return _day(until), no_end


def test_an_answer_applied_late_never_takes_a_default_for_a_date_it_had() -> None:
    long_ago = NOW - timedelta(days=120)
    for option, said in (
        (_accept(accepted_until="2026-12-01"), {}),
        (_accept(), {"accepted_until": "2026-12-01T23:59:59+00:00"}),
        (_accept(accepted_until=FAR), {"accepted_until": "2026-12-01T23:59:59+00:00"}),
    ):
        with pytest.raises(rules.CaseRuleError, match="2026-12-01, has passed"):
            _applied(option, said, long_ago)
    # An older card and answer with no date at all keep the default, counted from now once it passed.
    assert _applied(_accept(), {}, long_ago) == (date(2027, 3, 29), False)
    assert _applied(_accept(), {}, NOW - timedelta(days=10)) == (date(2027, 3, 19), False)
    # The answer's own date, then "no end date", then the option's.
    assert _applied(_accept(accepted_until=FAR), {"accepted_until": "2027-05-01T23:59:59+00:00"}, NOW) == (
        date(2027, 5, 1),
        False,
    )
    assert _applied(_accept(accepted_until=FAR), {"no_end_date": True}, NOW) == (None, True)
    assert _applied(_accept(accepted_until="none"), {}, NOW) == (None, True)
    assert _applied(_accept(accepted_until=FAR), {}, NOW) == (date(2027, 6, 30), False)
