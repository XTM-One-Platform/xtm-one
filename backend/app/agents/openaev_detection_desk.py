# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Single-product seeded fleet M2: the OpenAEV detection validation desk (#10575, epic #8975).

``dev-docs/ctem-fleets.md`` section 13.2. The CTEM fleets F1 to F5 need two or
three modules; this one works with OpenAEV alone, for a SOC or detection
engineering team that has to prove its EDR and SIEM work. Prevention,
detection and logging coverage is measured from simulations, and every gap
is closed and proven closed by a re-test.

Three new built-in agents, their assignments and the fleet entry;
:mod:`app.agents.builtin_agents` and :mod:`app.agents.builtin_fleets` extend
their lists with them.

- ``openaev-detection-desk-orchestrator`` runs the loop: plan simulations from
  the threat arsenal against the organization's assets, read the results when
  a simulation ends, have each gap sorted and its root cause found, draft the
  detection rule through the existing rule chain, raise the remediation work
  item and re-test the gap.
- ``openaev-coverage-gap-analyst`` sorts the results of one simulation
  (blocked, detected, logged, missed) and names the root cause of each gap:
  no rule, no log, or a broken collector (``simulation_result_analysed``).
- ``openaev-coverage-reporter`` writes the coverage report: prevention,
  detection and logging rates, the gaps still open and the gaps proven closed
  by a re-test (``retest_cycle``).
- The existing OpenAEV and remediation agents are connected by slug, never
  moved, renamed or changed: their chat, intents and the 14 dashboard and
  decay automations behave as before.

