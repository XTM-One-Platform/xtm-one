"""Single-product seeded fleet M2: the OpenAEV detection validation desk (#10575, epic #8975).

Since CTEM-31 (#1048) the desk is the Validation desk role of the generic CTEM loop
fleet: its agents and automations are unchanged, its fleet row is retired.
"""

from __future__ import annotations

from pathlib import Path

from app.agents import openaev_detection_desk as m2
from app.agents.builtin_agents import ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS, BUILTIN_AGENTS, BUILTIN_ASSIGNMENTS
from app.agents.builtin_fleet_docs import (
    BUILTIN_FLEET_STRUCTURED,
    OPENAEV_DETECTION_DESK_DOC,
    OPENAEV_DETECTION_DESK_STRUCTURED,
)
from app.agents.builtin_fleets import BUILTIN_FLEETS, CTEM_LOOP_SLUG, RETIRED_FLEET_SUCCESSORS
from app.agents.builtin_roi_units import BUILTIN_ROI_EXEMPT, BUILTIN_ROI_UNITS, EXEMPT_ORCHESTRATOR
from app.agents.fleet_opt_in import ENABLED_BY_DEFAULT_ALLOWLIST
from app.services import openaev_trigger_provisioning as prov
from app.services import roi
from app.services.fleet_autonomy import gated_tool_rules

_NEW = {m2.ORCHESTRATOR, m2.GAP_ANALYST, m2.COVERAGE_REPORTER}
_PERSONAS = Path(m2.__file__).resolve().parent / "seed_data" / "agent_persona"


def _agents() -> dict[str, dict]:
    return {a["slug"]: a for a in BUILTIN_AGENTS}


def _assignments() -> list[dict]:
    return [a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == m2.ORCHESTRATOR]


def test_the_desk_is_a_role_of_the_generic_loop_seeded_in_xtm_one_and_dev_never_in_copilot():
    from app.agents import fleet_seed

    assert m2.DETECTION_DESK_FLEET not in BUILTIN_FLEETS
    assert RETIRED_FLEET_SUCCESSORS[m2.FLEET_SLUG] == CTEM_LOOP_SLUG
    loop = next(f for f in fleet_seed.fleets_for_mode("dev") if f["slug"] == CTEM_LOOP_SLUG)
    roles = {m["agent"]: m for m in loop["members"]}
    assert set(roles) >= _NEW
    role = roles[m2.ORCHESTRATOR]["role_label"]
    assert role == "Validation desk"
    assert fleet_seed.fleets_for_mode("copilot") == []
    for slug in _NEW:
        assert _agents()[slug]["platform_targets"] == ["xtm_one", "dev"]


def test_three_new_agents_and_the_existing_agents_connected_never_moved():
    fleet = m2.DETECTION_DESK_FLEET
    assert fleet["orchestrator"] == m2.ORCHESTRATOR
    assert {m["agent"] for m in fleet["members"]} == _NEW
    assert [c["agent"] for c in fleet["connected"]] == list(m2.SHARED_AGENTS)
    assert not ({c["agent"] for c in fleet["connected"]} & _NEW)
    assert "entry_handovers" not in fleet
    for slug in m2.SHARED_AGENTS:
        assert slug in _agents(), slug


def test_no_existing_agent_is_changed():
    slugs = [a["slug"] for a in BUILTIN_AGENTS]
    for slug in (*m2.SHARED_AGENTS, *_NEW):
        assert slugs.count(slug) == 1, slug
    assert not [a for a in m2.DETECTION_DESK_AGENTS if a["slug"] in m2.SHARED_AGENTS]


def test_the_orchestrator_reaches_the_rule_chain_and_the_scenario_agents():
    orch = _agents()[m2.ORCHESTRATOR]
    assert set(orch["handover_agent_slugs"]) == {m2.GAP_ANALYST, m2.COVERAGE_REPORTER} | (
        set(m2.SHARED_AGENTS) - {"openaev-assistant"}
    )
    assert set(orch["handover_type_slugs"]) == set(orch["handover_agent_slugs"])


