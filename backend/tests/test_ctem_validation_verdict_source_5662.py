# SPDX-License-Identifier: Apache-2.0
"""#5662: a validation gate whose verdict is read outside OpenAEV scoring keeps its recommendation.

Pinned without a database and without OpenAEV:
- ``payload.verdict_source`` other than ``openaev_score`` lists the failing collector and says where the
  results come from, with no write warning;
- the same gate without a verdict source keeps its recommendation too, and the filing agent is warned (#7190);
- the move lines an earlier build wrote are removed.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_ERROR = ["security_system_collector"]
_ASK: dict[str, Any] = {
    "question": "Run the re-test on the scenario's whole scope?",
    "context": "The verdict is read directly in the EDR about one hour after the last step.",
    "options": [
        {"key": "A", "label": "Launch on the whole scope", "effect": "Runs on the scenario's targets."},
        {"key": "B", "label": "Reject and clean up", "effect": "Deletes the scenario."},
        {"key": "C", "label": "Validate manually", "effect": "A person tests the threat outside this scenario."},
    ],
    "recommendation": "A",
}


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


def test_a_declared_edr_verdict_keeps_the_recommendation() -> None:
    payload = {"verdict_source": "edr_direct"}
    out = healthcheck.apply_errors(_ASK, _ERROR, payload=payload)
    full = _full(out)
    assert card_leads.HEALTHCHECK_LEAD in str(out["context"])
    assert out["recommendation"] == "A"
    assert card_leads.VERDICT_LEAD in full and "directly from the EDR" in full
    assert healthcheck.apply_errors(out, _ERROR, payload=payload) == out


def test_every_declared_source_outside_openaev_keeps_it() -> None:
    for source in ("edr_direct", "manual_check", "external", " EDR_DIRECT "):
        out = healthcheck.apply_errors(_ASK, _ERROR, payload={"verdict_source": source})
        assert out["recommendation"] == "A", source


def test_no_or_unknown_source_keeps_it_and_warns() -> None:
    for payload in (None, {}, {"verdict_source": "openaev_score"}, {"verdict_source": "guess"}):
        healthcheck.take_warnings()
        ask = {**_ASK, "context": "The re-test follows yesterday's fix."}
        out = healthcheck.apply_errors(ask, _ERROR, payload=payload)
        assert out["recommendation"] == "A"
        assert card_leads.VERDICT_LEAD not in _full(out)
        assert healthcheck.take_warnings() == [healthcheck.run_warning("A", _ERROR)]


def test_a_declared_source_needs_no_warning() -> None:
    healthcheck.take_warnings()
    healthcheck.apply_errors(_ASK, _ERROR, payload={"verdict_source": "edr_direct"})
    healthcheck.apply_errors(_ASK, None, payload={"verdict_source_by_option": {"A": "edr_direct"}})
    assert healthcheck.take_warnings() == []


def test_the_move_lines_of_an_earlier_build_are_removed() -> None:
    old = (
        "Recommendation moved by the platform: from A to C, because nothing says a run would be scored.\n"
        "Agent recommended A: Launch on the whole scope."
    )
    out = healthcheck.apply_errors({**_ASK, "context": f"{_ASK['context']}\n{old}"}, _ERROR)
    assert "Recommendation moved" not in _full(out)
    assert "Agent recommended" not in _full(out)
