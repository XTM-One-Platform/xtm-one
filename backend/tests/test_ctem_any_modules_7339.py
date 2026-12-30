# SPDX-License-Identifier: Apache-2.0

"""The CTEM loop with any combination of modules (#7339): what each automation requires, the eight
combinations of the fleet switch-on, and the cards and prompts without OpenAEV or OpenCRQ."""

import uuid
from itertools import combinations
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.agents import builtin_agents as ba
from app.agents.builtin_fleets import BUILTIN_FLEETS
from app.agents.fleet_opt_in import REQUIRES_MODULES_KEY, seeded_required_modules
from app.agents.optional_modules import OPTIONAL_MODULES_RULE, absent_modules_note
from app.services import fleet_control, fleet_run_as, fleet_setup_status, fleet_views
from app.services.assignment_pause import CREATED_DISABLED_REASON
from app.services.ctem.decisions import remediation_decision as rd
from app.services.ctem.validation import coverage_watchdog, missing_scenario, scenario_ask
from app.services.fleets import FleetActionRefusedError

MODULES = ("opencti", "openaev", "opencrq")
EVERY_COMBINATION = [frozenset(c) for n in range(4) for c in combinations(MODULES, n)]

#: The automations of the CTEM loop that switch on, per modules connected (the table of #7339).
LOOP_EXPECTED = {
    frozenset(): 12,
    frozenset({"opencti"}): 23,
    frozenset({"openaev"}): 18,
    frozenset({"opencrq"}): 17,
    frozenset({"opencti", "openaev"}): 29,
    frozenset({"opencti", "opencrq"}): 28,
    frozenset({"openaev", "opencrq"}): 23,
    frozenset(MODULES): 34,
}

_AGENTS = {a["slug"]: a for a in ba.BUILTIN_AGENTS}


def _agent(slug: str) -> SimpleNamespace:
    bindings = _AGENTS[slug].get("integration_template_bindings") or []
    return SimpleNamespace(id=uuid.uuid4(), slug=slug, is_builtin=True, integration_template_bindings=bindings)


def _rows(slugs: set[str]) -> list[Any]:
    """The seeded automations of *slugs*, all off, as a fresh platform holds them."""
    return [
        (
            SimpleNamespace(
                id=uuid.uuid4(),
                name=a["name"],
                enabled=False,
                trigger_type=a["trigger_type"],
                trigger_config=a.get("trigger_config") or {},
                run_as_user_id=None,
                paused_reason=CREATED_DISABLED_REASON,
                paused_at=None,
                last_paused_at=None,
                paused_by_user_id=None,
                paused_by_label=None,
                paused_details=None,
                schedule_resumed_at=None,
            ),
            _agent(a["agent_slug"]),
        )
        for a in ba.BUILTIN_ASSIGNMENTS
        if a["agent_slug"] in slugs and (a["agent_slug"], a["name"]) in ba.FLEET_OPT_IN_ASSIGNMENTS
    ]


def _fleet_slugs(orchestrator: str) -> set[str]:
    (fleet,) = [f for f in BUILTIN_FLEETS if f["orchestrator"] == orchestrator]
    return {m["agent"] for m in fleet["members"]}


async def _enable(rows: list[Any], connected: frozenset[str], *, missing: list[str] | None = None) -> Any:
    fleet = SimpleNamespace(id=uuid.uuid4(), name="CTEM loop", is_builtin=True, orchestrator_agent_id=None)
    actor = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com", full_name="Ada Admin", is_admin=True)
    with (
        patch.object(fleet_control, "_fleet_automation_rows", AsyncMock(return_value=rows)),
        patch("app.services.panic.platform_stop_open", AsyncMock(return_value=False)),
        patch("app.services.assignment_pause._log_transition", AsyncMock()),
        patch.object(fleet_run_as, "connected_modules", AsyncMock(return_value=connected)),
        patch.object(fleet_run_as, "missing_providers", AsyncMock(return_value=missing or [])),
    ):
        return await fleet_control.enable_fleet(SimpleNamespace(), fleet, actor=actor, run_as_user_id=actor.id)


@pytest.mark.parametrize("connected", EVERY_COMBINATION, ids=lambda c: "+".join(sorted(c)) or "none")
async def test_the_ctem_loop_switches_on_what_can_run(connected: frozenset[str]) -> None:
    rows = _rows(_fleet_slugs("ctem-threat-response-orchestrator"))
    assert len(rows) == 34
    outcome = await _enable(rows, connected)
    assert outcome.changed == LOOP_EXPECTED[connected]
    for assignment, agent in rows:
        required = set(fleet_run_as.required_providers(agent, assignment))
        assert assignment.enabled is (required <= connected), assignment.name
        # #2650: what is on runs as a chosen person, never as the seed owner.
        assert not assignment.enabled or assignment.run_as_user_id is not None


@pytest.mark.parametrize("connected", EVERY_COMBINATION, ids=lambda c: "+".join(sorted(c)) or "none")
async def test_every_builtin_fleet_switches_on_with_any_combination(connected: frozenset[str]) -> None:
    for fleet in BUILTIN_FLEETS:
        rows = _rows(_fleet_slugs(fleet["orchestrator"]))
        able = [a for a, agent in rows if set(fleet_run_as.required_providers(agent, a)) <= connected]
        if able:
            assert (await _enable(rows, connected)).changed == len(able), fleet["orchestrator"]