def test_every_assignment_is_admin_opt_in_and_off():
    seeded = _assignments()
    assert [a["name"] for a in seeded] == [a["name"] for a in m2.DETECTION_DESK_ASSIGNMENTS]
    for a in seeded:
        assert a["enabled"] is False and a["admin_opt_in"] is True, a["name"]
        assert (m2.ORCHESTRATOR, a["name"]) in ADMIN_OPT_IN_BUILTIN_ASSIGNMENTS
        assert (m2.ORCHESTRATOR, a["name"]) not in ENABLED_BY_DEFAULT_ALLOWLIST


def test_the_trigger_listens_to_finished_simulations_through_the_provisioner():
    event = next(a for a in m2.DETECTION_DESK_ASSIGNMENTS if a["trigger_type"] == "integration_event")
    assert event["trigger_config"]["provider"] == "openaev"
    assert event["trigger_config"]["event"] == "simulation_finished"
    spec = prov.read_provision_spec(event["trigger_config"])
    assert spec is not None
    assert spec["events"] == ["simulation_finished"]
    assert spec["fleet"] == m2.FLEET_NAME
    body = prov.trigger_body(spec, "simulation_finished", "n1")
    assert body["notification_trigger_resource_type"] == "SIMULATION"


def test_the_retest_assignment_listens_to_the_desk_key_only():
    retest = next(a for a in m2.DETECTION_DESK_ASSIGNMENTS if a["trigger_type"] == "work_item")
    assert retest["trigger_config"] == {"correlation_prefix": m2.RETEST_PREFIX}
    assert m2.RETEST_PREFIX.startswith("openaev:detection-desk:")


def test_roi_on_seeded_units_and_the_orchestrator_counts_nothing_twice():
    assert BUILTIN_ROI_UNITS[m2.GAP_ANALYST].unit == "simulation_result_analysed"
    assert BUILTIN_ROI_UNITS[m2.COVERAGE_REPORTER].unit == "retest_cycle"
    assert BUILTIN_ROI_EXEMPT[m2.ORCHESTRATOR] == EXEMPT_ORCHESTRATOR
    for unit in ("simulation_result_analysed", "retest_cycle", "detection_rule_written"):
        assert unit in roi.BASELINES_BY_UNIT, unit
    # Rules drafted are counted by the existing generators the fleet consults.
    assert BUILTIN_ROI_UNITS["remediation-splunk-rule-generator"].unit == "detection_rule_written"
    assert BUILTIN_ROI_UNITS["remediation-crowdstrike-rule-generator"].unit == "detection_rule_written"


def test_one_analysis_counts_one_simulation_and_each_closed_gap_one_retest():
    analysed = roi.count_units(BUILTIN_ROI_UNITS[m2.GAP_ANALYST], {"simulation": "Weekly APT29 (sim-1)", "gaps": []})
    assert analysed == 1
    report = {"headline": "h", "closed_gaps": ["T1059 on srv-1", "T1003 on dc-1"], "open_gaps": ["T1021"]}
    assert roi.count_units(BUILTIN_ROI_UNITS[m2.COVERAGE_REPORTER], report) == 2


def test_in_the_loop_a_simulation_launch_is_the_validation_decision_never_a_tool_pause() -> None:
    # Sam, 23 Nov 2026 (#1339): out of the box two CTEM gates wait, ctem.mobilize and the
    # OpenAEV validation. Sam, 24 Nov 2026 (#1675): the wait is a decision item, no tool pauses.
    gates = BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]["gates"]
    validation = next(g for g in gates if g["key"] == "ctem.validation.non_readonly")
    assert "tools" not in validation
    assert gated_tool_rules("low", gates) == []
    assert gated_tool_rules("full_gates", gates) == []


def test_the_seeded_documentation_names_every_automation():
    triggers = OPENAEV_DETECTION_DESK_DOC["triggers"]
    for a in m2.DETECTION_DESK_ASSIGNMENTS:
        assert f"**{a['name']}**" in triggers
    structured = OPENAEV_DETECTION_DESK_STRUCTURED
    assert [t["name"] for t in structured["triggers"]] == [a["name"] for a in m2.DETECTION_DESK_ASSIGNMENTS]
    loop = BUILTIN_FLEET_STRUCTURED[CTEM_LOOP_SLUG]
    assert "Simulation finished" in {t["name"] for t in loop["triggers"]}
    assert {p["check"] for p in loop["prerequisites"]} >= {"integration:openaev", "manual"}
    for section in ("purpose", "use_case", "flow", "objects_created", "prerequisites"):
        assert OPENAEV_DETECTION_DESK_DOC[section].strip(), section


