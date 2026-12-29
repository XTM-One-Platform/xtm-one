# SPDX-License-Identifier: Apache-2.0
"""#6665: a validation card says which steps its launch leaves out and which give findings only.

Pinned without a database and without OpenAEV:
- a step with no expectation is named, even when the scenario healthcheck is clean, by the launch's own rule;
- a step whose only expectations name unregistered security tools is said to give findings only: no at-risk
  line, no unscored option, no advice to leave it out, no move of the recommendation;
- a step that also holds an answerable expectation is judged as before (#6171);
- the lines never push the agent's own text off the card, and a re-completed card is unchanged.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import expectation_coverage as cov
from app.services.ctem.core import card_leads
from app.services.ctem.validation import card_warnings
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window
from app.services.decision_ask import MAX_CONTEXT_CHARS
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_detection_gap_dedupe_4380 import _propose, items, validated  # noqa: F401 (fixtures)
from tests.test_ctem_validation_healthcheck_5302 import _BROAD, _ERROR_ROWS, _gate

_COLLECTOR = [card_warnings.COLLECTOR_CHECK]
_PLATFORMS = [{"asset_id": "edr-1", "security_platform_type": "EDR", "security_platform_collectors": ["col-1"]}]


def _row(inject_id: str, title: str, *types: tuple[str, list[str]], enabled: bool = True) -> dict[str, Any]:
    expectations = [{"expectation_type": t, "expectation_expected_security_platform_types": s} for t, s in types]
    content = {"ports": "443", **({"expectations": expectations} if expectations else {})}
    return {"inject_id": inject_id, "inject_title": title, "inject_enabled": enabled, "inject_content": content}


_SCAN = _row("scan", "Port scan", ("DETECTION", ["NDR", "SIEM"]), ("PREVENTION", ["NDR"]), ("LOGGING", ["SIEM"]))
_SCORED = _row("edr", "Endpoint step", ("DETECTION", ["EDR"]))
_MIXED = _row("mixed", "Mixed step", ("DETECTION", ["SIEM"]), ("PREVENTION", ["EDR"]))
_BARE = _row("bare", "Installed version check")


def _coverage(*rows: dict[str, Any]) -> healthcheck.ScenarioCoverage:
    collectors = [{"collector_id": "col-1", "collector_supported_expectation_types": ["DETECTION", "PREVENTION"]}]
    return healthcheck.ScenarioCoverage(rows=list(rows), tenant=cov.tenant_coverage(_PLATFORMS, collectors))


def _full(ask: Any) -> str:
    return str(ask.get("context_full") or ask["context"])


def _effect(ask: dict[str, Any], key: str) -> str:
    return next(str(o["effect"]) for o in ask["options"] if o["key"] == key)


# ── A step only its findings answer ──


@pytest.mark.parametrize("payload", [None, {"approved_inject_ids": ["scan", "edr"]}], ids=["whole", "approved"])
def test_a_findings_only_step_is_no_fault_and_is_never_left_out(payload: Any) -> None:
    out = healthcheck.apply_errors(_BROAD, _COLLECTOR, payload=payload, coverage=_coverage(_SCAN, _SCORED))
    context = _full(out)
    assert "Findings only, no score: Port scan." in context
    assert "detection and prevention" in context and "is still usable" in context
    assert card_leads.HEALTHCHECK_LEAD not in context
    assert "leaves those injects out" not in context
    assert out["recommendation"] == "A"
    assert all(healthcheck.UNSCORED_LEAD not in str(o["effect"]) for o in out["options"])
    assert healthcheck.apply_errors(out, _COLLECTOR, payload=payload, coverage=_coverage(_SCAN, _SCORED)) == out


def test_a_step_that_also_holds_an_answerable_expectation_is_judged_as_before() -> None:
    out = healthcheck.apply_errors(_BROAD, _COLLECTOR, coverage=_coverage(_MIXED))
    assert "Detection on 1 inject (Mixed step)" in _full(out)
    assert card_leads.FINDINGS_LEAD not in _full(out)
    assert out["recommendation"] == "A"
    assert healthcheck.UNSCORED_LEAD in _effect(out, "A")


def test_a_findings_only_step_beside_a_real_fault_never_joins_the_at_risk_list() -> None:
    out = healthcheck.apply_errors(_BROAD, _COLLECTOR, coverage=_coverage(_SCAN, _MIXED))
    at_risk = next(line for line in _full(out).splitlines() if line.startswith(card_leads.HEALTHCHECK_LEAD))
    assert "Mixed step" in at_risk and "Port scan" not in at_risk
    assert "Findings only, no score: Port scan." in _full(out)


def test_another_failing_check_still_warns_without_the_collector() -> None:
    out = healthcheck.apply_errors(_BROAD, [*_COLLECTOR, "agent_or_executor"], coverage=_coverage(_SCAN))
    context = _full(out)
    assert "agent or executor check failed" in context
    assert "security system collector" not in context
    assert "Findings only, no score: Port scan." in context


def test_waiting_for_a_repair_says_it_is_useless_for_a_findings_only_step() -> None:
    ask = {
        "question": "Run the port scan?",
        "context": "The service answers from the internet.",
        "options": [
            {"key": "R", "label": "Repair the collector, then run once", "effect": "Nothing runs now."},
            {"key": "A", "label": "Run the port scan", "effect": "Reads the open ports."},
        ],
        "recommendation": "R",
    }
    out = healthcheck.apply_errors(ask, _COLLECTOR, coverage=_coverage(_SCAN))
    assert out["recommendation"] == "R"
    assert "no repair changes what a run gives" in _full(out)
    assert "leaves those injects out" not in _full(out)
    assert healthcheck.UNSCORED_LEAD not in _effect(out, "A")


# ── A step with no expectation ──


def test_steps_left_out_follow_the_launch() -> None:
    options = _BROAD["options"]
    off = _row("off", "Disabled step", enabled=False)
    rows = [_SCORED, _SCAN, _BARE, off]
    assert healthcheck.steps_left_out(rows, options) == ["Installed version check"]
    # An approved step is played whatever its enabled flag; the others are not this launch's.
    approved = {"approved_inject_ids": ["off", "edr"]}
    assert healthcheck.steps_left_out(rows, options, approved) == ["Disabled step"]
    # Expectations served beside the content count, as for the launch.
    assert healthcheck.steps_left_out([{**_BARE, "inject_expectations": ["e-1"]}], options) == []
    retired = {**_BARE, "inject_description": "Replaced by i2 on 2026-12-01."}
    assert healthcheck.steps_left_out([retired], options) == []


def test_nothing_is_said_when_the_injects_are_not_known() -> None:
    options = _BROAD["options"]
    assert healthcheck.steps_left_out(None, options) == []
    assert healthcheck.steps_left_out([{"inject_id": "x", "inject_title": "Thin row"}], options) == []
    nothing_runs = [{"key": "D", "label": "Do not run", "effect": "Nothing runs."}]
    assert healthcheck.steps_left_out([_BARE], nothing_runs) == []


def test_the_line_names_each_step_and_is_idempotent() -> None:
    left = ["Installed version check", "Installed version check", "Manual read"]
    out = healthcheck.apply_errors(_BROAD, [], left_out=left)
    assert (
        "Not run by this launch: Installed version check (2 steps), Manual read. They carry no expectation, "
        "so the launch leaves them out."
    ) in str(out["context"])
    assert out["recommendation"] == "A"
    assert healthcheck.apply_errors(out, [], left_out=left) == out
    # The steps were given expectations since: the line goes.
    assert card_leads.NOT_RUN_LEAD not in _full(healthcheck.apply_errors(out, []))
    assert healthcheck.apply_errors(_BROAD, [], left_out=[]) == _BROAD


def test_a_title_a_person_cannot_read_never_drops_the_line() -> None:
    left = ["check_installed_version `x`", "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"]
    line = healthcheck.step_lines(left, [])
    assert "check installed version x" in line and "a step with no readable name" in line


def test_the_names_never_push_the_agents_text_off_the_card() -> None:
    text = "The scenario targets 85 workstations. " + "Each one answers the agent. " * 24
    ask = {**_BROAD, "context": text.strip()}
    assert len(ask["context"]) < MAX_CONTEXT_CHARS - 80
    left = [f"Installed version check number {i}" for i in range(12)]
    out = healthcheck.apply_errors(ask, [], left_out=left)
    context = str(out["context"])
    assert len(context) <= MAX_CONTEXT_CHARS
    assert "12 steps have no expectation (named under Full context)" in context
    assert context.count("Each one answers the agent.") == 24
    assert all(name in _full(out) for name in left)
    assert healthcheck.apply_errors(out, [], left_out=left) == out


# ── The gate write ──


@pytest.mark.parametrize("answer", [[], _ERROR_ROWS], ids=["clean", "collector-error"])
async def test_the_gate_names_the_step_even_on_a_clean_healthcheck(
    monkeypatch: pytest.MonkeyPatch, answer: list[Any]
) -> None:
    async def _injects(*_a: Any) -> list[Any]:
        return [_SCORED, _BARE]

    async def _no_coverage(*_a: Any) -> None:
        return None

    monkeypatch.setattr(healthcheck, "scenario_injects", _injects)
    monkeypatch.setattr(healthcheck, "scenario_coverage", _no_coverage)
    out, _ = await _gate(monkeypatch, answer)
    assert "Not run by this launch: Installed version check." in _full(out)


async def test_the_gate_says_nothing_when_the_injects_are_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unread(*_a: Any) -> None:
        return None

    monkeypatch.setattr(healthcheck, "scenario_injects", _unread)
    out, _ = await _gate(monkeypatch, [])
    assert card_leads.NOT_RUN_LEAD not in _full(out)
    assert scenario_mod.launches_nothing(None, _BROAD) is False


# ── The gap of a control nothing registered can score ──


def _measurability(monkeypatch: pytest.MonkeyPatch, measurable: set[str], unmeasurable: set[str]) -> None:
    async def _read(_user: str, _inject: str) -> tuple[set[str], set[str]]:
        return measurable, unmeasurable

    monkeypatch.setattr(window, "control_measurability", _read)


@pytest.mark.parametrize("missing", [None, ["detection"]], ids=["unnamed", "named"])
async def test_an_unmeasurable_control_is_never_a_gap(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    missing: list[str] | None,
) -> None:
    _measurability(monkeypatch, set(), {"detection", "prevention"})
    answer = await validated.call(
        "record_ctem_case_detection_gap",
        action="propose",
        validation_provider="openaev",
        simulation_id="exercise-1",
        decision_key="gap:x",
        inject_id="inj-a",
        asset_id="host-1",
        technique="T1046",
        root_cause="no_rule",
        **({"missing": missing} if missing else {}),
    )
    assert answer.startswith("Not a gap:") and "Nothing was written on the case" in answer
    assert items.created == []


async def test_a_measurable_control_stays_a_gap_without_the_others(
    validated: SimpleNamespace,  # noqa: F811
    items: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _measurability(monkeypatch, {"prevention"}, {"detection"})
    await _propose(
        validated,
        "exercise-1",
        "inj-a",
        technique="T1046",
        root_cause="no_rule",
        missing=["prevention", "detection"],
    )
    [item] = items.created
    assert "Accept the missing prevention as residual risk" in json.dumps(item["ask"])
