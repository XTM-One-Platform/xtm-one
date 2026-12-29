# SPDX-License-Identifier: Apache-2.0
"""#6209: golden test of the lab validation card under a failing security system collector check.

Reproduces the decision-card lab card (sanitised): the agent recommends the full-scope run A; B is bounded to two
hosts and declares ``verdict_source_by_option {"B": "edr_direct"}``; C repairs the collector first; D completes the
scenario and E validates manually (both run nothing and leave the failing collector in place).

The recommendation stays A (#7190): the card shows the check, the filing agent is warned, and the verdict line
reads plainly.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_COLLECTOR = ["security_system_collector"]
_PAYLOAD = {"verdict_source_by_option": {"B": "edr_direct"}}


def _card() -> dict[str, Any]:
    return {
        "question": "Run the FortiOS SSL VPN emulation on the edge firewalls to prove the exposure is closed?",
        "context": (
            "The FortiOS SSL VPN flaw was patched on the two edge firewalls yesterday, and this run confirms the fix "
            "holds before the case closes."
        ),
        "options": [
            {
                "key": "A",
                "label": "Run the full scenario on every target",
                "effect": "Plays the 3 playable techniques on the whole scenario target list now.",
            },
            {
                "key": "B",
                "label": "Run on the two edge firewalls and read the EDR",
                "effect": (
                    "Plays the scenario on fw-paris-01 and fw-lyon-01 only; verdicts are read directly in the EDR "
                    "by the SOC team."
                ),
            },
            {
                "key": "C",
                "label": "Repair the collector, then run once",
                "effect": (
                    "Nothing runs now. An OpenAEV administrator reconnects the security tool collector, then the "
                    "scenario runs once."
                ),
            },
            {
                "key": "D",
                "label": "Complete the scenario, then validate",
                "effect": (
                    "The OpenAEV Payload Creator builds payloads for exactly the techniques that have none; a new "
                    "validation gate follows with the completed scenario."
                ),
            },
            {
                "key": "E",
                "label": "Validate manually",
                "effect": "A person tests the threat outside this scenario and records the result on the case.",
            },
        ],
        "recommendation": "A",
    }


def _full(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask.get("context") or "")


def test_the_lab_card_keeps_the_agent_recommendation_and_shows_the_check() -> None:
    for payload in (_PAYLOAD, None):
        healthcheck.take_warnings()
        out = healthcheck.apply_errors(_card(), _COLLECTOR, payload=payload)
        assert out["recommendation"] == "A"
        assert card_leads.HEALTHCHECK_LEAD in str(out["context"])
        assert healthcheck.run_warning("A", _COLLECTOR) in healthcheck.take_warnings()
        assert healthcheck.apply_errors(out, _COLLECTOR, payload=payload) == out


def test_the_verdict_source_line_reads_plainly() -> None:
    out = healthcheck.apply_errors(_card(), _COLLECTOR, payload=_PAYLOAD)
    line = (
        "Results read outside OpenAEV: option B takes its results directly from the EDR, "
        "so they do not depend on this check."
    )
    assert healthcheck.option_verdict_line("B", "edr_direct") == line
    assert line in str(out["context"])
    assert "read through a direct read" not in _full(out)


def test_a_declared_source_on_the_chosen_option_needs_no_warning() -> None:
    healthcheck.take_warnings()
    out = healthcheck.apply_errors({**_card(), "recommendation": "B"}, _COLLECTOR, payload=_PAYLOAD)
    assert out["recommendation"] == "B"
    assert healthcheck.take_warnings() == []