def test_the_gap_sorting_covers_prevention_detection_and_logging_and_root_causes():
    gap = m2._GAP_SCHEMA["properties"]["gaps"]["items"]["properties"]
    assert gap["verdict"]["enum"] == ["blocked", "detected", "logged", "missed"]
    assert set(gap["missing"]["items"]["enum"]) == {"prevention", "detection", "logging"}
    assert {"no_rule", "no_log", "broken_collector"} <= set(gap["root_cause"]["enum"])


def test_no_platform_is_a_configuration_gap_never_a_per_host_remediation():
    """#2378: an expectation scoped to platform types the tenant never registered is
    ``no_platform``, left out of the coverage rates, grouped per platform type."""
    from pathlib import Path

    assert "no_platform" in m2.ROOT_CAUSES
    gap = m2._GAP_SCHEMA["properties"]["gaps"]["items"]["properties"]
    assert "no_platform" in gap["root_cause"]["enum"]
    assert "unmeasurable" in m2._GAP_SCHEMA["properties"]["coverage"]["properties"]
    prompt = next(a for a in m2.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]
    assert "no_platform gap is a configuration gap, never a per-host remediation" in prompt
    assert m2.CONFIGURATION_PREFIX in prompt
    assert m2.CONFIGURATION_PREFIX.startswith(m2.REMEDIATION_PREFIX)
    personas = Path(m2.__file__).parent / "seed_data" / "agent_persona"
    analyst = (personas / "openaev-coverage-gap-analyst.md").read_text(encoding="utf-8")
    assert "`no_platform`" in analyst and "denominator" in analyst


def _not_executed_replay() -> dict:
    """An analyst answer for one simulation where some targets never ran the payload (#2380)."""
    return {
        "simulation": "Weekly APT29 (sim-1)",
        "gaps": [
            {
                "technique": "T1059",
                "asset": "srv-1",
                "verdict": "logged",
                "missing": ["prevention", "detection"],
                "root_cause": "no_rule",
                "evidence": "Logging expectation met, detection expectation failed.",
            }
        ],
        "not_executed": [
            {"technique": "T1059", "asset": f"host-{status.lower()}", "status": status, "evidence": status}
            for status in ("AGENT_INACTIVE", "TIMEOUT", "ERROR", "ASSET_AGENTLESS")
        ],
        "execution_failures": [],
        "coverage": {"prevention": 0, "detection": 0, "logging": 100},
        "missing_context": [],
    }


def test_a_payload_that_never_ran_is_listed_apart_never_a_gap():
    import jsonschema

    schema = m2._GAP_SCHEMA
    assert "not_executed" in schema["required"]
    item = schema["properties"]["not_executed"]["items"]
    assert set(item["required"]) == {"technique", "asset", "status", "evidence"}
    assert {"AGENT_INACTIVE", "TIMEOUT", "ERROR", "ASSET_AGENTLESS"} <= set(item["properties"]["status"]["enum"])
    # A gap is a pair that ran: no verdict or root cause stands for an untested pair.
    gap = schema["properties"]["gaps"]["items"]["properties"]
    assert "not_executed" not in gap["verdict"]["enum"] and "not_executed" not in gap["root_cause"]["enum"]
    assert "not_executed" in schema["properties"]["gaps"]["description"]
    assert "not_executed" in schema["properties"]["coverage"]["description"]

    answer = _not_executed_replay()
    jsonschema.validate(answer, schema)
    untested = {p["asset"] for p in answer["not_executed"]}
    assert not untested & {g["asset"] for g in answer["gaps"]}
    # An untested pair can no longer pass as a gap row.
    bad = {**answer["not_executed"][0], "verdict": "not_executed", "missing": [], "root_cause": "not_executed"}
    try:
        jsonschema.validate({**answer, "gaps": [bad]}, schema)
    except jsonschema.ValidationError:
        pass
    else:
        raise AssertionError("an untested pair validated as a gap")
    # One simulation still counts one analysis, the untested pairs included.
    assert roi.count_units(BUILTIN_ROI_UNITS[m2.GAP_ANALYST], answer) == 1


