# SPDX-License-Identifier: Apache-2.0
"""#6171: a collector error is judged against the injects a launch plays, and names what is uncovered.

Pinned without a database and without OpenAEV:
- the tenant coverage mirrors OpenAEV's rule (declared types, else DETECTION/PREVENTION; platform scope);
- an option bounded to injects whose expectations a collector answers keeps its effect, and a card whose
  running options are all so bounded carries no error line;
- an option bounded to an inject with an uncovered expectation, or an unbounded one, is still led by the
  unscored sentence, and the line names the expectation types, the injects and the registered platforms;
- a recent collector run is said; without coverage the card is the #6091 one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.providers.openaev import expectation_coverage as cov
from app.services.ctem.core import card_leads
from app.services.ctem.validation import validation_healthcheck as healthcheck

_COLLECTOR = ["security_system_collector"]


def _row(inject_id: str, title: str, *types: tuple[str, list[str]], enabled: bool = True) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_enabled": enabled,
        "inject_content": {
            "expectations": [
                {"expectation_type": t, "expectation_expected_security_platform_types": scope} for t, scope in types
            ]
        },
    }


#: An EDR managed by a collector that declared no type (legacy: DETECTION and PREVENTION).
_PLATFORMS = [{"asset_id": "edr-1", "security_platform_type": "EDR", "security_platform_collectors": ["col-1"]}]


def _collectors(last: datetime | None = None) -> list[dict[str, Any]]:
    return [
        {
            "collector_id": "col-1",
            "collector_supported_expectation_types": [],
            "collector_last_execution": last.isoformat() if last else None,
        }
    ]


#: Two enabled injects the launch plays (answered on the EDR) and the Nuclei inject (XDR/SIEM/NDR, LOGGING).
_ROWS = [
    _row("i-1", "Mimikatz", ("PREVENTION", ["EDR"]), ("DETECTION", ["EDR"])),
    _row("i-2", "Registry run key", ("DETECTION", [])),
    _row("i-3", "Nuclei CVE", ("DETECTION", ["XDR", "SIEM", "NDR"]), ("LOGGING", [])),
]


def _coverage(last: datetime | None = None) -> healthcheck.ScenarioCoverage:
    return healthcheck.ScenarioCoverage(rows=_ROWS, tenant=cov.tenant_coverage(_PLATFORMS, _collectors(last)))


def _ask(ids: list[str] | None) -> dict[str, Any]:
    option: dict[str, Any] = {"key": "A", "label": "Run the two steps", "effect": "Shows whether the EDR blocks."}
    if ids is not None:
        option["approved_inject_ids"] = ids
    return {
        "question": "Run the targeted validation?",
        "context": "The case has one affected laptop.",
        "options": [option, {"key": "B", "label": "Do not run", "effect": "Nothing runs."}],
        "recommendation": "A",
    }


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o.get("effect")) for o in ask["options"] if o.get("key") == key)


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask["context"])


def test_tenant_coverage_mirrors_openaev() -> None:
    tenant = cov.tenant_coverage(_PLATFORMS, _collectors())
    assert tenant.registered == {"EDR"}
    assert tenant.covers("DETECTION", ["EDR"]) and tenant.covers("PREVENTION", [])
    assert not tenant.covers("DETECTION", ["XDR", "SIEM"])
    assert not tenant.covers("LOGGING", [])
    declared = cov.tenant_coverage(
        _PLATFORMS, [{"collector_id": "col-1", "collector_supported_expectation_types": ["LOGGING"]}]
    )
    assert declared.covers("LOGGING", []) and not declared.covers("DETECTION", [])


def test_a_collector_without_declared_types_answers_every_type() -> None:
    # GET /api/collectors (OpenAEV CollectorOutput) does not return the declared types: unknown decides nothing.
    tenant = cov.tenant_coverage(_PLATFORMS, [{"collector_id": "col-1", "collector_name": "EDR collector"}])
    assert tenant.covers("LOGGING", []) and tenant.covers("LOGGING", ["EDR"])
    assert tenant.covers("DETECTION", ["EDR"]) and not tenant.covers("DETECTION", ["SIEM"])
    kept, left_out = cov.logging_unanswered([{"expectation_type": "LOGGING"}], tenant)
    assert kept == [{"expectation_type": "LOGGING"}] and left_out == []


def test_uncovered_skips_a_disabled_inject_and_names_each_type_once() -> None:
    tenant = cov.tenant_coverage(_PLATFORMS, _collectors())
    found = cov.uncovered_expectations(_ROWS, tenant)
    assert [(u.inject_title, u.expectation_type) for u in found] == [
        ("Nuclei CVE", "DETECTION"),
        ("Nuclei CVE", "LOGGING"),
    ]
    disabled = [_ROWS[0], {**_ROWS[2], "inject_enabled": False}]
    assert cov.uncovered_expectations(disabled, tenant) == []


def test_a_launch_bounded_to_covered_injects_has_no_error_lead() -> None:
    out = healthcheck.apply_errors(_ask(["i-1", "i-2"]), _COLLECTOR, coverage=_coverage())
    assert _effect(out, "A") == "Shows whether the EDR blocks."
    assert card_leads.HEALTHCHECK_LEAD not in _context(out)
    assert "Results unscored:" not in _effect(out, "A")


def test_a_launch_that_plays_the_uncovered_inject_is_led_and_named() -> None:
    out = healthcheck.apply_errors(_ask(["i-1", "i-3"]), _COLLECTOR, coverage=_coverage())
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    line = _context(out)
    assert card_leads.HEALTHCHECK_LEAD in line
    assert "Detection and Logging on 1 inject (Nuclei CVE)" in line
    assert "registered: EDR" in line
    assert healthcheck.apply_errors(out, _COLLECTOR, coverage=_coverage()) == out


def test_an_unbounded_launch_keeps_the_unscored_lead() -> None:
    out = healthcheck.apply_errors(_ask(None), _COLLECTOR, coverage=_coverage())
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    assert "Nuclei CVE" in _context(out)


def test_an_unknown_inject_id_is_never_read_as_covered() -> None:
    out = healthcheck.apply_errors(_ask(["i-9"]), _COLLECTOR, coverage=_coverage())
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")


def test_a_recent_collector_run_is_said() -> None:
    recent = _coverage(datetime.now(UTC) - timedelta(minutes=10))
    # #6280: never "not in error" next to the ERROR row; the collector runs and the expectations are unanswered.
    line = healthcheck.healthcheck_line(_COLLECTOR, recent)
    assert "The collector runs; the error comes from expectations no collector answers." in line
    assert "not in error" not in line
    stale = _coverage(datetime.now(UTC) - timedelta(days=2))
    assert "The collector runs" not in healthcheck.healthcheck_line(_COLLECTOR, stale)


def test_another_failing_check_keeps_every_option_led() -> None:
    types = ["security_system_collector", "destructive_without_cleanup"]
    out = healthcheck.apply_errors(_ask(["i-1", "i-2"]), types, coverage=_coverage())
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    assert card_leads.HEALTHCHECK_LEAD in _context(out)


def test_without_coverage_the_card_is_the_6091_one() -> None:
    out = healthcheck.apply_errors(_ask(["i-1", "i-2"]), _COLLECTOR)
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    assert "security system collector check failed" in _context(out)
