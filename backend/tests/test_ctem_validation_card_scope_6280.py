# SPDX-License-Identifier: Apache-2.0
"""#6280: the healthcheck line of a validation card reads the injects the launch plays, not the scenario.

Pinned without a database and without OpenAEV:
- the "at risk" list names only the uncovered expectations of the injects the running options play; the
  uncovered injects outside the launch are counted in one clause, never listed;
- a running option that names no injects keeps the whole scenario;
- next to a security system collector ERROR, a collector that ran recently is said to run, never "not in error";
- the repair judgement reads the same scope.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.providers.openaev import expectation_coverage as cov
from app.services import ctem_validation_healthcheck as healthcheck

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


#: A carries a Detection no collector answers (XDR only), B is answered; C, D and E carry an unanswered Logging.
_ROWS = [
    _row("a", "Inject A", ("DETECTION", ["XDR"])),
    _row("b", "Inject B", ("DETECTION", ["EDR"])),
    _row("c", "Inject C", ("LOGGING", [])),
    _row("d", "Inject D", ("LOGGING", [])),
    _row("e", "Inject E", ("LOGGING", [])),
]


def _coverage(last: datetime | None = None) -> healthcheck.ScenarioCoverage:
    collectors = [
        {
            "collector_id": "col-1",
            "collector_supported_expectation_types": ["DETECTION", "PREVENTION"],
            "collector_last_execution": last.isoformat() if last else None,
        }
    ]
    return healthcheck.ScenarioCoverage(rows=_ROWS, tenant=cov.tenant_coverage(_PLATFORMS, collectors))


def _ask(first: list[str] | None, second: list[str] | None = None) -> dict[str, Any]:
    run: dict[str, Any] = {"key": "A", "label": "Run the two steps", "effect": "Shows whether the EDR blocks."}
    if first is not None:
        run["approved_inject_ids"] = first
    options: list[dict[str, Any]] = [run]
    if second is not None:
        options.append(
            {"key": "B", "label": "Run step B only", "effect": "Shows step B.", "approved_inject_ids": second}
        )
    options.append({"key": "C", "label": "Do not run", "effect": "Nothing runs."})
    return {
        "question": "Run the targeted validation?",
        "context": "The case has one affected laptop.",
        "options": options,
        "recommendation": "C",
    }


def _context(ask: dict[str, Any]) -> str:
    return str(ask.get("context_full") or ask["context"])


def test_card_scope_is_the_union_of_the_running_options() -> None:
    assert healthcheck.card_scope(_ask(["a", "b"], ["b"])["options"]) == ["a", "b"]
    # A running option that names no injects plays the whole scenario.
    assert healthcheck.card_scope(_ask(None, ["b"])["options"]) is None
    # No running option: nothing narrows the scenario.
    assert healthcheck.card_scope([{"key": "C", "label": "Do not run", "effect": "Nothing runs."}]) is None


def test_the_at_risk_list_names_only_the_launch_injects() -> None:
    # Acceptance (a): options bounded to A and B, Logging uncovered only on C, D and E, option A not covered-bounded.
    out = healthcheck.apply_errors(_ask(["a", "b"], ["b"]), _COLLECTOR, coverage=_coverage())
    line = _context(out)
    assert healthcheck.HEALTHCHECK_LEAD in line
    assert "Detection on 1 inject (Inject A)" in line
    for title in ("Inject C", "Inject D", "Inject E", "Logging"):
        assert title not in line
    assert "3 other injects outside this launch also lack a collector." in line
    assert healthcheck.apply_errors(out, _COLLECTOR, coverage=_coverage()) == out


def test_an_unbounded_launch_still_lists_the_whole_scenario() -> None:
    line = _context(healthcheck.apply_errors(_ask(None), _COLLECTOR, coverage=_coverage()))
    assert "Inject C" in line and "outside this launch" not in line


def test_a_recent_collector_is_never_said_not_in_error() -> None:
    # Acceptance (b): SECURITY_SYSTEM_COLLECTOR in ERROR and the tenant collector ran recently.
    recent = _coverage(datetime.now(UTC) - timedelta(minutes=10))
    out = healthcheck.apply_errors(_ask(["a", "b"], ["b"]), _COLLECTOR, coverage=recent)
    assert "is not in error" not in _context(out)
    assert "The collector runs; the error comes from expectations no collector answers." in _context(out)


def test_the_repair_judgement_reads_the_launch_scope() -> None:
    coverage = _coverage()
    # A's Detection names only XDR, which the tenant never registered: no collector repair clears it.
    assert healthcheck.repair_cannot_clear(_COLLECTOR, coverage, ["a"])
    # The whole scenario also carries C's Logging on any platform, which a repair could clear.
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, coverage)
    # B alone is answered: nothing uncovered in scope, so nothing to judge.
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, coverage, ["b"])