def test_both_personas_keep_an_untested_pair_out_of_the_gaps_and_the_remediation():
    analyst = (_PERSONAS / f"{m2.GAP_ANALYST}.md").read_text(encoding="utf-8")
    for status in ("AGENT_INACTIVE", "TIMEOUT", "ERROR", "ASSET_AGENTLESS"):
        assert f"`{status}`" in analyst, status
    assert "`not_executed`" in analyst and "never a gap" in analyst
    assert "count in no denominator" in analyst
    orchestrator = (_PERSONAS / f"{m2.ORCHESTRATOR}.md").read_text(encoding="utf-8")
    sort_step = next(line for line in orchestrator.splitlines() if line.startswith("3. **Sort**"))
    assert "`not_executed`" in sort_step
    gap_step = next(line for line in orchestrator.splitlines() if m2.REMEDIATION_PREFIX in line)
    assert f"A `not_executed` pair gets no `{m2.REMEDIATION_PREFIX}` item" in gap_step
    assert "at most one per asset group and simulation" in gap_step


def _recon_replay(*statuses: str) -> dict:
    """An analyst answer for a recon-only simulation (no expectation measured), one inject per status (#3987)."""
    injects = [(f"Discovery {i} (inject-{i})", status) for i, status in enumerate(statuses)]
    return {
        "simulation": "Daily discovery (sim-7)",
        "gaps": [],
        "not_executed": [],
        "execution_failures": [
            {"inject": name, "injector": "injector-nmap", "status": status, "trace": "API key expired (401)"}
            for name, status in injects
            if status in m2.EXECUTION_FAILURE_STATUSES
        ],
        "coverage": {"prevention": None, "detection": None, "logging": None, "measured": {}},
        "missing_context": [],
    }


def _execution_failure_items(answer: dict, filed: dict[str, dict]) -> dict[str, dict]:
    """Apply the Simulation finished rule to *answer*: one item per injector keyed by the prefix, deduped."""
    for failure in answer["execution_failures"]:
        key = f"{m2.EXECUTION_FAILURE_PREFIX}{failure['injector']}"
        item = filed.setdefault(key, {"notes": []})
        item["notes"].append((answer["simulation"], failure["inject"], failure["status"], failure["trace"]))
    return filed