The findings data model and the logging validation are read when the
connected OpenAEV exposes them (feature-detected by the personas), never
required. The fleet is admin opt-in and off by default like every seeded
fleet (``SEEDED_FLEET_OPT_IN``, #9160): nothing runs, provisions or meters
quota until an administrator switches an assignment on. Launching a
simulation is its only gated step.
"""

from __future__ import annotations

from typing import Any

from app.agents.fleet_opt_in import REQUIRES_MODULES_KEY, SEEDED_FLEET_OPT_IN
from app.agents.gate_answered import gate_answered_assignment, gate_reminder_assignment
from app.agents.retest_end_of_run import (
    RETEST_CASE_GATE_RULE,
    RETEST_END_OF_RUN_RULE,
    RETEST_EXCLUDED_STEP_RULE,
    RETEST_RETIRED_INJECT_RULE,
    SIMULATION_FINISHED_RETEST_SETTLE_RULE,
)
from app.services.builtin_tool_wiring import seed_selection, sub_suite_functions
from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

ORCHESTRATOR = "openaev-detection-desk-orchestrator"
GAP_ANALYST = "openaev-coverage-gap-analyst"
COVERAGE_REPORTER = "openaev-coverage-reporter"
#: The loop's KQL-capable converter, reached from the desk (#5180).
RULE_CONVERTER = "opencti-detection-rule-converter"
#: The member that deploys a drafted rule through the EDR / XDR or SIEM it holds, under the gate
#: ctem.production_change (#5180): a gap with no case is deployed in the platform, never ticketed.
RULE_DEPLOYER = "ctem-remediation-coordinator"
FLEET_SLUG = "openaev-detection-desk"
FLEET_NAME = "Detection validation desk"

#: Shared state of the fleet: the open gaps, their root cause, rule and re-test.
STATE_KEY = "openaev:detection-desk:state"
#: Where the history list trimmed from STATE_KEY rolls (#4338).
STATE_ARCHIVE_KEY = f"{STATE_KEY}:history-archive"
#: The archive's own retention: max_chars under the soft limit (32,768), so fleet health never flags it
#: and an archive write drops its oldest items instead of growing (#4338).
STATE_ARCHIVE_RETENTION: dict[str, int] = {"max_chars": 24000}
#: The terminal condition the desk writes on its archive.
STATE_ARCHIVE_TERMINAL = "the desk is removed"
#: Work-item key prefix of the re-tests the fleet schedules for itself.
RETEST_PREFIX = "openaev:detection-desk:retest:"
#: Work-item key prefix of the remediation items (one per gap).
REMEDIATION_PREFIX = "openaev:detection-desk:gap:"
#: The key of one gap (#4380): what a person fixes, one detection on one host for one technique and
#: root cause; the inject and the simulation are evidence, so a new simulation never files a new card.
GAP_KEY_SHAPE = (
    f"{REMEDIATION_PREFIX} followed by the asset id, the ATT&CK technique id (T1059.001, upper case) "
    "and the root cause, colon-separated"
)
#: The work-item functions the Coverage Reporter holds (#3764): reads only, so the weekly report
#: checks each open gap against its live remediation and re-test items and never writes one.
REPORTER_WORK_ITEM_READS: tuple[str, ...] = ("list_work_items", "get_work_item")
#: One decision per asset and fix outside a case (#7329): the platform folds, the desk states the fix.
CASELESS_CARD_RULE = (
    "The item's payload carries asset_id, asset_name (the host name a person reads), technique, inject_id, "
    "simulation_id, root_cause, missing and, when a fix is known, remediation: the same words for every gap the "
    "same fix closes. The platform keeps one card per asset and fix: an answer saying Joined means the gap and its "
    "evidence were added to that open card, whose id is the gap's item_id. Several gaps with root cause unknown on "
    "one asset are one card."
)
#: The answer of a card that decides several gaps (#7329).
FOLDED_ANSWER_RULE = (
    "A remediation item whose payload lists gaps (#7329) is one answer for each gap it lists: apply it to every "
    "entry. Answered done, or deploy once deployed: create one re-test item per entry, keyed with that entry's "
    "ids, and write its retest_id on the entry of the same key. Declined: every listed key moves. "
)
#: The gate of a finished simulation (#7329): one with no inject measured nothing, so no model reads it. A
#: count OpenAEV does not give lets the run go ahead.
SIMULATION_HAS_INJECTS_CHECK: dict[str, Any] = {
    "tool": "get_openaev_exercise",
    "arguments": {"exercise_id": "{{payload._openaev_event.resource_id}}"},
    "condition": {"path": "$.injects", "none_in": [0]},
}
#: Work-item key prefix of the launch approvals the fleet files for a person (#1388).
LAUNCH_PREFIX = "openaev:detection-desk:launch:"
#: The lists of STATE_KEY a gap lives in (#4897): open until a re-test proves it closed; abandoned when
#: its remediation item was cancelled or declined; ``services/detection_desk_gap_reconcile.py`` reads them.
OPEN_GAPS = "open_gaps"
ABANDONED_GAPS = "abandoned_gaps"
#: How many abandoned gaps the state keeps.
ABANDONED_KEEP_LAST = 50
#: The mark of a gap whose re-test cannot run: its source scenario or simulation is gone (#4897).
RETEST_UNAVAILABLE = "retest_unavailable"
#: The one counter of the gaps a passing re-test closed (#6449), under ``counters`` of STATE_KEY.
COUNTERS = "counters"
CLOSED_BY_RETEST = "gaps_closed_by_retest"
#: The agent-fix proposals of the pairs that never ran (#6449), and their bound and archive.
PROPOSALS = "not_executed_proposals"
PROPOSALS_KEEP_LAST = 20
PROPOSALS_ARCHIVE_KEY = f"{STATE_KEY}:proposals-archive"
#: The one shape and write rule of the open gaps list (#4897): every prompt that writes it says so.
OPEN_GAPS_RULE = (
    f"The {OPEN_GAPS} list of shared state {STATE_KEY} holds one entry per gap: each entry carries key, the "
    f"gap key ({GAP_KEY_SHAPE}; a gap proposed on a CTEM case: the decision_key record_ctem_case_detection_gap "
    "answered, the case id before the asset; a configuration gap: its configuration item key), item_id (its remediation "
    "item), root_cause and, once due, retest_id; never another shape. Write it with set_shared_state "
    f'append_json {{"{OPEN_GAPS}": [...]}} and unique_by_json {{"{OPEN_GAPS}": "key"}}, change one entry with '
    f'update_json matched on its key, remove one with remove_json {{"{OPEN_GAPS}": [{{"key": ...}}]}}; never '
    "rewrite the list whole. A gap a passing re-test closes is removed and counted in the same "
    f'set_shared_state call: remove_json with increment_json {{"{COUNTERS}.{CLOSED_BY_RETEST}": 1}}, once per '
    "closed gap (the number of gaps when the call removes several); no other key counts closures."
)
#: The reconciliation of the open gaps (#4897), run before every weekly plan: a gap leaves the list
#: when its remediation can no longer close it, never only on a passing re-test.
RECONCILE_STEP = (
    f"First reconcile the {OPEN_GAPS} list: read every remediation and re-test item of the desk "
    f"(list_work_items correlation_key_prefix {REMEDIATION_PREFIX} and {RETEST_PREFIX}, every status). "
    "A gap whose remediation item is cancelled or declined (by a person, or by a CTEM case delete) leaves "
    f"{OPEN_GAPS} (remove_json on its key) for {ABANDONED_GAPS} (append_json with the reason and the date, "
    f"keep_last {ABANDONED_KEEP_LAST}); when a simulation observed it again after that cancel, re-file it once "
    "instead (create_work_item dedupe true, dedupe_by key, the new evidence). A gap whose remediation is done "
    "without a passing re-test whose re-test source (the scenario or simulation it re-runs) is not found in "
    "OpenAEV: re-plan the re-test against a rebuilt or equivalent scenario of the same technique and asset, "
    f"proposed as an approval keyed {LAUNCH_PREFIX} followed by that scenario id, a colon and the asset id "
    "(dedupe_by key, the gap key in its payload as gap_keys); when no such scenario can be built, mark the "
    f"entry {RETEST_UNAVAILABLE} with the reason (update_json on its key), never leave it silently open. An "
    "entry with no key is rewritten under its gap key (the asset, technique and root cause it names, or the "
    "key of the remediation item it names), and a second entry of the same gap is removed. The platform "
    "also reconciles the list every 10 minutes and refuses an entry with no gap key or no item_id (#5107): "
    f"{ABANDONED_GAPS} and the {RETEST_UNAVAILABLE} entries move to shared state "
    f"{STATE_KEY}:gaps-archive, read them there. A gap whose remediation item is done stays in "
    f"{OPEN_GAPS}, stamped remediated_at, while its re-test is due: its retest_id and result are recorded on "
    "that entry, and a passing re-run removes it; only a done gap with no re-test result after 30 days "
    "moves to remediated_gaps in the archive (#5119). A gap whose remediation card a person answered "
    "accept_unmet is no fix: the platform moves it to accepted_gaps in the archive (accepted as residual "
    "risk, by whom and when), never stamped remediated_at and with no re-test (#6130)."
)
#: What every item of the desk carries in its payload, so a CTEM case delete cancels it (#2389).
CASE_LINK_RULE = (
    "Every item you file names in its payload the simulation it comes from as simulation_id and, when a "
    "CTEM case launched or recorded that simulation, the case id as ctem_case_id."
)

#: Existing agents the fleet works with; connected, never members.
SHARED_AGENTS: tuple[str, ...] = (
    "openaev-assistant",
    "openaev-scenario-creator",
    "openaev-scenario-publisher",
    "openaev-payload-creator",
    "remediation-rule-type-detector",
    "remediation-splunk-rule-generator",
    "remediation-crowdstrike-rule-generator",
    "aev-detection-rules-generator",
    RULE_CONVERTER,
    RULE_DEPLOYER,
)

#: The verdicts of one expectation, from the strongest control to none.
VERDICTS: tuple[str, ...] = ("blocked", "detected", "logged", "missed")
#: The CTEM case functions the orchestrator holds (#2393): its gaps are proposed on the case.
CASE_TOOLS: tuple[str, ...] = ("get_ctem_case", "record_ctem_case_detection_gap")
#: The root causes the gap analyst can name.
#: ``no_platform``: no security platform of the type the expectation is scoped to
#: is registered, so the control cannot be measured here (#2378): a configuration
#: gap of the tenant, grouped per platform type, never a per-host remediation.
#: ``no_response``: the detection fired, only the prevention or response action is
#: missing (#5025), never filed as ``no_rule``.
ROOT_CAUSES: tuple[str, ...] = (
    "none",
    "no_rule",
    "no_log",
    "broken_collector",
    "matching_defect",
    "no_response",
    "no_platform",
    "unknown",
)
#: The key prefix of the one configuration item per tenant and expected platform
#: type a ``no_platform`` gap raises, followed by the platform type (e.g. SIEM).
CONFIGURATION_PREFIX = "openaev:detection-desk:gap:no-platform-"
#: The agent statuses of a pair whose payload never ran on the asset (#2380): such a pair
#: was not tested, so it is never a gap; it goes to ``not_executed`` and out of the coverage.
NOT_EXECUTED_STATUSES: tuple[str, ...] = ("AGENT_INACTIVE", "TIMEOUT", "ERROR", "ASSET_AGENTLESS", "OTHER")
#: The inject statuses of an execution that failed (#3987): out of the coverage like every
#: not executed pair, and also a fault someone must fix, so each one reaches an owner.
EXECUTION_FAILURE_STATUSES: tuple[str, ...] = ("ERROR", "TIMEOUT")
#: Work-item key prefix of the one execution-failure item per injector and asset (#3987, #5197, #5558).
#: The desk files it followed by the injector id, a colon and the case id (the simulation id when
#: the simulation validates no case); a payload naming the asset is keyed
#: ``<injector>:asset:<asset id>`` by the platform, so the same injector failing on the same asset
#: for another case joins the one item (its ``case_ids``). Items filed before carry the injector id
#: alone or the injector and the case; ``injector_of`` reads every shape.
EXECUTION_FAILURE_PREFIX = "openaev:detection-desk:execution-failure:"
#: The option keys of an execution-failure card (#4334): the platform releases the CTEM re-run gate
#: parked behind the item on either (``services/ctem/validation/execution_failure_link.py``); accept narrows it.
EXECUTION_FAILURE_FIXED = "fixed"
EXECUTION_FAILURE_ACCEPT = "accept"
#: The injector-wide accept (#5646): every inject of the injector leaves the case's re-run, not only the
#: failed ones. ``accept`` alone excludes the failed steps (the fault's ``failed_inject_ids``).
EXECUTION_FAILURE_ACCEPT_INJECTOR = "accept_injector"
#: The third option (#4591): the repair goes to the owner of the implant or EDR integration and the
#: card keeps waiting (``keeps_waiting``), the re-run gate parked, until the answer is fixed. It is the
#: recommendation at filing of an executor fault: the fault was just seen, so it is never fixed yet.
#: Its effect names the target in words (the injector or integration as OpenAEV shows it, #5724).
EXECUTION_FAILURE_ROUTE = "route"
#: Run the failed step again (#7551), an executor fault only: the failed steps join the question of the case's
#: re-run gate. Nothing runs on this answer alone; the person approves the re-run on that gate.
EXECUTION_FAILURE_RETRY = "retry"
#: The payload key saying why a retry can work now, and its values: the only ground to recommend ``retry``.
RETRY_EVIDENCE_KEY = "retry_evidence"
RETRY_LATER_STEP_RAN = "later_step_ran"
RETRY_TRACE_ASKS = "trace_asks_relaunch"
RETRY_EVIDENCE: tuple[str, ...] = (RETRY_LATER_STEP_RAN, RETRY_TRACE_ASKS)
#: The option of a payload fault (#5724): the desk applies the payload change it drafted (the fault's
#: ``payload_change``) under ``ctem.production_change``, then completes the fault, which gives the case's
#: re-run gate its card back on the corrected payload. Recommended for a payload fault.
EXECUTION_FAILURE_REPAIR_PAYLOAD = "repair_payload"
#: The payload key of an execution fault saying what failed (#5724): the executor (injector, agent, EDR
#: integration, capacity) or the payload's own content (command, arguments, run-as account, port, path).
FAULT_KIND_KEY = "fault_kind"
FAULT_KIND_EXECUTOR = "executor"
FAULT_KIND_PAYLOAD = "payload"
FAULT_KINDS: tuple[str, ...] = (FAULT_KIND_EXECUTOR, FAULT_KIND_PAYLOAD)
#: The payload key of a payload fault carrying the drafted change (#5724): payload_id, payload_name,
#: change (the exact change) and rollback (how to put the payload back).
PAYLOAD_CHANGE_KEY = "payload_change"
#: #5945: OpenAEV saves a content change of a local payload as a new payload version with its own
#: action, and every inject keeps the old one. A payload repair moves the scenario injects to the new
#: version (``repoint_injects``) and counts as applied only on the tool's verified line.
PAYLOAD_REPAIR_REPOINT_RULE = (
    "The payload update is called with repoint_injects=true (manage_openaev_threat_arsenal action update): "
    "when OpenAEV saves the change as a new payload version, every scenario inject of the old version, "
    "the case's included, is moved to it and read back. The repair is applied only when the answer is "
    "'Repoint verified:' and lists the case's failed injects moved, or when the answer keeps the same "
    "action id (the payload was edited in place, nothing to move). On "
    "'Repoint NOT verified:', or a case inject not listed moved, the repair is not applied: say so with "
    "the inject and its outcome, never 'repair applied'."
)
#: #5724: an execution fault is classified before it is filed, and a payload fault is repaired by the
#: loop under its production-change gate, never sent to a person as a repair with no owner.
EXECUTION_FAULT_KIND_RULE = (
    f"Classify each execution failure from its trace message and write it in the item payload as "
    f"{FAULT_KIND_KEY}: {FAULT_KIND_EXECUTOR} when the injector, the agent or implant, the EDR integration "
    "or its capacity failed (agent offline, queue saturated, implant not started, integration refused), "
    f"{FAULT_KIND_PAYLOAD} when the payload's own content failed on the asset (its command, arguments, run-as "
    "account, port, file path). A payload fault is repaired by the loop, never routed to a person: have the "
    "openaev-payload-creator draft the payload update (the payload id and name as OpenAEV shows them, the "
    "exact change, and the rollback that puts the payload back), and write it in the payload as "
    f"{PAYLOAD_CHANGE_KEY} with payload_id, payload_name, change and rollback. The update is the gate "
    "ctem.production_change; whether it waits follows the fleet's autonomy level and pins. When it does not "
    "wait, have the payload updated now (read back), file no execution-failure item for it, and add a note on "
    "the case's re-run gate naming the payload, the change and the rollback, so the re-run executes the "
    f"corrected payload. {PAYLOAD_REPAIR_REPOINT_RULE} A repair not applied files the execution-failure "
    f"item instead. When it waits, the execution-failure item is that decision: its options are "
    f"{EXECUTION_FAILURE_REPAIR_PAYLOAD} (the drafted change is applied, then the case re-runs on the corrected "
    f"payload), {EXECUTION_FAILURE_FIXED}, {EXECUTION_FAILURE_ACCEPT} and {EXECUTION_FAILURE_ACCEPT_INJECTOR}, "
    f"recommending {EXECUTION_FAILURE_REPAIR_PAYLOAD}, and its context carries the drafted change word for "
    f"word. An executor fault keeps {EXECUTION_FAILURE_ROUTE}, whose label or effect names the target in words "
    "(the injector or integration as OpenAEV shows it) and whose context says so when an open product fault "
    f"matches it; never a {EXECUTION_FAILURE_ROUTE} option that names no target."
)
#: The option of a gap card whose rule a member can deploy (#5180): the deploy is the gate.
GAP_DEPLOY = "deploy"
#: A no_rule gap with no CTEM case (#5180, 12 Dec 2026): when a member holds the EDR / XDR or SIEM of
#: the rule's platform, the rule is deployed alert-only under ctem.production_change and re-tested in
#: the platform; no ticket. Only a gap no member can deploy keeps the card a person answers.
CASELESS_DEPLOY_RULE = (
    "A no_rule gap with no case whose drafted rule a member of the fleet can deploy (the Fleet sources "
    "block names a member holding an EDR / XDR or SIEM of the rule's platform) is deployed in the platform, "
    f"never ticketed: delegate the deploy to the {RULE_DEPLOYER}, which deploys it alert-only (a detection, "
    "never prevention or blocking), reads it back and returns the rule ids the integration gave and the "
    "rollback (what to delete, by id). The deploy is the gate ctem.production_change; whether it waits "
    "follows the fleet's autonomy level and pins. When it waits, the gap item is that decision: needs_human "
    f"with an ask card whose options are {GAP_DEPLOY} (the rule is deployed alert-only, then re-tested), "
    f"accept_unmet and declined, recommending {GAP_DEPLOY}. When it does not wait, deploy now. The gap "
    "item carries the drafted rule's exact text in its payload as rule_draft, and the deploy brief "
    "carries that text verbatim, never a pointer to the task or run that drafted it (#5453). Once "
    "deployed, note the rule ids and the rollback on the gap item and create its re-test item keyed "
    f"{RETEST_PREFIX} followed by the same ids, owned by you, with rule_ids and rollback in its payload. A "
    "deploy that returns no rule id (a read-only binding, no deploy tool) is said on the item, which keeps "
    "the card a person answers."
)
#: #7546: the same deploy for a gap on a CTEM case, filed by the case tool under ctem.production_change.
CASE_DEPLOY_RULE = (
    "A no_rule gap on a CTEM case whose drafted rule a member of the fleet can deploy (same test) is a "
    "production change too, never a person's fix: propose it with record_ctem_case_detection_gap with "
    f"rule_draft (the exact rule) and recommendation {GAP_DEPLOY}. The tool reads the gate "
    "ctem.production_change; only its answer allows a deploy. It answers apply_now: delegate the deploy of "
    f"exactly the rule_draft it returns to the {RULE_DEPLOYER} (alert-only, read back), record it with action "
    "answer, outcome deployed, rule_id, evidence (what was read back) and rollback, and create the one "
    f"re-test item keyed {RETEST_PREFIX} followed by the same ids, with rule_ids and rollback in its payload. "
    f"It files or joins a decision instead: that card offers {GAP_DEPLOY}, and nothing is deployed before a "
    "person answers it. No member can deploy the rule: propose the gap without that recommendation; its card "
    "asks the person whether the rule is now deployed."
)
#: #5649: a change is checked applicable before its gate, so nobody approves a change the platform
#: refuses; a refused change never becomes a card, at any autonomy level.
APPLICABILITY_RULE = (
    "Before a production change on a rule is proposed or deployed, have the "
    f"{RULE_DEPLOYER} check it applicable with the rule tool's validate true (for Defender, "
    "create_defender_detection_rule or update_defender_detection_rule): an Applicable answer goes "
    "through the gate as written; an Error answer is never offered to a person and never filed as a "
    "decision, a gap card or an option: redraft the change within the limits it names (fewer dynamic "
    "properties, the missing column projected, an alert-only rule instead of a response action) and "
    "check it again, or, when no response action can apply (a process kill, a file action whose only "
    "target is a signed system binary), propose the gap without response_action and note the reason "
    "on its item, one note, never a second card on the same change."
)
#: #5530: the decision key of a production change on one detection rule (``ctem_cases``
#: ``PRODUCTION_CHANGE_RULE_PREFIX``): one decision per rule, whatever the techniques and cases.
RULE_CHANGE_PREFIX = "ctem:production-change:rule:"
#: The option of that decision: the response action is applied through the gate, then re-tested.
GAP_APPLY = "apply"
#: #5659: a collector miss is never a person's card. One sentence of the simulation-finished prompt.
PRODUCT_DEFECT_RULE = (
    "A matching_defect or broken_collector gap (the collector scored the inject missed) is never a person's "
    "card: read the detection from the security platform directly (the alert carrying the inject's run key, on "
    "the device, in the inject's time window) and propose it with evidence naming that alert and the "
    "collector's score of the simulation (e.g. 'edr alert 42; collector 1/4'): the case records it detected "
    "with that source and one product defect event, no item; no such alert found, propose it as no_rule or no_log instead. Gaps of one asset sharing a root cause "
    "and a remediation are one card: write the remediation once, word for word, for each of them."
)
#: A no_response gap (#5530, 14 Dec 2026): the detection fired, the fix is one bounded change on the
#: existing rule. The loop proposes it itself under ctem.production_change; a person is asked only at
#: that gate, once per rule, never a per-technique card asking for a prevention or response action.
NO_RESPONSE_CHANGE_RULE = (
    "A no_response gap whose existing detection rule a member of the fleet can change (the Fleet sources "
    "block names a member holding the EDR / XDR or SIEM of the rule) is a production change on that rule, "
    "never a person's fix: propose it with record_ctem_case_detection_gap with rule_id (the id of the "
    "detection rule that fired) and response_action (the one response or prevention action to add). The "
    "tool files no gap card: when the gate ctem.production_change does not wait it answers apply_now, and "
    f"you delegate the change to the {RULE_DEPLOYER} at once; when it waits it files or joins the one "
    f"decision of that rule, keyed {RULE_CHANGE_PREFIX} followed by the rule id, with the options "
    f"{GAP_APPLY}, accept_unmet and declined, recommending {GAP_APPLY}: several techniques or cases "
    "needing a change on the same rule are one decision (its payload lists them as changes), never two. "
    f"The {RULE_DEPLOYER} adds the action, reads it back and returns the rollback (remove the action); "
    "note the rollback on the decision and create one re-test item per gap it lists. No member holds the "
    "rule's platform, or no rule id is known: propose the gap without rule_id, and its card is the one a "
    "person answers. The response action proposed is one the platform can apply: checked as below "
    "before the proposal, never a process kill and never a file action on a signed system binary."
)
#: #6100: a defect found on another rule while settling a gap is that rule's own production change, never
#: only a sentence of the gap's card (which accept_unmet, a fold or a re-file would then lose).
RULE_DEFECT_RULE = (
    "A defect found on another detection rule while settling a gap (its alerts append to an old resolved "
    "alert so its title needs a per-run key, its grouping, its query) is that rule's own production change, "
    "never only text in a gap's remediation or card: when a member can change that rule, file it with "
    "record_ctem_case_detection_gap action rule_change, with the case_id, rule_id (the defective rule), "
    "remediation (the change, alert-only) and rollback; it files or joins the one decision of that rule, "
    f"keyed {RULE_CHANGE_PREFIX} followed by the rule id (apply, accept_unmet, declined), and a gap's "
    "answer, fold or re-file never ends it. The gap's own remediation may point to that decision."
)
#: #6052: the one production change decision of an endpoint prevention control (the tool's
#: ``PRODUCTION_CHANGE_CONTROL_PREFIX``): one decision per control, whatever the techniques and cases.
CONTROL_CHANGE_PREFIX = "ctem:production-change:control:"
#: A no_response gap whose fix is an endpoint prevention control (#6052, 17 Dec 2026): no response action
#: on the rule applies, so the loop proposes the control itself under ctem.production_change.
NO_RESPONSE_CONTROL_RULE = (
    "A no_response gap whose fix is an endpoint prevention control, not a response action on the rule "
    "that fired (a signed binary, a network tunnel), is a production change on that control when a member "
    "of the fleet holds its platform: propose it with record_ctem_case_detection_gap with prevention_change "
    "(kind: indicator for an EDR custom indicator such as a Defender one, network_block for a network "
    "protection or web block, attack_surface_rule for an ASR rule, firewall_rule; values: the indicator "
    "values or rule ids; action (Block); scope; expiration; rollback: delete the indicator by id or revert the "
    "policy). The tool files no gap card: apply_now means you delegate it to the member holding the "
    "platform at once; else it files or joins the one decision of that control, keyed "
    f"{CONTROL_CHANGE_PREFIX}, recommending {GAP_APPLY}. Only a control no member can apply stays a "
    "person's card, recommending accept_unmet unless a person must act."
)

_TARGETS = ["xtm_one", "dev"]

#: One coverage rate (#3763): a control no executed expectation measured has an empty
#: denominator and answers null, so it never reads as a measured 0%.
_RATE: dict[str, Any] = {
    "type": ["number", "null"],
    "description": (
        "0 to 100. null when no executed pair carried an expectation of this control (empty "
        "denominator); 0 only when measured and none met."
    ),
}
#: The denominators behind the rates (#3763), so a reader can weigh each one.
_MEASURED: dict[str, Any] = {
    "type": "object",
    "description": "Expectations measured per control (prevention, detection, logging): each rate's denominator.",
    "additionalProperties": {"type": "integer"},
}

_GAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "simulation": {"type": "string", "description": "The OpenAEV simulation analysed (name and id)."},
        "gaps": {
            "type": "array",
            "description": (
                "One entry per inject and asset whose payload ran and whose strongest control is not "
                "'blocked'. A pair whose payload never ran goes to not_executed, never here."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "technique": {"type": "string", "description": "The ATT&CK technique of the inject."},
                    "asset": {"type": "string", "description": "The asset or asset group targeted."},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "missing": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["prevention", "detection", "logging"]},
                        "description": "The controls that failed.",
                    },
                    "root_cause": {"type": "string", "enum": list(ROOT_CAUSES)},
                    "evidence": {"type": "string", "description": "What in OpenAEV supports the verdict."},
                    "rule_target": {
                        "type": "string",
                        "description": "The security platform a detection rule is owed for, when one is.",
                    },
                },
                "required": ["technique", "asset", "verdict", "missing", "root_cause", "evidence"],
            },
        },
        "not_executed": {
            "type": "array",
            "description": "One entry per inject and asset whose payload never ran on the asset: not tested, no gap.",
            "items": {
                "type": "object",
                "properties": {
                    "technique": {"type": "string", "description": "The ATT&CK technique of the inject."},
                    "asset": {"type": "string", "description": "The asset or asset group targeted."},
                    "status": {"type": "string", "enum": list(NOT_EXECUTED_STATUSES)},
                    "evidence": {"type": "string", "description": "What in OpenAEV shows the payload did not run."},
                },
                "required": ["technique", "asset", "status", "evidence"],
            },
        },
        "execution_failures": {
            "type": "array",
            "description": (
                "One entry per inject whose execution ended in ERROR or TIMEOUT, with or without "
                "expectations: a fault to fix, never a gap and never in the coverage."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "inject": {"type": "string", "description": "The inject name and id."},
                    "inject_id": {"type": "string", "description": "The OpenAEV id of the inject that failed."},
                    "injector": {
                        "type": "string",
                        "description": "The injector id, else the inject contract id: the key of its item.",
                    },
                    "status": {"type": "string", "enum": list(EXECUTION_FAILURE_STATUSES)},
                    "trace": {"type": "string", "description": "The execution trace message OpenAEV recorded."},
                    "asset_id": {
                        "type": "string",
                        "description": "The OpenAEV id of the asset the inject failed on: with the injector, the key of its item.",
                    },
                },
                "required": ["inject", "injector", "status", "trace"],
            },
        },
        "coverage": {
            "type": "object",
            "description": (
                "Share of expectations met in this simulation, 0 to 100, over the pairs whose payload ran "
                "and the expectations that can be measured: not_executed pairs are left out of the "
                "denominators, and no_platform expectations are left out and counted apart in 'unmeasurable'."
            ),
            "properties": {
                "prevention": dict(_RATE),
                "detection": dict(_RATE),
                "logging": dict(_RATE),
                "measured": _MEASURED,
                "unmeasurable": {
                    "type": "object",
                    "description": (
                        "no_platform expectations per control (prevention, detection, logging): "
                        "no registered security platform of the expected type."
                    ),
                    "additionalProperties": {"type": "integer"},
                },
            },
        },
        "silent_collectors": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Collectors with no result for this simulation or none for weeks.",
        },
        "missing_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["simulation", "gaps", "not_executed", "execution_failures", "missing_context"],
}

_REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "The coverage in one sentence."},
        "period": {"type": "string", "description": "The period covered, e.g. the last 7 days."},
        "coverage": {
            "type": "object",
            "description": (
                "Share of expectations met over the period, 0 to 100, per control. Every rate is "
                "answered: a number when measured, null when nothing measured it."
            ),
            "properties": {
                "prevention": dict(_RATE),
                "detection": dict(_RATE),
                "logging": dict(_RATE),
                "measured": _MEASURED,
            },
            "required": ["prevention", "detection", "logging"],
        },
        "closed_gaps": {
            "type": "array",
            "description": "Gaps proven closed by a re-test since the last report; each counts once.",
            "items": {"type": "string"},
        },
        "open_gaps": {
            "type": "array",
            "description": "Open gaps whose remediation item is live (open, claimed, in progress or blocked).",
            "items": {"type": "string"},
        },
        "gaps_item_not_live": {
            "type": "array",
            "description": "Open gaps whose remediation item is cancelled, or done without a passing re-test.",
            "items": {"type": "string"},
        },
        "gaps_without_item": {
            "type": "array",
            "description": "Open gaps with no remediation item at all.",
            "items": {"type": "string"},
        },
        "accepted_risks": {
            "type": "array",
            "description": (
                "Gaps a person accepted as residual risk (accept_unmet), counted apart from the fixes "
                "awaiting a re-test; never an open gap."
            ),
            "items": {"type": "string"},
        },
        "silent_collectors": {"type": "array", "items": {"type": "string"}},
        "missing_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "headline",
        "coverage",
        "closed_gaps",
        "open_gaps",
        "gaps_item_not_live",
        "gaps_without_item",
        "missing_context",
    ],
}

_RUN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "simulations_planned": {"type": "array", "items": {"type": "string"}},
        "simulations_analysed": {"type": "array", "items": {"type": "string"}},
        "gaps_open": {"type": "array", "items": {"type": "string"}},
        "rules_drafted": {"type": "array", "items": {"type": "string"}},
        "remediation_items": {"type": "array", "items": {"type": "string"}},
        "execution_failure_items": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The execution-failure items filed or noted for injects in ERROR or TIMEOUT.",
        },
        "retests": {"type": "array", "items": {"type": "string"}},
        "approval_items": {"type": "array", "items": {"type": "string"}},
        "missing_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "missing_context"],
}

_NO_MEMORY = {
    "memory_short_term_enabled": False,
    "memory_medium_term_enabled": False,
    "memory_persistent_enabled": False,
    "memory_user_enabled": False,
}

_ROLE_BASE: dict[str, Any] = {
    "output_format": "json",
    "disable_chat": True,
    "temperature": 0.2,
    "platform_targets": _TARGETS,
    "handover_agent_slugs": [],
    "handover_type_slugs": {},
    **_NO_MEMORY,
}

_DELEGATES = (
    GAP_ANALYST,
    COVERAGE_REPORTER,
    "openaev-scenario-creator",
    "openaev-scenario-publisher",
    "openaev-payload-creator",
    # Deploys a caseless gap's rule alert-only under ctem.production_change (#5180).
    RULE_DEPLOYER,
)
_CONSULTS = (
    "remediation-rule-type-detector",
    "remediation-splunk-rule-generator",
    "remediation-crowdstrike-rule-generator",
    "aev-detection-rules-generator",
    # KQL for Microsoft Defender and Sentinel, Elastic and the other converted languages (#5180).
    RULE_CONVERTER,
)

DETECTION_DESK_AGENTS: list[dict[str, Any]] = [
    {
        "slug": ORCHESTRATOR,
        "persona": ORCHESTRATOR,
        "name": "Detection Orchestrator",
        "description": (
            "Orchestrates the detection validation desk: plans OpenAEV simulations against the "
            "organization's assets, sorts every prevention, detection and logging gap, drafts the "
            "missing detection rules, raises the remediation and re-tests until the gap is closed."
        ),
        "icon": "ShieldCheck",
        "output_format": "json",
        "output_schema": _RUN_SCHEMA,
        # A run orchestrator (JSON run schema): driven by its assignments, never a chat.
        "disable_chat": True,
        "max_iterations": 150,
        "temperature": 0.2,
        "tags": ["builtin", "openaev", "detection", "fleet", "detection-desk"],
        "platform_targets": _TARGETS,
        # The case subset (#2393): read the case, propose the desk's gaps on it; nothing else of ctem.
        # The inventory reads the persona cites (list_primary_assets, search_software), no write (#5222).
        **seed_selection(
            sub_suites=("work_items", "shared_state", "generate_file"),
            allowed={"ctem": list(CASE_TOOLS), "inventory": list(INVENTORY_QUERY_TOOLS)},
        ),
        "integration_template_bindings": ["openaev"],
        "handover_agent_slugs": [*_DELEGATES, *_CONSULTS],
        "handover_type_slugs": {**{s: "delegate" for s in _DELEGATES}, **{s: "consult" for s in _CONSULTS}},
        **_NO_MEMORY,
    },
    {
        **_ROLE_BASE,
        "slug": GAP_ANALYST,
        "persona": GAP_ANALYST,
        "name": "Coverage Gap Analyst",
        "description": (
            "Sorts the results of one OpenAEV simulation into blocked, detected, logged and missed, "
            "names the root cause of each gap: no rule, no log or a broken collector, and lists apart "
            "the pairs whose payload never ran."
        ),
        "icon": "ScanSearch",
        "output_schema": _GAP_SCHEMA,
        "tags": ["builtin", "openaev", "detection", "fleet"],
        "builtin_tool_ids": [],
        "integration_template_bindings": ["openaev"],
    },
    {
        **_ROLE_BASE,
        "slug": COVERAGE_REPORTER,
        "persona": COVERAGE_REPORTER,
        "name": "Coverage Reporter",
        "description": (
            "Writes the coverage report of the desk: prevention, detection and logging rates, the "
            "gaps still open and the gaps proven closed by a re-test."
        ),
        "icon": "Gauge",
        "output_schema": _REPORT_SCHEMA,
        "tags": ["builtin", "openaev", "detection", "fleet"],
        # shared_state: the open gaps it reports are read from openaev:detection-desk:state (#1631).
        # work_items, read only (#3764): each open gap is checked against its live remediation and
        # re-test items; the reporter never creates, updates, claims or completes one.
        **seed_selection(
            sub_suites=("generate_file",),
            allowed={"coordination": [*REPORTER_WORK_ITEM_READS, *sub_suite_functions("shared_state")]},
        ),
        "integration_template_bindings": ["openaev"],
    },
]

_COMMON = {
    "agent_slug": ORCHESTRATOR,
    **SEEDED_FLEET_OPT_IN,
    # Every automation of this desk is about OpenAEV (#7339).
    REQUIRES_MODULES_KEY: ("openaev",),
    "ai_label": False,
    "notify_on_complete": False,
    "show_in_digest": True,
    "max_iterations": 150,
    "timeout_seconds": 1800,
}

DETECTION_DESK_ASSIGNMENTS: list[dict[str, Any]] = [
    {
        **_COMMON,
        "name": "Simulation finished",
        "description": (
            "An OpenAEV simulation ended: sort its results, find the root cause of each gap, draft "
            "the missing detection rules and raise the remediation."
        ),
        "trigger_type": "integration_event",
        "trigger_config": {
            "provider": "openaev",
            "event": "simulation_finished",
            "provision": {
                "fleet": FLEET_NAME,
                "purpose": "Finished simulations",
                "events": ["simulation_finished"],
            },
        },
        "activation_check": SIMULATION_HAS_INJECTS_CHECK,
        "prompt": (
            "An OpenAEV simulation finished; the trigger information below names it.\n"
            "Run one analysis of the detection desk loop: delegate the sorting of its results to the "
            "Coverage Gap Analyst, draft a detection rule for each gap whose root cause is a missing "
            "rule, and propose each gap on the CTEM case the simulation validates with "
            "record_ctem_case_detection_gap (validation_provider openaev, the simulation id, the inject, "
            f"asset and technique, the gap's missing controls as missing, decision_key {GAP_KEY_SHAPE}; "
            "for no_response and no_rule also control, the control the fix applies (rule or action and its "
            "product), and control_scope, the device it applies to or tenant-wide, shown on the card's Done option; "
            "a no_response gap with no applicable prevention or response action passes no control, the unmet "
            "controls as missing and recommendation accept_unmet, never the gap's own label as control): "
            "it lists the gap on the case and files its decision with payload.ctem_case_id; a gap already "
            "open (the answer says deduplicated) gets this simulation as evidence on its one item, never a "
            "second one; an answer recorded accepted_residual (a person accepted every missing control as "
            "unmet) files nothing for that gap. A copy of a case's validation scenario counts as that "
            "case: the answer names it; an answer saying the case is closed files no item. A simulation "
            "with no case: propose it the same way first (it answers accepted_residual or No case), then "
            f"on No case raise one remediation work item per gap, keyed {GAP_KEY_SHAPE} (create_work_item "
            "dedupe true, dedupe_by key; a deduplicated answer gets a note naming this simulation, the "
            f"inject and the evidence, never a second item), owned by you. {CASELESS_CARD_RULE} "
            f"{CASELESS_DEPLOY_RULE} {CASE_DEPLOY_RULE} {NO_RESPONSE_CHANGE_RULE} {RULE_DEFECT_RULE} "
            f"{NO_RESPONSE_CONTROL_RULE} "
            f"{APPLICABILITY_RULE} {PRODUCT_DEFECT_RULE} Any other "
            "such gap is needs_human with an ask card: a person makes the fix, except a no_platform gap. A "
            "no_platform gap is a configuration gap, never a per-host remediation: group them into at "
            "most one configuration item per expected platform type, keyed "
            f"{CONFIGURATION_PREFIX} followed by the platform type (dedupe on that key, so a later "
            "simulation adds to it), owned by you, needs_human with an ask card (register a security "
            "platform of that type, or accept that the control is not measured). When the "
            f"simulation is itself a re-test (a {RETEST_PREFIX} item names it), close each gap it "
            f"proves closed (remove_json on its key from {OPEN_GAPS}). "
            + SIMULATION_FINISHED_RETEST_SETTLE_RULE
            + " Every gap this simulation leaves open "
            f"is recorded in {OPEN_GAPS}: {OPEN_GAPS_RULE} An inject whose execution failed is a fault to "
            "fix, never a gap and never a coverage figure: for the injects the analyst lists in execution_failures (status ERROR or "
            "TIMEOUT), even when the simulation measured no expectation, raise at most one work item per "
            f"injector and asset, keyed {EXECUTION_FAILURE_PREFIX} followed by the injector id, a colon and "
            "the CTEM case id the simulation validates (the simulation id when it validates no case), with "
            "the asset the inject failed on in its payload as asset_id (the platform keys the item by "
            "injector and asset) "
            "(create_work_item dedupe true, dedupe_by key), owned by you, needs_human with an ask card. "
            f"{EXECUTION_FAULT_KIND_RULE} The card of an executor fault has the options "
            f"{EXECUTION_FAILURE_ROUTE} (keeps_waiting true: the repair goes to the owner of the injector "
            "or EDR integration the card names in words; this card stays open and the case's re-run stays "
            f"parked until the answer is {EXECUTION_FAILURE_RETRY} or {EXECUTION_FAILURE_FIXED}), "
            f"{EXECUTION_FAILURE_RETRY} (run the failed step again: the platform adds the failed steps to the "
            "question of the case's re-run gate, writes the effect, and nothing runs until a person approves that "
            f"gate), {EXECUTION_FAILURE_FIXED} (answer only once "
            "the repair is done: the case's re-run is asked, the failed steps included), "
            f"{EXECUTION_FAILURE_ACCEPT} (the re-run excludes the failed steps only, and the controls "
            "they measure stay unmeasured for this case's validation; its effect states how many enabled "
            "injects of the case scenario it removes, and 'nothing left to run' when that is all of them) and "
            f"{EXECUTION_FAILURE_ACCEPT_INJECTOR} (the re-run excludes every inject of this injector; its effect "
            "states how many), carrying each inject name, its "
            "status and the execution trace message, the ids of the failed injects as the simulation shows "
            "them in the payload as failed_inject_ids, the simulation id as simulation_id and the case "
            "scenario id as scenario_id (OpenAEV copies the scenario's injects into the simulation with new "
            "ids: the platform resolves each failed simulation inject to its scenario inject, keeps the "
            "simulation ids in failed_simulation_inject_ids, and offers no accept of the failed step it cannot "
            "find in the scenario), the ids of the scenario's enabled injects on this injector as "
            "injector_inject_ids, read from the injector of every enabled scenario inject (never one left "
            "unread; the platform recomputes it from the scenario when it can, and excludes exactly those on "
            "the case's re-run gate), the ids of "
            "the case scenario's enabled injects as scenario_inject_ids (the platform counts on the card what "
            "each accept removes and what is left), and the "
            "injector's name as OpenAEV shows it in the "
            "payload as injector_name (the platform names the injector in words on the card, never by id). "
            "The fault was just seen, so it is not repaired: for an executor fault "
            f"recommend {EXECUTION_FAILURE_ROUTE}, never {EXECUTION_FAILURE_FIXED} (the platform rewrites "
            f"a {EXECUTION_FAILURE_FIXED} recommendation at filing). Recommend {EXECUTION_FAILURE_RETRY} instead, "
            f"and write {RETRY_EVIDENCE_KEY} in the payload, only on evidence read in this simulation: "
            f"{RETRY_LATER_STEP_RAN} when a later step executed on the same asset through the same injector after "
            f"the failure, {RETRY_TRACE_ASKS} when the OpenAEV trace itself asks to relaunch the inject; quote that "
            f"evidence in the context. An agent still offline, or a fault that only looks temporary, keeps "
            f"{EXECUTION_FAILURE_ROUTE} and no {RETRY_EVIDENCE_KEY}. Write the asset's name as asset_name in the "
            "payload. A fault with no case, or whose failed step is not found in the case scenario, has no "
            f"{EXECUTION_FAILURE_RETRY} option; for a payload fault recommend "
            f"{EXECUTION_FAILURE_REPAIR_PAYLOAD}. "
            "A failure already filed on the same asset (the answer says deduplicated) gets a note naming "
            "this simulation, the inject, its status and its trace, never a second item. The same "
            "injector failing on the same asset for another case is the same fault: the platform joins "
            "that case to the open item (its payload lists every case hit in case_ids, the answer's "
            "execution_failure_link names the case joined) and parks that case's re-run gate behind it, "
            "so one answer releases the re-run of every case. The case's re-run gate (ctem:validation: "
            "followed by the case id) is the only re-run decision: never file a needs_human re-run card of "
            "your own for a case; add a note on that gate instead. When the simulation validates a "
            "CTEM case, the item's payload also names it as case_id, so its card opens the case, and "
            "the platform links it to the case: the create answer's execution_failure_link says which "
            "link was made. When a re-run gate of the case waits, the gate waits on this item and the "
            "item's payload names it as ctem_validation_gate_id: say in its context that the case's "
            "re-run waits on this answer. When none waits (the payload says ctem_next_validation_waits "
            "and carries no ctem_validation_gate_id), say instead that the case's next validation will "
            "wait on this answer; never claim a waiting re-run. No "
            f"inject failed: no execution-failure item. {CASE_LINK_RULE} Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Weekly validation plan",
        "description": (
            "Every Monday, the simulations to run this week from the threat arsenal against the "
            "organization's assets, and the health of the collectors."
        ),
        "trigger_type": "schedule",
        "trigger_config": {"cron": "0 6 * * 1"},
        "prompt": (
            f"Weekly validation plan. {RECONCILE_STEP} {OPEN_GAPS_RULE} Then read the organization context, "
            f"the reconciled {OPEN_GAPS} of shared state {STATE_KEY} and the OpenAEV threat arsenal. Have the "
            "scenarios that cover the techniques with no recent result built or reused against the primary assets, and propose each "
            f"launch as an approval keyed {LAUNCH_PREFIX} followed by the scenario id: a launch waits "
            "for a person. Check every collector for results in "
            "the last 14 days and name the silent ones. Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Weekly coverage report",
        "description": "Every Friday, prevention, detection and logging coverage with the gaps open and closed.",
        "trigger_type": "schedule",
        "trigger_config": {"cron": "0 8 * * 5"},
        "prompt": (
            "Weekly coverage report. Delegate to the Coverage Reporter the report of the last 7 days: "
            "the prevention, detection and logging rates (a rate no executed expectation measured is "
            "null, never 0), the gaps still open with their root cause, each checked against its live "
            "remediation item (live, cancelled or done without a passing re-test, or none), and the "
            "gaps proven closed by a re-test. Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Re-test due",
        "description": "A remediation is done: re-run the simulation that found the gap and close it on proof.",
        "trigger_type": "work_item",
        "trigger_config": {"correlation_prefix": RETEST_PREFIX},
        "prompt": (
            "A re-test is due for the gap in the work item below. "
            + RETEST_CASE_GATE_RULE
            + " Otherwise (a gap with no case, or a step the case gate approved) propose the re-run of the "
            "simulation (or the atomic test) that found it as an approval keyed "
            f"{LAUNCH_PREFIX} followed by the scenario id, a colon and the asset id, with "
            "dedupe_by key and the re-test item id, gap key and injects to re-run in its payload as retest_ids, "
            "gap_keys and inject_ids: a launch waits for a person, and one approval covers every gap of that "
            "scenario and asset (a re-test filed while it waits joins it; the answer says so). When the "
            "scenario or simulation to re-run is not found in OpenAEV, propose instead the re-run of a rebuilt "
            "or equivalent scenario of the same technique and asset under the same approval key shape, or, "
            f"when none can be built, mark the gap's entry {RETEST_UNAVAILABLE} with the reason: never leave it "
            f"silently open. Record the re-test on the gap's entry of {OPEN_GAPS} (retest_id; update_json on its "
            f"key). {OPEN_GAPS_RULE} The gap closes only when the re-run result shows the control. "
            + RETEST_RETIRED_INJECT_RULE
            + " The launch approval card states it for every inject it names: replaced on the day and "
            "the successor proposed instead, or the recorded reason a step is disabled. "
            + RETEST_EXCLUDED_STEP_RULE
            + " "
            + RETEST_END_OF_RUN_RULE
            + " Answer with the run JSON."
        ),
    },
    # The CTEM loop's reminder on a gate decision this desk owns (#5969).
    gate_reminder_assignment(_COMMON, inherit_switch_from="Simulation finished"),
    gate_answered_assignment(
        _COMMON,
        prefixes=(
            LAUNCH_PREFIX,
            REMEDIATION_PREFIX,
            EXECUTION_FAILURE_PREFIX,
            RULE_CHANGE_PREFIX,
            CONTROL_CHANGE_PREFIX,
        ),
        inherit_switch_from="Simulation finished",
        description=(
            "A person answered a launch approval, a remediation or an execution failure: launch the "
            "simulation or schedule the re-test, or record the decision."
        ),
        apply=(
            f"A launch ({LAUNCH_PREFIX}) approved: launch exactly the simulation the approval named, once, with "
            "every inject its payload lists as inject_ids (inject_list_incomplete set: without inject_ids, the whole "
            "scenario, so no re-test is left out) "
            "(when the launch answers that its injects are outside the injects the validation gate approved, "
            "it never ran: file the case's re-run gate the answer names, scoped to those injects, block every "
            "re-test the approval lists on it, note the refusal on the approval, and stop, #5684), and "
            f"record it in shared state {STATE_KEY} with every re-test its payload lists (retest_ids, gap_keys); "
            "its results come back through Simulation finished, which closes or keeps open each gap it covers. "
            "Declined: record the decline on every re-test it lists. "
            f"A remediation ({REMEDIATION_PREFIX}) answered: when its payload names a ctem_case_id, record "
            "the answer on the case with record_ctem_case_detection_gap (action answer). Answered accept_unmet: "
            "also record action accept with the case id, the asset, the technique, the gap's missing controls, "
            "by the person and evidence their words; it files no re-test, and its gap is no fix awaiting a "
            f"re-test: never stamp it remediated_at; the platform's reconcile moves it from {OPEN_GAPS} to "
            "accepted_gaps in the gaps archive (accepted as residual risk, by whom and when) (#6130). "
            "Answered done on a no_rule or "
            "matching_defect gap (#6045): first read the new or changed rule back in the EDR through the "
            f"{RULE_DEPLOYER} (exists, enabled, query matching the approved change) and record the answer "
            "with rule_id and evidence naming what it read; the tool refuses the answer without them. Rule "
            "not found or unchanged: record nothing, file no re-test, put the card back to the person "
            "stating the rule was not found in the EDR. Answered done (and recorded): "
            "create the re-test work item keyed "
            f"{RETEST_PREFIX} followed by the same ids, owned by you (none when one is already open), "
            "with the payload links of the remediation item and the rule_id read back. "
            f"Answered {GAP_DEPLOY} (a gap with no case, #5180): delegate the deploy to the {RULE_DEPLOYER} "
            "(alert-only, read back), note the rule ids and the rollback on the item and create the re-test "
            f"item keyed {RETEST_PREFIX} followed by the same ids with rule_ids and rollback in its payload; a "
            "deploy that returns no rule id is noted on the item and the decision is filed again as the card "
            f"a person answers (done, accept_unmet, declined). Answered {GAP_DEPLOY} on a gap of a CTEM case "
            "(#7546): deploy the same way exactly the rule_draft of its payload, and each rule of its rule_drafts "
            "for its own technique; then, for each technique deployed, record action answer on the case with "
            f"outcome {GAP_DEPLOY}, rule_id, evidence (what was read back) and rollback, and create its one re-test "
            "item. A rule not deployed or not read back is never recorded as deployed: end the item with the reason, "
            f"then propose that gap again without recommendation {GAP_DEPLOY}, so a person is asked. "
            f"{FOLDED_ANSWER_RULE}"
            f"A rule change ({RULE_CHANGE_PREFIX}, #5530) answered {GAP_APPLY}: delegate to the {RULE_DEPLOYER} "
            "the response action on the rule (read back, rollback: remove the action; when the integration "
            "refuses it, note the reason on the item and record the gap without the action, never a new card "
            "for the same change, #5649), note the rollback on "
            "the item, then for each entry of its payload changes record the answer on its case with "
            "record_ctem_case_detection_gap (action answer, outcome done) and create its re-test item keyed "
            f"{RETEST_PREFIX} followed by the same ids; answered accept_unmet: record action accept on each "
            "case it lists, no re-test; declined: record action answer, outcome declined, on each case. "
            "Its changes of kind rule_defect (#6100) have no gap: answered apply, delegate the change of the entry "
            "to the member holding the rule (alert-only, read back, its rollback noted on the item); answered "
            "accept_unmet or declined, note it on the item, nothing to record on a case. "
            f"A control change ({CONTROL_CHANGE_PREFIX}, #6052) answered {GAP_APPLY}: delegate the prevention "
            "control of its payload prevention_change to the member holding its platform, read it back (the "
            "indicator exists with its action, or the policy is assigned), note its id and rollback on the item, "
            "then for each entry of its payload changes record the answer on its case (action answer, outcome "
            f"done) and create its re-test item keyed {RETEST_PREFIX}; not read back: note why, record nothing, "
            "file no re-test. accept_unmet and declined as for a rule change. "
            f"A configuration item ({CONFIGURATION_PREFIX}) answered: record the decision in {STATE_KEY}; "
            "it files no re-test, the next simulation measures the control once the platform is registered. "
            f"An execution failure ({EXECUTION_FAILURE_PREFIX}) answered {EXECUTION_FAILURE_REPAIR_PAYLOAD} "
            f"(#5724): have the openaev-payload-creator apply exactly the change of the item's {PAYLOAD_CHANGE_KEY} "
            "to the payload it names (a delegated payload repair, which its persona allows) and hand back the "
            "update answer word for word (its item decision repair, field update_answer). "
            f"{PAYLOAD_REPAIR_REPOINT_RULE} Applied: note the change, its rollback and the new action id when "
            "there is one on the item and on the case's re-run gate, then complete the item done: the platform "
            "gives the re-run gate its card back and the re-run executes the corrected payload. An update OpenAEV "
            "refuses, or a repair not applied (#5945), is noted with the reason and each inject's outcome, and "
            f"the card is put back to a person (needs_human, the same ask without {EXECUTION_FAILURE_REPAIR_PAYLOAD}, "
            f"recommending {EXECUTION_FAILURE_ACCEPT}), never completed done and never a second card. "
            f"An execution failure ({EXECUTION_FAILURE_PREFIX}) answered otherwise: record the decision in {STATE_KEY}; "
            "it files no re-test, the next simulation shows whether the inject runs; the platform has already "
            "given the CTEM re-run gate it held (payload.ctem_validation_gate_id) its card back, asking for the "
            f"failed steps too on {EXECUTION_FAILURE_RETRY} and {EXECUTION_FAILURE_FIXED} (with no gate waiting, the "
            "case's next validation card asks for them: launch nothing and file no re-run yourself), narrowed to "
            f"the failed steps on {EXECUTION_FAILURE_ACCEPT} and to the whole injector on "
            f"{EXECUTION_FAILURE_ACCEPT_INJECTOR}, or closed when nothing is left to run. "
            f"Rejected, declined or deferred: record the decision and the reason in {STATE_KEY}; a remediation "
            f"({REMEDIATION_PREFIX}) declined moves its gap from {OPEN_GAPS} to {ABANDONED_GAPS} with the reason "
            f"and the date (remove_json on its key, append_json keep_last {ABANDONED_KEEP_LAST}). {OPEN_GAPS_RULE} "
            "Answer with the run JSON."
        ),
    ),
]

DETECTION_DESK_FLEET: dict[str, Any] = {
    "slug": FLEET_SLUG,
    "name": FLEET_NAME,
    "description": (
        "For SOC and detection engineering teams running OpenAEV alone: measured prevention, "
        "detection and logging coverage, every gap closed and proven closed by a re-test."
    ),
    "icon": "ShieldCheck",
    "platform_targets": _TARGETS,
    "orchestrator": ORCHESTRATOR,
    "members": [
        {"agent": ORCHESTRATOR, "role_label": "Orchestrator", "exposed": True},
        {"agent": GAP_ANALYST, "role_label": "Gap analysis", "parent": ORCHESTRATOR, "exposed": False},
        {"agent": COVERAGE_REPORTER, "role_label": "Reporting", "parent": ORCHESTRATOR, "exposed": False},
    ],
    "connected": [
        {"agent": "openaev-assistant", "collaboration_instruction": "Answers the team's questions in chat"},
        {"agent": "openaev-scenario-creator", "collaboration_instruction": "Builds a scenario for a technique"},
        {"agent": "openaev-scenario-publisher", "collaboration_instruction": "Publishes the planned scenario"},
        {"agent": "openaev-payload-creator", "collaboration_instruction": "A payload a scenario lacks"},
        {"agent": "remediation-rule-type-detector", "collaboration_instruction": "Picks the rule language"},
        {"agent": "remediation-splunk-rule-generator", "collaboration_instruction": "Splunk rule for a gap"},
        {
            "agent": "remediation-crowdstrike-rule-generator",
            "collaboration_instruction": "CrowdStrike rule for a gap",
        },
        {"agent": "aev-detection-rules-generator", "collaboration_instruction": "Sigma rules for a gap"},
        {
            "agent": RULE_CONVERTER,
            "collaboration_instruction": "KQL (Defender, Sentinel) or Elastic rule for a gap",
        },
        {
            "agent": RULE_DEPLOYER,
            "collaboration_instruction": "Deploys a caseless gap's rule alert-only, with its rollback",
        },
    ],
}
