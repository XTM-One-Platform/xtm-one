# SPDX-License-Identifier: Apache-2.0
"""#6185 fix 6: a recommended option that waits for a repair says what the repair is, and whether it can work.

Regression fixture (sanitised) from a validation card under a failing security system collector check:
- a recommended option that runs only after a repair says what the repair is and who owns it;
- when the platform read (#6171) shows the repair cannot clear the check (the collector ran recently, the
  failing expectations sit on an inject the launch leaves out), the card and the write warning say so and the
  recommendation stays the agent's (#7190);
- the card is idempotent, and every line holds to the reader rules.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.providers.openaev import expectation_coverage as cov
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_COLLECTOR = ["security_system_collector"]
_PLATFORMS = [{"asset_id": "edr-1", "security_platform_type": "EDR", "security_platform_collectors": ["col-1"]}]


def _row(inject_id: str, title: str, *types: tuple[str, list[str]]) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_enabled": True,
        "inject_content": {
            "expectations": [
                {"expectation_type": t, "expectation_expected_security_platform_types": scope} for t, scope in types
            ]
        },
    }


_ROWS = [
    _row("i-1", "Mimikatz", ("PREVENTION", ["EDR"]), ("DETECTION", ["EDR"])),
    _row("i-2", "Registry run key", ("DETECTION", ["EDR"])),
    _row("i-3", "Nuclei CVE", ("DETECTION", ["XDR", "SIEM", "NDR"])),
]


def _coverage(last: datetime | None) -> healthcheck.ScenarioCoverage:
    collectors = [
        {
            "collector_id": "col-1",
            "collector_supported_expectation_types": [],
            "collector_last_execution": last.isoformat() if last else None,
        }
    ]
    return healthcheck.ScenarioCoverage(rows=_ROWS, tenant=cov.tenant_coverage(_PLATFORMS, collectors))


def _card() -> dict[str, Any]:
    return {
        "question": "Run the ransomware validation on the 5 Windows endpoints?",
        "context": "The ransomware case covers 5 Windows endpoints; 3 OpenAEV agents are offline.",
        "options": [
            {
                "key": "A",
                "label": "Repair the result collector, then run once",
                "effect": "Nothing runs now. The collector check is repaired, then the 12 steps run once.",
            },
            {
                "key": "B",
                "label": "Run the two endpoint steps",
                "effect": "Runs the Mimikatz and registry steps on host-1 and host-2.",
                "approved_inject_ids": ["i-1", "i-2"],
            },
            {"key": "C", "label": "Do not run", "effect": "Nothing runs; the case stays open."},
        ],
        "recommendation": "A",
    }


def _full(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask.get("context") or "")


def test_a_repair_first_recommendation_says_the_repair_and_its_owner() -> None:
    out = healthcheck.apply_errors(_card(), _COLLECTOR)
    assert out["recommendation"] == "A"
    context = str(out["context"])
    assert card_leads.REPAIR_LEAD in context
    assert "security system collector check passes in OpenAEV" in context
    assert "who repairs it: an OpenAEV administrator" in context
    assert healthcheck.apply_errors(out, _COLLECTOR) == out


def test_the_agent_check_names_the_endpoint_owners() -> None:
    line = healthcheck.repair_line("A", ["security_system_collector", "agent_or_executor"])
    assert "an OpenAEV administrator (the security tool connection)" in line
    assert "the endpoint owners (the OpenAEV agents back online)" in line


def test_a_repair_that_cannot_clear_the_check_stays_recommended_and_says_why() -> None:
    coverage = _coverage(datetime.now(UTC) - timedelta(minutes=5))
    assert healthcheck.repair_cannot_clear(_COLLECTOR, coverage)
    healthcheck.take_warnings()
    out = healthcheck.apply_errors(_card(), _COLLECTOR, coverage=coverage)
    assert out["recommendation"] == "A"
    context = str(out["context"])
    assert card_leads.UNREPAIRABLE_LEAD in context
    assert "option A waits for a collector repair" in context
    assert card_leads.REPAIR_LEAD not in _full(out)
    # The filing agent reads the same reason in its answer.
    (warning,) = healthcheck.take_warnings()
    assert healthcheck.repair_line("A", _COLLECTOR, coverage) in warning
    assert healthcheck.apply_errors(out, _COLLECTOR, coverage=coverage) == out


def test_unregistered_tool_types_make_the_repair_unable_to_clear_even_without_a_recent_run() -> None:
    assert healthcheck.repair_cannot_clear(_COLLECTOR, _coverage(None))


def test_a_repair_the_platform_cannot_judge_stays_recommended() -> None:
    # No coverage read, another failing check, or a collector that can answer once repaired: the agent's call stands.
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, None)
    assert not healthcheck.repair_cannot_clear(["agent_or_executor"], _coverage(None))
    rows = [_row("i-1", "Mimikatz", ("DETECTION", ["EDR"]))]
    tenant = cov.tenant_coverage(
        _PLATFORMS, [{"collector_id": "col-1", "collector_supported_expectation_types": ["LOGGING"]}]
    )
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, healthcheck.ScenarioCoverage(rows=rows, tenant=tenant))


def test_the_repair_lines_hold_to_the_reader_rules() -> None:
    lint = re.compile(
        r"\bthe agent(?:'s text| declared| wrote| recorded)\b|\bdeclares?\b|\bpayload\b|\b[a-z]+_[a-z_]+\b"
    )
    coverage = _coverage(datetime.now(UTC) - timedelta(minutes=5))
    for line in (
        healthcheck.repair_line("A", _COLLECTOR),
        healthcheck.repair_line("A", _COLLECTOR, coverage),
        healthcheck.repair_line("A", ["agent_or_executor"]),
    ):
        assert not lint.search(line), line
