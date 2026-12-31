# SPDX-License-Identifier: Apache-2.0
"""#6280: the healthcheck line of a validation card reads the injects the launch plays, not the scenario.

Pinned without a database and without OpenAEV:
- the "at risk" list names only the uncovered expectations of the injects the running options play; the
  uncovered injects outside the launch are counted in one clause, never listed;
- a running option that names no injects plays the set the gate's payload approved, and the whole scenario only
  when the payload approved none; the line and the option effect read that same scope;
- next to a security system collector ERROR, a collector that ran recently is said to run, never "not in error";
- the repair judgement reads the same scope.
"""

from __future__ import annotations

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


#: A carries a Detection no collector answers (XDR only) beside an answered Prevention, B is answered; C, D and E
#: carry an unanswered Logging. A step whose ONLY expectations name unregistered tools reads apart (#6665).
_ROWS = [
    _row("a", "Inject A", ("DETECTION", ["XDR"]), ("PREVENTION", ["EDR"])),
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
    assert card_leads.HEALTHCHECK_LEAD in line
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
    # The whole scenario also carries C's Logging: OpenAEV does not score it, so it is no reason to repair (#6171).
    assert healthcheck.repair_cannot_clear(_COLLECTOR, coverage)
    # B alone is answered: nothing uncovered in scope, so nothing to judge.
    assert not healthcheck.repair_cannot_clear(_COLLECTOR, coverage, ["b"])


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o.get("effect")) for o in ask["options"] if o.get("key") == key)


def test_the_payload_scope_applies_to_an_option_that_names_no_injects() -> None:
    options = _ask(None, ["b"])["options"]
    assert healthcheck.card_scope(options, {"approved_inject_ids": ["a"]}) == ["a", "b"]
    # The ids an option names win over the payload.
    named = _ask(["b"])["options"]
    assert healthcheck.card_scope(named, {"approved_inject_ids": ["a", "c"]}) == ["b"]
    # An empty or absent approved set is no scope: the whole scenario.
    empties: list[Any] = [None, {}, {"approved_inject_ids": []}]
    for payload in empties:
        assert healthcheck.card_scope(options, payload) is None


def test_a_payload_approving_covered_injects_has_no_at_risk_line() -> None:
    # The re-test gate of the reopening: the approved step is on the payload, the options name none.
    payload = {"approved_inject_ids": ["b"]}
    out = healthcheck.apply_errors(_ask(None), _COLLECTOR, payload=payload, coverage=_coverage())
    assert card_leads.HEALTHCHECK_LEAD not in _context(out)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "A")


def test_a_payload_approving_an_uncovered_inject_names_that_one_only() -> None:
    payload = {"approved_inject_ids": ["a", "b"]}
    out = healthcheck.apply_errors(_ask(None), _COLLECTOR, payload=payload, coverage=_coverage())
    line = _context(out)
    assert "Detection on 1 inject (Inject A)" in line
    assert "Inject C" not in line and "Logging" not in line
    assert "3 other injects outside this launch also lack a collector." in line
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")
    assert healthcheck.apply_errors(out, _COLLECTOR, payload=payload, coverage=_coverage()) == out


def test_the_ids_of_an_option_win_over_the_payload() -> None:
    covered = healthcheck.apply_errors(
        _ask(["b"]), _COLLECTOR, payload={"approved_inject_ids": ["a"]}, coverage=_coverage()
    )
    assert card_leads.HEALTHCHECK_LEAD not in _context(covered)
    uncovered = healthcheck.apply_errors(
        _ask(["a"]), _COLLECTOR, payload={"approved_inject_ids": ["b"]}, coverage=_coverage()
    )
    assert "(Inject A)" in _context(uncovered)
    assert healthcheck.UNSCORED_LEAD in _effect(uncovered, "A")


def test_the_run_the_payload_bounds_is_scored_beside_a_repair_that_cannot_work() -> None:
    # The repair cannot clear A's Detection; the plain run plays the approved, answered inject B.
    ask = _ask(None)
    ask["options"].insert(
        0,
        {
            "key": "R",
            "label": "Repair the collector, then run once",
            "effect": "Nothing runs now.",
            "approved_inject_ids": ["a"],
        },
    )
    ask["recommendation"] = "R"
    out = healthcheck.apply_errors(ask, _COLLECTOR, payload={"approved_inject_ids": ["b"]}, coverage=_coverage())
    assert out["recommendation"] == "R"
    assert card_leads.UNREPAIRABLE_LEAD in _context(out)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "A")