def test_the_core_loop_requires_no_module() -> None:
    core = {
        name: required
        for (slug, name), required in ba.FLEET_REQUIRED_MODULES.items()
        if slug in ("ctem-threat-response-orchestrator", "ctem-vuln-prioritization-orchestrator")
    }
    for name in ("Case opened or reopened", "Gate answered", "Re-test due"):
        assert any(key.startswith(name) and not required for key, required in core.items()), (name, core)


def test_a_new_automation_requires_only_what_it_declares() -> None:
    agent = _agent("ctem-threat-response-orchestrator")
    new = SimpleNamespace(name="A new automation", trigger_config={"cron": "0 7 * * 1"})
    assert agent.integration_template_bindings and fleet_run_as.required_providers(agent, new) == []
    assert fleet_run_as.optional_providers(agent, new) == list(MODULES)
    assert seeded_required_modules({"trigger_config": {"cron": "0 7 * * 1"}}) == ()
    assert seeded_required_modules({"trigger_config": {"provider": "openaev"}}) == ("openaev",)
    assert seeded_required_modules({REQUIRES_MODULES_KEY: ("opencrq",)}) == ("opencrq",)


async def test_a_connected_module_the_chosen_user_lacks_still_refuses_and_names_it() -> None:
    rows = _rows(_fleet_slugs("ctem-threat-response-orchestrator"))
    with pytest.raises(FleetActionRefusedError) as refused:
        await _enable(rows, frozenset({"opencti"}), missing=["opencti"])
    assert refused.value.status_code == 400 and "OpenCTI" in refused.value.detail
    assert not any(a.enabled for a, _agent in rows)


async def test_one_switch_waiting_for_a_module_answers_an_invitation() -> None:
    slug, name = next(k for k, required in ba.FLEET_REQUIRED_MODULES.items() if required == ("opencti",))
    assignment = SimpleNamespace(name=name, trigger_config={}, enabled=True, run_as_user_id=None)
    with (
        patch.object(fleet_run_as, "connected_modules", AsyncMock(return_value=frozenset())),
        pytest.raises(HTTPException) as refused,
    ):
        await fleet_run_as.apply_fleet_run_as(
            SimpleNamespace(),
            agent=_agent(slug),
            assignment=assignment,
            actor_id=uuid.uuid4(),
            was_enabled=False,
            run_as_changed=False,
        )
    assert "starts when OpenCTI is connected" in refused.value.detail


async def test_connected_later_the_waiting_automations_are_offered() -> None:
    rows = _rows(_fleet_slugs("ctem-threat-response-orchestrator"))
    first = await _enable(rows, frozenset())
    counted = [(agent.slug, True, a.name, a.enabled, a.paused_reason) for a, agent in rows]
    alone = fleet_views.automation_counts(counted, builtin_fleet=True, connected=frozenset())
    assert (alone.enabled, alone.waiting) == (first.changed, 22)
    assert fleet_views.opt_in_state(alone) == "on"
    later = fleet_views.automation_counts(counted, builtin_fleet=True, connected=frozenset({"opencti"}))
    assert later.waiting == 11 and fleet_views.opt_in_state(later) == "partial"
    # What waits for a module is never listed as switched off.
    assert alone.off_names == () and len(later.off_names) == 11
    # Only what the module brings is left to switch on.
    assert (await _enable(rows, frozenset({"opencti"}))).changed == 11


def test_the_guided_setup_never_promises_what_waits_for_a_module() -> None:
    fleet = fleet_setup_status.LoopFleetFacts(
        fleet_id="f1",
        autonomy_level="low",
        opt_in="on",
        automations_total=33,
        automations_enabled=11,
        automations_waiting=22,
    )
    facts = fleet_setup_status.setup_status(
        recorded={},
        profile=fleet_setup_status.ProfileFacts(),
        modules=[],
        slots=fleet_setup_status.slot_summary(()),
        fleet=fleet,
    )
    steps = {step.key: step for step in facts.steps}
    assert steps["preview"].facts["automations_waiting"] == steps["enable"].facts["automations_waiting"] == 22


def test_every_fleet_agent_carries_the_shared_rule() -> None:
    for slug in {slug for slug, _name in ba.FLEET_OPT_IN_ASSIGNMENTS}:
        assert OPTIONAL_MODULES_RULE in (_AGENTS[slug].get("guardrails") or ""), slug


def test_the_chat_note_invites_and_never_stops_the_agent() -> None:
    note = absent_modules_note(["OpenCTI", "OpenCRQ"])
    assert "Not connected here: OpenCTI, OpenCRQ." in note and OPTIONAL_MODULES_RULE in note
    assert "must configure" not in note and "Do NOT" not in note


_ASK = {
    "question": "Launch it?",
    "context": "The threat reaches two servers.",
    "options": [{"key": "A", "label": "Launch", "effect": "Runs."}, {"key": "B", "label": "Do not run"}],
    "recommendation": "B",
}