def _finished_prompt() -> str:
    return next(a for a in m2.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Simulation finished")["prompt"]


def test_an_inject_in_error_with_no_expectation_raises_one_execution_failure_item():
    """#3987: a recon-only simulation with one inject in ERROR files exactly one item with the trace."""
    import jsonschema

    answer = _recon_replay("SUCCESS", "ERROR")
    jsonschema.validate(answer, m2._GAP_SCHEMA)
    assert "execution_failures" in m2._GAP_SCHEMA["required"]
    item = m2._GAP_SCHEMA["properties"]["execution_failures"]["items"]
    assert set(item["required"]) == {"inject", "injector", "status", "trace"}
    assert item["properties"]["status"]["enum"] == ["ERROR", "TIMEOUT"]
    filed = _execution_failure_items(answer, {})
    assert list(filed) == [f"{m2.EXECUTION_FAILURE_PREFIX}injector-nmap"]
    assert filed[f"{m2.EXECUTION_FAILURE_PREFIX}injector-nmap"]["notes"][0][3] == "API key expired (401)"
    # Coverage rates are unchanged: no gap, no remediation, every rate unmeasured.
    assert answer["gaps"] == [] and answer["coverage"]["detection"] is None
    prompt = _finished_prompt()
    assert m2.EXECUTION_FAILURE_PREFIX in prompt and "execution_failures" in prompt
    assert "even when the simulation measured no expectation" in prompt
    assert "never a gap and never a coverage figure" in prompt
    assert "trace message" in prompt and "dedupe true, dedupe_by key" in prompt
    assert "case_id" in prompt
    # The answer reaches the orchestrator: its Gate answered hears the prefix.
    gate = next(a for a in m2.DETECTION_DESK_ASSIGNMENTS if a["name"] == "Gate answered")
    assert m2.EXECUTION_FAILURE_PREFIX in gate["trigger_config"]["filter"]["correlation_key"]["starts_with"]
    assert m2.EXECUTION_FAILURE_PREFIX in gate["prompt"]
    assert m2.EXECUTION_FAILURE_PREFIX.startswith("openaev:detection-desk:")
    assert not m2.EXECUTION_FAILURE_PREFIX.startswith(m2.REMEDIATION_PREFIX)


def test_the_same_failure_in_the_next_simulation_updates_the_same_item():
    first = _execution_failure_items(_recon_replay("ERROR"), {})
    following = {**_recon_replay("TIMEOUT"), "simulation": "Daily discovery (sim-8)"}
    both = _execution_failure_items(following, first)
    assert list(both) == [f"{m2.EXECUTION_FAILURE_PREFIX}injector-nmap"]
    assert [n[0] for n in both[f"{m2.EXECUTION_FAILURE_PREFIX}injector-nmap"]["notes"]] == [
        "Daily discovery (sim-7)",
        "Daily discovery (sim-8)",
    ]
    prompt = _finished_prompt()
    assert "at most one work item per injector" in prompt
    assert "gets a note naming this simulation" in prompt and "never a second item" in prompt


def test_a_simulation_where_every_inject_executes_raises_no_execution_failure_item():
    import jsonschema

    answer = _recon_replay("SUCCESS", "EXECUTED")
    jsonschema.validate(answer, m2._GAP_SCHEMA)
    assert answer["execution_failures"] == []
    assert _execution_failure_items(answer, {}) == {}
    assert "No inject failed: no execution-failure item" in _finished_prompt()
    bad = {**answer, "execution_failures": [{"inject": "x", "injector": "i", "status": "SUCCESS", "trace": ""}]}
    try:
        jsonschema.validate(bad, m2._GAP_SCHEMA)
    except jsonschema.ValidationError:
        pass
    else:
        raise AssertionError("an executed inject validated as an execution failure")


def test_both_personas_route_an_execution_failure_to_an_owner():
    analyst = (_PERSONAS / f"{m2.GAP_ANALYST}.md").read_text(encoding="utf-8")
    assert "`execution_failures`" in analyst and "whether or not it carries expectations" in analyst
    orchestrator = (_PERSONAS / f"{m2.ORCHESTRATOR}.md").read_text(encoding="utf-8")
    assert f"`{m2.EXECUTION_FAILURE_PREFIX}`" in orchestrator
    assert "changes no coverage rate" in orchestrator


def test_no_hard_dependency_on_the_new_findings_model():
    for slug in _NEW:
        assert (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8").strip(), slug
    analyst = (_PERSONAS / f"{m2.GAP_ANALYST}.md").read_text(encoding="utf-8")
    assert "never require" in analyst
    orchestrator = (_PERSONAS / f"{m2.ORCHESTRATOR}.md").read_text(encoding="utf-8")
    assert "never required" in orchestrator and "needs_human" in orchestrator


# ── #4897: the open gaps list keyed by the gap key and reconciled ──

_GAP_A = f"{m2.REMEDIATION_PREFIX}asset-1:T1059.001:no_rule"
_GAP_B = f"{m2.REMEDIATION_PREFIX}asset-2:T1003:no_log"
_ITEM_A = "11111111-1111-4111-8111-111111111111"
_ITEM_B = "22222222-2222-4222-8222-222222222222"


def test_every_prompt_that_writes_the_open_gaps_names_the_key_and_the_unique_by_rule() -> None:
    writers = [a for a in _assignments() if m2.OPEN_GAPS in a["prompt"] and a["name"] != "Weekly coverage report"]
    names = {a["name"] for a in writers}
    assert {"Simulation finished", "Weekly validation plan", "Re-test due"} <= names
    assert any("Gate answered" in n for n in names), names
    for assignment in writers:
        prompt = assignment["prompt"]
        assert m2.OPEN_GAPS_RULE in prompt, assignment["name"]
        assert f'unique_by_json {{"{m2.OPEN_GAPS}": "key"}}' in prompt, assignment["name"]
        assert m2.GAP_KEY_SHAPE in prompt, assignment["name"]
    orchestrator = (_PERSONAS / f"{m2.ORCHESTRATOR}.md").read_text(encoding="utf-8")
    assert 'unique_by_json {"open_gaps": "key"}' in orchestrator


def test_the_weekly_plan_reconciles_before_it_plans() -> None:
    plan = next(a for a in _assignments() if a["name"] == "Weekly validation plan")
    prompt = plan["prompt"]
    assert prompt.index(m2.RECONCILE_STEP) < prompt.index("threat arsenal")
    for word in ("cancelled or declined", m2.ABANDONED_GAPS, m2.RETEST_UNAVAILABLE, m2.LAUNCH_PREFIX, "not found"):
        assert word in m2.RECONCILE_STEP, word


def test_a_gap_whose_remediation_item_is_cancelled_leaves_the_open_gaps_for_the_abandoned_list() -> None:
    from datetime import UTC, datetime

    from app.services import detection_desk_gap_reconcile as rec

    state = {
        m2.OPEN_GAPS: [
            {"key": _GAP_A, "item_id": _ITEM_A, "root_cause": "no_rule"},
            {"key": _GAP_B, "item_id": _ITEM_B, "root_cause": "no_log"},
        ],
        "counters": {"closed": 0},
    }
    now = datetime(2026, 12, 11, tzinfo=UTC)
    value, counts = rec.reconcile_open_gaps(state, {_ITEM_A: "cancelled", _GAP_B: "in_progress"}, now=now)
    assert [e["key"] for e in value[m2.OPEN_GAPS]] == [_GAP_B]
    [gone] = value[m2.ABANDONED_GAPS]
    assert gone["key"] == _GAP_A and gone["abandoned_reason"] == "remediation item cancelled"
    assert gone["abandoned_at"] == now.isoformat()
    assert counts == {"folded": 0, "abandoned": 1, "unkeyed": 0, "remediated": 0}
    assert value["counters"] == {"closed": 0}
    again, counts = rec.reconcile_open_gaps(value, {_ITEM_A: "cancelled", _GAP_B: "in_progress"}, now=now)
    assert again == value and counts == {"folded": 0, "abandoned": 0, "unkeyed": 0, "remediated": 0}
    gate = next(a for a in _assignments() if "Gate answered" in a["name"])
    assert f"declined moves its gap from {m2.OPEN_GAPS} to {m2.ABANDONED_GAPS}" in gate["prompt"]


def test_a_gap_whose_retest_source_is_gone_gets_a_replan_or_a_retest_unavailable_mark() -> None:
    retest = next(a for a in _assignments() if a["name"] == "Re-test due")
    prompt = retest["prompt"]
    assert "not found in OpenAEV" in prompt and "rebuilt" in prompt
    assert m2.LAUNCH_PREFIX in prompt and m2.RETEST_UNAVAILABLE in prompt
    assert "never leave it silently open" in prompt
    assert "never leave it silently open" in m2.RECONCILE_STEP


def test_two_entries_of_one_gap_in_different_shapes_reduce_to_one() -> None:
    from app.services import detection_desk_gap_reconcile as rec

    entries = [
        {"item": _ITEM_A, "simulation_id": "sim-1", "inject_id": "inj-1"},
        {"key": _GAP_A, "item_id": _ITEM_A, "root_cause": "no_rule"},
        {"gap": "x", "sim": "sim-2", "t": "t1059.001 PowerShell", "rc": "no_rule", "asset": "asset-1", "fix": "rule"},
        {"item": _ITEM_B, "sim": "sim-3", "inject": "inj-3", "tech": "T1003", "rc": "no_log"},
        {"item": "not-a-uuid", "retest": "r-1", "scenario": "sc-1"},
    ]
    out, folded = rec.normalise_open_gaps(entries, {_ITEM_B: _GAP_B})
    assert [e.get("key") for e in out] == [_GAP_A, _GAP_B, None]
    kept = out[0]
    assert kept["item_id"] == _ITEM_A and kept["root_cause"] == "no_rule" and kept["fix"] == "rule"
    assert folded == 2
    assert rec.normalise_open_gaps(out, {_ITEM_B: _GAP_B}) == (out, 0)


def test_the_reconcile_runs_with_the_upgrade_repairs_after_the_gap_merge() -> None:
    from app.services import ctem_upgrade_repairs

    names = [name for name, _ in ctem_upgrade_repairs._repairs()]
    assert names.index("ctem-detection-desk-gap-reconcile") == names.index("ctem-detection-gap-merge") + 1


def test_the_reporter_leaves_no_platform_out_of_the_denominators() -> None:
    reporter = (_PERSONAS / f"{m2.COVERAGE_REPORTER}.md").read_text(encoding="utf-8")
    assert "`no_platform`" in reporter and "left out of every denominator" in reporter
    assert "never `0%`" in reporter and "`abandoned_gaps`" in reporter