async def test_a_validation_card_without_openaev_never_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)
    package = {"name": "A campaign", "coverage_id": "coverage-1", "url": "https://cti.example.com/groupings/1"}
    monkeypatch.setattr(case_history, "events_of", AsyncMock(return_value={}))
    scenario = scenario_ask.ctem_validation_scenario
    monkeypatch.setattr(scenario, "gate_scenario", lambda *_a: (None, None))
    monkeypatch.setattr(scenario, "gate_package", lambda *_a: package)
    db: Any = SimpleNamespace(get=AsyncMock(return_value=case))
    for connected, labels in (
        (frozenset({"opencti"}), ["Validate manually", "Close on evidence"]),
        (frozenset(MODULES), ["Retry the coverage", "Validate manually", "Reject and clean up"]),
    ):
        monkeypatch.setattr(
            "app.services.integration_state.connected_modules", AsyncMock(return_value=connected), raising=True
        )
        out = await scenario_ask.complete_gate_ask(db, f"ctem:validation:{case.id}", _ASK)
        assert out is not None and [o["label"] for o in out["options"]] == labels
        assert ("OpenAEV" in str(out)) is ("openaev" in connected)
        assert "The threat reaches two servers." in out["context"]


async def test_the_final_validation_card_offers_no_run_without_openaev(monkeypatch: pytest.MonkeyPatch) -> None:
    """The card after every step that completes it (``work_item._complete_case_ask``), a bounded case included."""
    from app.services import work_item
    from app.services.ctem.assets import case_assets
    from app.services.ctem.cases import case_asset_retire
    from app.services.ctem.reporting import validation_target_checks
    from app.services.ctem.scoping import case_history
    from app.services.ctem.signals import version_card
    from app.services.ctem.validation import control_measurement, validation_scopes

    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), validations=[], remediation_kind=None)
    package = {"name": "A campaign", "coverage_id": "coverage-1", "url": "https://cti.example.com/groupings/1"}
    scopes = {
        "bounded": True,
        "recommended_because": "no configured validation sample group can run this case",
        "scopes": [
            {"kind": "case_assets", "asset_count": 1, "recommended": True},
            {"kind": "sample", "asset_count": 2, "groups": [{"name": "Sample"}]},
        ],
    }

    async def as_given(_db: Any, _key: object, ask: Any) -> Any:
        return ask

    for module in (case_assets, version_card, control_measurement):
        monkeypatch.setattr(module, "complete_gate_ask", as_given)
    monkeypatch.setattr(case_history, "events_of", AsyncMock(return_value={}))
    monkeypatch.setattr(scenario_ask.ctem_validation_scenario, "gate_scenario", lambda *_a: (None, None))
    monkeypatch.setattr(scenario_ask.ctem_validation_scenario, "gate_package", lambda *_a: package)
    monkeypatch.setattr(validation_target_checks, "case_assets", AsyncMock(return_value=[{"id": "a1"}]))
    monkeypatch.setattr(validation_scopes, "for_assets", AsyncMock(return_value=scopes))
    monkeypatch.setattr(case_asset_retire, "autonomy_waits", AsyncMock(return_value=True))

    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: object) -> None:
            return None

    db: Any = SimpleNamespace(get=AsyncMock(return_value=case), begin_nested=_Nested)
    for connected in (frozenset({"opencti"}), frozenset(MODULES)):
        monkeypatch.setattr(
            "app.services.integration_state.connected_modules", AsyncMock(return_value=connected), raising=True
        )
        out = await work_item._complete_case_ask(db, f"ctem:validation:{case.id}", _ASK)
        labels = [o["label"] for o in out["options"]]
        runs = "openaev" in connected
        assert ("Run on another scope" in labels) is runs and ("Validation scope:" in str(out)) is runs
        assert ("OpenAEV" in str(out)) is runs
        if not runs:
            assert labels == ["Validate manually", "Close on evidence"]


async def test_an_unreadable_connection_is_not_an_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.integration_state.connected_modules", AsyncMock(side_effect=RuntimeError("no database"))
    )
    assert await missing_scenario.validation_module_absent(SimpleNamespace()) is False


async def test_the_coverage_watchdog_stands_down_without_openaev(monkeypatch: pytest.MonkeyPatch) -> None:
    session = SimpleNamespace(execute=AsyncMock())

    class _Context:
        async def __aenter__(self) -> Any:
            return session

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("app.core.database.async_session", _Context)
    monkeypatch.setattr(missing_scenario, "validation_module_absent", AsyncMock(return_value=True))
    assert not any((await coverage_watchdog.check(float("inf"))).values())
    session.execute.assert_not_awaited()


def test_an_option_without_opencrq_mentions_no_price() -> None:
    for option in (
        rd.RemediationOption(key="A", label="Upgrade"),
        rd.RemediationOption(key="B", label="Isolate", residual_risk="low", not_priced_reason="no figure read"),
    ):
        effect = rd.option_effect(option, figures=False)
        assert effect and "pric" not in effect and "figure" not in effect and "risk step" not in effect
