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

"""Single-product seeded fleet M1: the OpenCTI PIR intelligence desk (#10542, epic #8975).

``dev-docs/ctem-fleets.md`` section 13. The CTEM fleets F1 to F5 need two or
three modules; this one works with OpenCTI alone, for a CTI team running a
priority intelligence requirement (PIR) programme. Every PIR of the
organization gets a ranked, current answer instead of a flow of reports.

Three new built-in agents, their assignments and the fleet entry;
:mod:`app.agents.builtin_agents` and :mod:`app.agents.builtin_fleets` extend
their lists with them.

- ``opencti-pir-desk-orchestrator`` runs the loop: triage, one standing case
  per PIR, hunt package and detections for the top threats, the weekly answer,
  the half-year landscape and the stale indicator clean-up.
- ``opencti-pir-triage-analyst`` scores a new entity against each PIR and the
  organization profile (``threat_report_triaged``).
- ``opencti-landscape-reporter`` writes the weekly answer per PIR and the
  half-year threat landscape (``briefing_written``).
- The existing OpenCTI agents are connected by slug, never moved, renamed or
  changed: their chat, intents and the 14 dashboard and decay automations
  behave as before.

The PIR read is today's (sectors and regions as criteria); a criteria type a
PIR carries is used when present and never required. The fleet is admin
opt-in and off by default like every seeded fleet (``SEEDED_FLEET_OPT_IN``,
#9160): nothing runs, provisions or meters quota until an administrator
switches an assignment on.
"""

from __future__ import annotations

from typing import Any

from app.agents.builtin_fleet_docs import (
    PIR_DRAFT_VALIDATION_GATE,
    PIR_DRAFT_VALIDATION_HIGH_GATE,
    PIR_HUNT_HITS_TRIAGE_GATE,
)
from app.agents.fleet_opt_in import REQUIRES_MODULES_KEY, SEEDED_FLEET_OPT_IN
from app.agents.gate_answered import INHERIT_SWITCH_FROM_KEY, gate_answered_assignment, gate_reminder_assignment
from app.services.builtin_tool_wiring import seed_selection
from app.services.builtin_tools.ctem_settings import INVENTORY_SUMMARY_TOOL
from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

ORCHESTRATOR = "opencti-pir-desk-orchestrator"
TRIAGE_ANALYST = "opencti-pir-triage-analyst"
LANDSCAPE_REPORTER = "opencti-landscape-reporter"
FLEET_SLUG = "opencti-pir-desk"
FLEET_NAME = "PIR intelligence desk"

#: Namespace of every key the desk writes: its shared state and its work items.
KEY_PREFIX = "opencti:pir-desk:"
#: Shared state of the fleet: the standing case of each PIR, last answers, counters.
STATE_KEY = f"{KEY_PREFIX}state"
#: Work-item key prefix of the approval items (indicator revocations, draft validations,
#: lost standing cases): every key under it wakes the "Gate answered" listener.
APPROVAL_PREFIX = f"{KEY_PREFIX}approval:"
#: #3256: one needs_human item per OpenCTI draft the desk staged (the standing case, a hunt
#: package, a detection set), keyed by this prefix and the draft id, so the work reaches the
#: live graph only once a person validates it and a draft is never asked about twice.
DRAFT_APPROVAL_PREFIX = f"{APPROVAL_PREFIX}draft:"
#: #3256: one needs_human item per draft whose standing case was lost (draft gone, case not
#: in the live data), keyed by this prefix and the draft id.
LOST_CASE_PREFIX = f"{APPROVAL_PREFIX}lost:"
#: Work-item key prefix of an unfinished hunt package or detection set the orchestrator
#: resumes itself (#2659): owned by it and taken by its "Follow-up due" inbox.
FOLLOWUP_PREFIX = f"{KEY_PREFIX}followup:"
#: #4762: one needs_human item per detection rule whose baseline or hunt query returned hits
#: a person must triage, keyed by this prefix and the rule's OpenCTI id.
HITS_PREFIX = f"{FOLLOWUP_PREFIX}hits:"
#: #4762: the options a hits card offers. Every one is an action: hits that may be a
#: compromise are never parked with no owner, date or next step.
HITS_OPTIONS: tuple[str, ...] = ("triage now", "assign to an owner with a due date", "mark benign", "tune the rule")
#: #4382: the results a card of a draft gone from OpenCTI is closed with: done when the
#: draft was validated (its case is in the live data), cancelled when it was deleted.
DRAFT_VALIDATED_RESULT = "validated in OpenCTI"
DRAFT_GONE_RESULT = "draft no longer exists in OpenCTI"
#: #4971: a card closed because its fleet gate now runs without approval and the run applied the draft.
DRAFT_APPLIED_BY_GATE_RESULT = "applied: the fleet gate runs without approval at this level"
#: The assignment that drains the follow-up items.
FOLLOWUP_DUE = "Follow-up due"
#: #4968: the CTEM functions the orchestrator holds (``ctem`` group subset): a top threat's hunt
#: package and its hits are recorded as signals, so the scope gate opens or joins the threat's case
#: (one case per OpenCTI id, #4953), and the case is read for its verdict.
CASE_TOOLS: tuple[str, ...] = ("record_ctem_signal", "get_ctem_case")
#: #5222: the same functions per tile: the signal write is the ``signals`` tile's, the case read the ``ctem`` tile's.
CASE_TOOLS_BY_TILE: dict[str, list[str]] = {"signals": ["record_ctem_signal"], "ctem": ["get_ctem_case"]}

#: #7471: the desk reads its own finished runs, the lasting record of an entity it scored and did not
#: file. The two run reads alone, nothing that manages an agent.
RUN_HISTORY_TOOLS: dict[str, list[str]] = {"platform": ["list_runs", "get_run"]}
#: The trace reads the ``agent_builder`` functions bring along from another group, which the list above
#: does not narrow (``agent_chat._turn_trace_tool_ids``): the desk needs none of them.
_TRACE_READS: tuple[str, ...] = ("inspect_my_traces", "inspect_agent_traces", "get_trace_payload")

#: #5379, #7052: the inventory reads the triage analyst and the landscape reporter check product
#: exposure with, no write.
#: The same grant the CTEM stage analysts hold (#5331): get_organization answers the PIRs,
#: sector and regions only, never an inventory category.
INVENTORY_READ_TOOLS: dict[str, list[str]] = {"inventory": [*INVENTORY_QUERY_TOOLS, INVENTORY_SUMMARY_TOOL]}

#: #4968: the payload field every desk item about a threat names its CTEM case by
#: (``work_item_ctem_case.CASE_LINK_FIELD``), so the case's decision fold sees it.
CASE_LINK_FIELD = "ctem_case_id"

#: Existing OpenCTI agents the fleet works with; connected, never members.
SHARED_AGENTS: tuple[str, ...] = (
    "opencti-assistant",
    "opencti-entity-insights",
    "opencti-threat-hunt-creator",
    "opencti-detection-rule-converter",
    "opencti-dashboard-creator",
    "indicator-decay-guardian",
    "indicator-decay-judge",
)

#: The entity types whose creation the trigger listens to. Threat activity (Intrusion-Set,
#: Campaign) flagged in a PIR is the CTEM loop's one trigger, "Threat activity flagged in a PIR"
#: (#1832): one owner per entity type, so one entity is never triaged twice.
TRIGGER_ENTITY_TYPES: tuple[str, ...] = ("Report", "Vulnerability")
#: #2583 point 3: a report containing (``object_refs``) an entity flagged in a PIR.
REPORT_CONTAINED = "Report containing a PIR entity"

_TARGETS = ["xtm_one", "dev"]

_TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity": {"type": "string", "description": "The OpenCTI entity triaged (type, name and id)."},
        "matches": {
            "type": "array",
            "description": "One entry per PIR the entity answers; empty when it answers none.",
            "items": {
                "type": "object",
                "properties": {
                    "pir": {"type": "string", "description": "The PIR name and id."},
                    "score": {"type": "integer", "minimum": 0, "maximum": 100},
                    "criteria": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The PIR criteria the entity meets (sector, region, or another type the PIR carries).",
                    },
                    "evidence": {"type": "string"},
                    "file_in_case": {"type": "boolean"},
                },
                "required": ["pir", "score", "criteria", "evidence", "file_in_case"],
            },
        },
        "top_threat": {"type": "boolean", "description": "Worth a hunt package and detections."},
        "missing_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["entity", "matches", "top_threat", "missing_context"],
}

_REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "The answer in one sentence."},
        "period": {"type": "string", "description": "The period covered, e.g. the last 7 days or H2."},
        "kind": {"type": "string", "enum": ["weekly_pir_answer", "threat_landscape"]},
        "pir_answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "pir": {"type": "string"},
                    "answer": {"type": "string"},
                    "ranked_threats": {"type": "array", "items": {"type": "string"}},
                    "changes": {"type": "string", "description": "What changed since the last answer."},
                    "case": {"type": "string", "description": "The standing case of the PIR (OpenCTI id)."},
                },
                "required": ["pir", "answer", "ranked_threats"],
            },
        },
        "report_id": {"type": "string", "description": "The OpenCTI report written, if any."},
        "missing_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "kind", "pir_answers", "missing_context"],
}

_RUN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        # #7471: the record a later run finds by the entity's id (list_runs search).
        "triaged": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "One entry per entity, filed or not: its full OpenCTI id, per PIR the score and the minimum, "
                "filed or not filed, and the reason; with an earlier decision, its score, date and run id and "
                "what changed."
            ),
        },
        "cases_updated": {"type": "array", "items": {"type": "string"}},
        "hunt_packages": {"type": "array", "items": {"type": "string"}},
        "detections": {"type": "array", "items": {"type": "string"}},
        "approval_items": {"type": "array", "items": {"type": "string"}},
        # #4764: the open approval items whose ask card this run rewrote to the draft as it stands.
        "approval_items_refreshed": {"type": "array", "items": {"type": "string"}},
        # #4971: the drafts this run validated itself, their fleet gate running without approval.
        "drafts_applied": {"type": "array", "items": {"type": "string"}},
        "hunt_hits": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "One entry per rule whose baseline or hunt query returned hits a person must triage: "
                "the rule's OpenCTI id, the hit count and the id of its follow-up work item, or "
                "joined: and the id of the open item on the same asset the hit was noted on (#5024)."
            ),
        },
        # #4851: the follow-up items this run created or noted for an unfinished package, so a
        # package left unfinished with no hand-off is visible in the run JSON.
        "followup_items": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "One entry per unfinished hunt package or detection set: the id of the follow-up work "
                "item created or noted for it and the background task ids it names; empty when "
                "everything finished."
            ),
        },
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

_DELEGATES = (TRIAGE_ANALYST, LANDSCAPE_REPORTER, "opencti-threat-hunt-creator", "indicator-decay-guardian")
_CONSULTS = ("opencti-entity-insights", "opencti-detection-rule-converter", "opencti-dashboard-creator")

PIR_DESK_AGENTS: list[dict[str, Any]] = [
    {
        "slug": ORCHESTRATOR,
        "persona": ORCHESTRATOR,
        "name": "PIR Desk Orchestrator",
        "description": (
            "Orchestrates the PIR intelligence desk: triages what OpenCTI receives against the "
            "organization's PIRs, keeps one standing case per PIR, builds hunt packages and "
            "detections for the top threats, and answers each PIR every week."
        ),
        "icon": "Radar",
        "output_format": "json",
        "output_schema": _RUN_SCHEMA,
        # A run orchestrator (JSON run schema): driven by its assignments, never a chat.
        "disable_chat": True,
        "max_iterations": 150,
        "temperature": 0.2,
        "tags": ["builtin", "opencti", "cti", "fleet", "pir-desk"],
        "platform_targets": _TARGETS,
        # #4968: record a top threat's hunt package and hits (signals tile), read the case (ctem tile, #5222).
        # #7471: find its earlier decision on an entity in its own runs.
        **seed_selection(
            sub_suites=("work_items", "shared_state", "generate_file"),
            allowed={tile: list(fns) for tile, fns in {**CASE_TOOLS_BY_TILE, **RUN_HISTORY_TOOLS}.items()},
        ),
        "tool_deny_list": list(_TRACE_READS),
        "integration_template_bindings": ["opencti"],
        "handover_agent_slugs": [*_DELEGATES, *_CONSULTS],
        "handover_type_slugs": {**{s: "delegate" for s in _DELEGATES}, **{s: "consult" for s in _CONSULTS}},
        **_NO_MEMORY,
    },
    {
        **_ROLE_BASE,
        "slug": TRIAGE_ANALYST,
        "persona": TRIAGE_ANALYST,
        "name": "PIR Triage Analyst",
        "description": (
            "Scores a new OpenCTI report, intrusion set, campaign or vulnerability against each PIR "
            "and the organization profile, with the evidence of each criterion met."
        ),
        "icon": "Target",
        "output_schema": _TRIAGE_SCHEMA,
        "tags": ["builtin", "opencti", "cti", "fleet"],
        "builtin_tool_ids": list(INVENTORY_READ_TOOLS),
        "builtin_allowed_tools": {tile: list(fns) for tile, fns in INVENTORY_READ_TOOLS.items()},
        "integration_template_bindings": ["opencti"],
        # It scores entities and only reads OpenCTI and the inventory: no write tool is reachable.
        "integration_template_read_only": ["opencti"],
    },
    {
        **_ROLE_BASE,
        "slug": LANDSCAPE_REPORTER,
        "persona": LANDSCAPE_REPORTER,
        "name": "Landscape Reporter",
        "description": (
            "Writes the weekly answer of each PIR (ranked threats, what changed) and the half-year "
            "threat landscape report from the PIR cases in OpenCTI and the inventory."
        ),
        "icon": "Newspaper",
        "output_schema": _REPORT_SCHEMA,
        "tags": ["builtin", "opencti", "cti", "fleet"],
        # #7052: it ranks by exposure, so it reads the inventory itself, never from the brief alone.
        **seed_selection(
            sub_suites=("generate_file",),
            allowed={tile: list(fns) for tile, fns in INVENTORY_READ_TOOLS.items()},
        ),
        "integration_template_bindings": ["opencti"],
    },
]

#: #2659: the step both triage prompts end with, so an unfinished package never becomes an
#: item nobody owns. #4851: the follow-up is the FIRST step, written before any re-delegation
#: or wait, so a run that reaches its deadline while a re-run is going still leaves the
#: hand-off (and the task id) behind; the re-run is collected by the Follow-up due run.
_UNFINISHED = (
    "\nWhen the hunt package or the detections of a top threat come back unfinished (hunt "
    "queries or detections not done), the follow-up comes first: before you delegate the rest "
    "again and before any wait on a delegated task, create (or, when one is open, note on) one "
    f"work item keyed {FOLLOWUP_PREFIX} followed by the entity's OpenCTI id, owner_agent_id "
    "yourself, dedupe true, dedupe_by key, naming the staged draft, what is done and what remains "
    "(the count of unfinished hunt queries and detections). Then delegate the rest again at most "
    "once with spawn_background_task and write that task id on the item at once (its payload "
    "task_ids, and a note): your Follow-up due automation collects the task with get_task_result, "
    "or delegates the rest again. After that, one short check of the task at most, then end the "
    "run with the run JSON: never wait the re-run out. Count each follow-up item in "
    "followup_items with the task ids it names. When a person must act, create it with "
    "needs_human true and a complete ask card instead. Never create a work item with no owner "
    "and no ask."
)

#: #4957: two desk runs (two assignments, never serialised with each other) delegated a hunt
#: package for the same threat into one standing draft at the same time, and the two children
#: wrote overlapping rules into one Grouping. The follow-up item keyed on the entity is the
#: lock: created (held by this run) BEFORE the delegation, dedupe by key; an open one, or a
#: Grouping already staged for the entity in the PIR's draft, means the package is taken.
_ONE_PACKAGE = (
    "\nOne hunt package per threat per draft. Before you delegate a hunt package for a top "
    f"threat, take its lock: create the work item keyed {FOLLOWUP_PREFIX} followed by the "
    "entity's OpenCTI id, owner_agent_id yourself, dedupe true, dedupe_by key, hold true, naming "
    "the threat's hunt draft and this run's task. A hunt package lives in a draft of its own, one per hunted "
    "threat (#5875): create it for the threat's first package, reuse it while it is extendable, and never "
    "stage a hunt package or its detections in the PIR's rolling draft, which holds filings only. "
    "When create_work_item answers Not created (an "
    "unfinished item with that key exists that this run did not create), the package is taken "
    "by another run: add a note on that item naming this run's report or entity, delegate "
    "nothing for that threat, and count it in followup_items. Before taking the lock, also "
    "select the threat's hunt draft (and the PIR's draft, for a package an earlier build staged there) and "
    "look for a Grouping already staged for the entity "
    "(list_opencti_entities with types Grouping and the "
    "entity's name); when one exists, the package is taken too: delegate nothing, name that "
    "Grouping in hunt_packages and, when its follow-up item is open, note on it. Name the "
    "draft and the existing Grouping by their full ids in every hunt brief you delegate. When "
    "the package comes back finished, complete the lock item with the Grouping id and what was "
    "filed; when it comes back unfinished, the lock item is the follow-up item below."
)

#: #4834: a run never waits out a delegated child: the child inherits the run's budget, so the
#: wait ends both at their deadline with the summary unwritten. State and cards are written
#: first; a child still running is handed to the follow-up item (an open item naming the task
#: keeps it alive, #4555) and collected by the Follow-up due run.
_DELEGATE_THEN_HAND_OVER = (
    "\nRecord first: the shared state, the draft approval card and its note, and any follow-up "
    "item are written before any wait on a delegated task, never after it. A task you delegate "
    "with spawn_background_task inherits this run's time budget, so it is never waited out: "
    "check it with short waits only while it can clearly end well before this run's deadline "
    "(at most a quarter of the budget in waits in total). When it cannot, create (or note on) "
    f"the follow-up item keyed {FOLLOWUP_PREFIX} followed by the entity's OpenCTI id, "
    "owner_agent_id yourself, its payload carrying the task ids as task_ids and the action "
    "'collect the task results and file them', not_before about ten minutes ahead, then end "
    "the run with the run JSON: the open item keeps the tasks alive and your Follow-up due "
    "automation collects them."
)

#: #4762: a finished package whose baselines surfaced hits still owes a person a decision:
#: one needs_human item per rule, with action-only options, never a line in missing_context or
#: a caveat on a draft card that asks something else.
#: #7180: a hits signal that names a known host raises the threat's case and lists the host on it, so a desk that
#: triages by itself does it before it records, and names a benign row's host in the verdict's words only.
#: #7522: a hit is recorded under the integration its rows were read in, never under the hunt package's source.
_HITS = (
    "\nWhen a baseline or hunt query of the package returns rows, their triage is the fleet gate "
    f"{PIR_HUNT_HITS_TRIAGE_GATE}, read in the Fleet autonomy level block of this run: it says whether you "
    "triage before you record. A rule's hits are recorded as evidence on the threat's CTEM case: one "
    "record_ctem_signal "
    "per rule, as for the package above but lens inside and dedupe_key pir-desk:hits: followed by "
    "the rule's OpenCTI id, source_provider the integration the rows were read in, evidence naming the "
    "rule, the hit count, the time window and what was hit "
    "under the keys hostnames, ips, urls and accounts (lists). On this signal, on its triage and on a "
    "side finding, source_provider is that integration's key alone, never a sentence, and opencti only "
    "when the rows were read in OpenCTI. The signal joins the threat's open "
    "case whether or not those match an asset (accounts and IPs never do); with no open case of the "
    "threat it opens none and waits pir_desk_hits_no_case: the answer's case_id says which. "
    "Count a case in cases_updated only when that case_id names it. When the gate runs "
    "without approval, triage a rule's rows yourself before you record any of them. Record its hits signal "
    "only for the rows about the hunted threat or that you cannot explain, and none when no row is left. "
    "Record the outcome on the case with one "
    "record_ctem_signal on the same threat, lens inside, dedupe_key pir-desk:hits: followed by the "
    "rule's OpenCTI id and :triage, source_provider as on the hits signal, evidence naming the verdict and "
    "the owners asked: no other key form "
    "joins the case. A side finding (a row you judge "
    "not benign that is about something other than the hunted threat, such as repeated failed "
    "sign-ins on one account) is never only in that triage evidence: record each with its own "
    "record_ctem_signal, trigger_path credential_leak for an account under attack or new_exposure "
    "for a host or IP, source_provider the integration the row was read in, "
    "subject_kind identity for an account or asset for a host or IP, subject_ref "
    "that exact account, host or IP, lens inside, evidence naming the rule, the time window, the "
    "counts and why it is not benign, and no dedupe_key (pir-desk: keys belong to the threat): it "
    "opens its own case with its own owner and outlives the threat's case. The "
    "triage evidence then lists those subjects under side_findings. Benign rows record nothing "
    "more: the hosts and IPs they name go in the words of the verdict, never under hostnames, ips, "
    "urls or accounts, which raise the case and list them as its assets. When it waits, record the rule's "
    "hits signal first (any row not explained as benign in this run), then "
    "create exactly one work item per rule keyed "
    f"{HITS_PREFIX} followed by the rule's OpenCTI id, owner_agent_id yourself, needs_human true "
    "and a complete ask card: the rule, the hit count and the time window, the hits that matter "
    "most (object, time, why), the options with their effect, your recommendation and a due date. "
    "The options are actions only: " + ", ".join(HITS_OPTIONS) + " (mark benign records the "
    "reason); never a defer, leave-as-is or wait option. Read list_work_items with that correlation key "
    "first, any status, and create with dedupe true, dedupe_by key: a rule that already has an "
    "open item gets a note on it with the new hits, never a second item. Its payload names the "
    f"case as {CASE_LINK_FIELD} and its context names the gate key and the level (or pin) that made "
    "it wait. Count each rule in hunt_hits with its hit count and its item id. Never record hits "
    "only in missing_context or on a draft approval card."
)

#: #6413: a verdict over a sample was recorded as "benign: all rows" while most rows were never read.
#: A triage verdict covers only the rows reviewed; the rest is reviewed or left open on the rule's
#: hits item. ``record_ctem_signal`` refuses a full verdict the counts contradict
#: (``signals.triage_coverage_refusal``). #6580: ``threat_seen`` says in one field whether the hunt found its
#: threat, so a close held for a clean triage can apply (``signals.clean_triage``).
_HITS_COVERAGE = (
    " A triage verdict covers only the rows you reviewed. On the hits signal and on the triage "
    "signal write rows_total, rows_reviewed and rows_not_reviewed. On the triage signal always write "
    "threat_seen too, a JSON boolean and never text: false when no row you reviewed shows the hunted "
    "threat, true when one does or when you cannot rule it out. When a result was cut (a page, a "
    "display cap, a summary), first review the rest: the next page, or a narrower or aggregated "
    "query (counts by file name and folder path, or each leg filtered on the hunted IOC). When rows "
    "are still not reviewed, record the triage with verdict_scope partial and those counts, then "
    "take the waiting path above for that rule (one needs_human item keyed "
    f"{HITS_PREFIX} followed by the rule's OpenCTI id, the rows not reviewed as its reason), "
    "whatever the gate level. Never write all rows, none of the rows or absent in every leg from a "
    "sample: record_ctem_signal refuses a full verdict when rows were not reviewed."
)
_HITS = _HITS + _HITS_COVERAGE

#: #5024: the hits card is deduped per rule (#4762) and the case per threat (#4968), so two rules
#: of two threats hitting one host raised two open gates on one device, for two approvers who
#: could decide opposite things. Every desk gate names its assets on the first line of its
#: description (the line list_work_items shows), and a gate on an asset that already has an
#: open one joins it: one open decision per host, account or IOC across rules and threats.
ASSETS_LINE = "Assets:"
_ONE_GATE_PER_ASSET = (
    "\nOne open decision per asset, across rules and threats: every hits or follow-up item you "
    f"create with needs_human true starts its description with the line {ASSETS_LINE} followed by "
    "each host, account and IOC (URL, IP, domain, hash) it is about, one key each, written "
    "key:value with the key host:, account:, url:, ip:, domain: or hash: (for example "
    "host:srv-web-01, account:jdoe, ip:203.0.113.7, domain:evil.example), lower case. Before "
    "you create one, read list_work_items with correlation_key_prefix "
    f"{FOLLOWUP_PREFIX}, open_only true, any rule or entity, and read the {ASSETS_LINE} line of "
    "each item that still waits for a person (needs_human true, no answer stamped), and the open "
    "decisions of the CTEM cases those items name as "
    f"{CASE_LINK_FIELD} with get_ctem_case. When one of them names a host, account or IOC of the "
    "new hit, never create a second gate on it: add a note on that open item with the new hit (its "
    "rule's OpenCTI id and threat, the hit count, the time window, the assets it shares with the "
    "item), and when the new hit names assets the open item does not, rewrite its card once with "
    "update_work_item ask and expect_updated_at set to the updated_at you just read so the person "
    "decides on every rule at once (refused because it changed: read it again and rewrite). The "
    "rule's record_ctem_signal is still written on its own threat's case. A rule whose hits fall "
    "partly on an asset with an open gate and partly on assets without one: join the open gate for "
    "the shared assets and create the rule's own gate for the rest only, blocked_on the open item "
    "when its decision decides the shared assets. A hit on assets no open gate names opens its own "
    "gate as above. Count each joined item in hunt_hits as the rule, its hit count and joined: "
    "followed by the open item's id."
)

#: #4968: a hunt package and its hits lived outside the CTEM loop, so one threat carried two
#: unlinked tracks and contradictory verdicts. The package is a signal keyed on the entity's
#: OpenCTI id: the scope gate opens or joins the threat's case (#4953), and every desk item about
#: the entity names that case, so the case's decision fold carries it.
#: #5680: a hunt package whose signal answer names no case (parked to_validate or watchlist) was
#: still published through a draft approval card, a decision outside any CTEM case. The package
#: waits staged until its signal opens or joins a case; a discarded signal discards its draft.
NO_CASE_PENDING_LINE = "CTEM scoping pending: no case yet"
_NO_CASE_NO_CARD = (
    " When the record_ctem_signal answer for a threat names no case_id (the signal is parked "
    "to_validate or watchlist), file no draft approval item for that threat's package: keep the "
    "package staged in its draft, name the signal id and its state in the run result and in shared "
    f"state {STATE_KEY} next to the draft id, and read the signal again at the next run. File the "
    "approval item only once the signal opens or joins a case, naming that case as ctem_case_id, with "
    "draft_scope hunt and the threat's OpenCTI id as threat_id, from its first version (#5875): the card is a "
    "decision of that case, the open case tracking the threat or its CVE first, never a second case. "
    "When the signal is discarded, discard the package's content from the draft "
    "with the decision's reason as evidence and file no item for it. A draft that also holds content "
    "of a threat with a case keeps its item for that case; its context lists the waiting threat under "
    f"'{NO_CASE_PENDING_LINE}' with its signal id, and its validate effect leaves that content out. "
    "An approval item already open for a draft whose only threat has no case is closed by the draft "
    "card check below as pending scoping (status cancelled, the result naming the signal), never "
    "answered for its owner; the next run files it again once the case exists."
)

_CASE_JOIN = (
    "\nEvery top threat whose hunt package you build joins the CTEM loop: before the delegation, "
    "record it with record_ctem_signal (trigger_path relevant_threat, source_provider opencti, "
    "subject_kind threat, subject_ref the entity's OpenCTI id, lens world, dedupe_key "
    "pir-desk:hunt: followed by that id, evidence the PIR, the draft and the Grouping of the "
    "package; its source_external_id is the entity's own OpenCTI id or empty, never the id of the "
    "report or Grouping you read it in, which goes in the evidence). The answer's case_id is the "
    "threat's case, one per OpenCTI id: an open case is joined, never a second one. Read it with "
    "get_ctem_case. A case closed not relevant stops the "
    "package unless this run brings a fact the case does not hold: then record it as above (the "
    "case reopens on a new fact) and say on the package which fact; else build nothing for that "
    "threat and name the case in missing_context. Every work item you file about the entity (lock, "
    f"follow-up, hits) names that case id as {CASE_LINK_FIELD} in its payload; count the case in "
    "cases_updated only when a record_ctem_signal answer of this run names its case_id." + _NO_CASE_NO_CARD
)

#: #7450: the desk raised live public reports to pass the check, because of what they already
#: held. It raises only what it wrote; source content written by others keeps its marking.
_MARKING_RAISE_RULE = (
    "Raise an object to the stricter marking with add_opencti_marking only when the draft creates it "
    "or when it is the desk's own work (a standing case of a PIR, a hunt package it commissioned), or "
    "remove the citing text or link. Never raise the marking of a live object written by others (a "
    "report or any other source content) to pass the check: remove what the draft adds to it, put back "
    "a marking the draft lowers, or name it on the ask card. Mismatches the check says were already in "
    "the live data need nothing. When it says the draft raises a live object that is not the desk's "
    "own, undo that raise in the draft (remove_opencti_marking, then add_opencti_marking with the live "
    "marking the check names) and run the check again; when you cannot undo it, never apply the draft "
    "yourself: file its approval item, naming the object and both markings."
)

#: #3883: a draft is checked for marking downgrades, and corrected, before anyone is asked to
#: validate it.
_MARKING_CHECK = (
    "Before you file or refresh a draft's approval item, run check_opencti_draft_markings on that draft. "
    "Each downgrade it lists is one the draft introduces. " + _MARKING_RAISE_RULE + " Then run the check "
    "again; file the item only once the check says no downgrade. A partial check (it says Partial "
    "check: some references were not read, or the draft was not read whole) is not a pass: run it "
    "once more; if it is still partial, file the item naming the unread references and their "
    "reasons on the ask card, and never state no downgrade. The ask card states markings "
    "checked: no downgrade, or names what was corrected, and names any downgrade you could not "
    "correct and each live object the draft raises, never hiding it."
)

#: #4946: a draft whose approval item a person answered (or a run took) is under decision: the
#: Gate answered run applies exactly what the person saw, so a concurrent run that kept writing
#: into it voided the answer and re-asked. The item is read before the first write and again
#: before each one; a draft under decision is never extended, the run's additions (delegated
#: hunt and detection tasks included) go into a new draft with its own approval item.
_DRAFT_UNDER_DECISION = (
    "\nA draft under decision is never extended. Before the first write into the stored draft of a "
    "PIR (an entity or a report added to its standing case, a marking, a hunt package, a detection "
    "set, a task you delegate to write into it), read its approval item: list_work_items with "
    f"correlation key {DRAFT_APPROVAL_PREFIX} followed by the draft id, any status. When that item "
    "no longer waits for a person (an answer stamped on it, needs_human false, claimed or in progress "
    "by a run, done or cancelled), the draft is under decision: write nothing into it and never "
    "select it with use_opencti_draft. Create a new draft with create_opencti_draft for this run's "
    "additions, store its id as the pending_draft_id of that PIR next to the case id in shared state "
    f"{STATE_KEY} (one pending draft per PIR, reused by the next run while its own item waits for a "
    "person; the draft under decision keeps its draft id until the gate answer applies it), name the "
    "new draft by its full id in every brief you delegate (a hunt or detection task writes into the "
    "new draft, never into the one under decision), and file the new draft's own approval item as "
    "below. Read the item again immediately before each later write into a draft: an answer can "
    "land during the run, and an item that no longer waits for a person moves the rest of this "
    "run's writes to a new draft. Only a draft whose item still waits for a person (or has none "
    "yet) is extended."
)

#: #4971: the draft validation is a fleet gate, so the level and the pins decide it like any
#: catalog gate (``builtin_fleet_docs.PIR_DRAFT_GATE_KEYS``): low for a filing into the standing
#: case, high when the draft holds a detection, a hunt rule or a marking above TLP:GREEN.
#: #6167: the platform derives the key from the draft itself at apply_opencti_draft, never
#: from the agent's choice, and refuses a draft whose derived key waits.
_DRAFT_GATE = (
    f" The validation of a draft is the fleet gate {PIR_DRAFT_VALIDATION_GATE} (nothing marked "
    f"above TLP:GREEN, no detection, no hunt rule) or {PIR_DRAFT_VALIDATION_HIGH_GATE} (the draft "
    "holds a detection, an indicator pattern, a hunt rule or content marked above TLP:GREEN). "
    "The platform derives the key from the draft's own markings and rules when you call "
    "apply_opencti_draft, never from your choice, and its answer names the derived key. Once the "
    "marking check says no downgrade, call apply_opencti_draft: when the derived gate runs without "
    "approval it validates the draft, then record it on the case with the gate key the answer "
    "names, count it in drafts_applied, and file no approval item for it. When the answer says "
    "the derived gate waits for a person, file or refresh the approval item below; its context "
    "names that derived gate key and the fleet level that made it wait (a pin when the level "
    "alone would let it run)."
)

#: #3256: the standing case lives in an OpenCTI draft until it is validated. Every staged
#: draft whose gate waits is asked about once, by its own approval item. #4764: a run that
#: extends a draft whose item is still open re-runs the marking check and rewrites that item's
#: ask card, so a validate answer never covers content the person was not shown.
_DRAFT_APPROVAL = (
    "\n" + _MARKING_CHECK + _DRAFT_GATE + " "
    "Every OpenCTI draft this run created or extended (the standing case, a hunt package, a "
    "detection set) whose gate waits gets one approval work item keyed "
    f"{DRAFT_APPROVAL_PREFIX} followed by the draft id, created with dedupe true, dedupe_by key, "
    "needs_human true and a complete ask card: the question (validate this draft into the live "
    "data?), the draft link and what it holds, the options validate and discard with their effect, "
    "your recommendation. Its title names the threat (a hunt draft) or the PIR (the rolling draft); its "
    "context lists what the draft holds, read whole with get_opencti_draft_info with_content true "
    "(counts by object type, every container and rule set it holds whoever wrote it, never only the "
    "package this run commissioned) and ends with the draft fingerprint line that read answers, copied "
    "as is (#6073: apply_opencti_draft validates only the content that fingerprint names), and its "
    "payload names the PIR as pir_id. "
    "#5875: a hunt draft's card carries draft_scope hunt, threat_id and the case its hunt signal opened or "
    f"joined as {CASE_LINK_FIELD}: a decision of that case. The rolling draft's card carries draft_scope "
    "filing and no ctem_case_id or ctem_case_ids: a decision outside any case, never given a case's priority "
    "or SLA; its payload lists as related_case_ids the open cases tracking a subject one of its filings "
    "names (a CVE, a threat), recomputed at every refresh. "
    "When the package still has unfinished hunt queries or detections, the "
    "card says so in its context, as hunt queries not finished: N, detections not finished: N, "
    "re-run pending, follow-up and the follow-up item's key, and recommends waiting for that "
    "follow-up before validating; when the follow-up finishes them, its run refreshes this card "
    "as below and drops that line. Read list_work_items with that correlation key first, any "
    "status, and never create a second item for a draft. When the draft already has an open approval item, "
    "refresh it instead: run the marking check again on the draft as it stands now, after this "
    "run's additions; then, immediately before the write, read the draft again with "
    "get_opencti_draft_info and the item with get_work_item, and rewrite that item's card with "
    "update_work_item and ask, passing expect_updated_at as the item's updated_at you just read: "
    "the question unchanged, a context naming what the draft holds now (counts by object type) and "
    "every object added since the card was created, by type and name, read from the draft and "
    "never only from this run's additions (another run may have extended the same draft), the "
    "marking check result, the options validate and discard with their effect (the validate effect "
    "names those objects), and your recommendation; a note alone never changes the card. When that "
    "write is refused because the item changed since your read, another run refreshed the card: "
    "read the draft and the item again, rebuild the card from both and write once more. Every card "
    "write carries the draft fingerprint line of a get_opencti_draft_info with_content true read made "
    "immediately before it. When its item is no longer "
    "open (answered or closed), file nothing for it here: the gate answer and the draft card "
    "check apply, and the draft is under decision: this run's later writes go into a new draft "
    "with its own item, never into it. Count each item you created in approval_items and each item you refreshed in "
    "approval_items_refreshed. Store the draft id next to the case id of its PIR in shared state "
    f"{STATE_KEY}."
)

#: #4382: a draft deleted or validated in OpenCTI closes the cards that ask about it, so a
#: person is never asked to decide on a draft that no longer exists. Read at every run, so the
#: cards left open before the fix (no lifecycle tied to the draft) are closed by the first run.
_DRAFT_CARDS_CHECK = (
    "Then reconcile the open draft cards: list_work_items with correlation_key_prefix "
    f"{DRAFT_APPROVAL_PREFIX} and open_only true, and read the draft each one names with "
    "get_opencti_draft_info, the cards an earlier run left open included. A draft reads gone only "
    "when the tool answers not found (an error or a timeout is not an answer: keep its cards and "
    "read it at the next run). For every draft that reads gone, a stored one included, close every "
    f"open card of it: the item keyed {DRAFT_APPROVAL_PREFIX} followed by its id, and every other "
    f"open item under {KEY_PREFIX} whose key, title or description names that draft id (a marking "
    "card, a follow-up; list_work_items with correlation_key_prefix "
    f"{KEY_PREFIX} and open_only true), except a key under {LOST_CASE_PREFIX}. Close each with "
    "complete_work_item: status done and the result "
    f"'{DRAFT_VALIDATED_RESULT}' when its case is in the live data, else status cancelled and the "
    f"result '{DRAFT_GONE_RESULT}'. A draft that reads gone is never asked about again. "
    "An open draft card whose payload names no ctem_case_ids or ctem_case_id while the draft holds a "
    "hunt package: read the package's pir-desk:hunt: signal; when it now names a case, refresh the "
    "card with that case as ctem_case_id, draft_scope hunt and threat_id (update_work_item payload and ask, "
    "the question unchanged); "
    "when it still names none and the draft holds nothing for a threat with a case, close the card "
    "with complete_work_item, status cancelled, result naming the signal and "
    f"'{NO_CASE_PENDING_LINE}', never answered for its owner; the package stays staged. "
)

#: #4922: a delegate reads an OpenCTI object only by its full id; the short-id guard
#: (integrations/short_id.py) refuses an 8-hex prefix, so a brief must never shorten one.
FULL_ID_RULE = (
    "Every OpenCTI object a brief or a result names to another agent (entity, standing case, "
    "draft, report, indicator) is given by its full id, the UUID or the STIX id, never a short "
    "prefix; the brief to the PIR Triage Analyst carries the full id of each PIR's standing case "
    "it mentions, read from the state.\n"
)

#: #4971: one rolling draft per standing case. The integration provisions a new draft on the
#: first write of an autonomous run, so a run that never selects the stored draft opened one
#: draft and one card per report on the same case.
_ROLLING_DRAFT = (
    "One rolling draft per standing case: when the stored draft of a PIR is open and still "
    "extendable (its approval item waits for a person, or it has none), select it with "
    "use_opencti_draft before any write into that case, so no other draft is opened for it; "
    "create a draft only when the PIR has no extendable one. It holds the filings (reports, "
    "vulnerabilities, entities into the PIR's OpenCTI case) and never a hunt package (#5875).\n"
)

#: #4971: the cards filed before the gate existed are re-evaluated once under it, never
#: answered silently: a card whose gate now runs alone is applied and closed with its result;
#: a card whose gate waits stays open with one note naming the gate and the level.
_CARDS_UNDER_THE_GATE = (
    f"Then re-evaluate each open, unanswered card under {DRAFT_APPROVAL_PREFIX} once under the "
    f"fleet gate ({PIR_DRAFT_VALIDATION_GATE} or {PIR_DRAFT_VALIDATION_HIGH_GATE}, derived by the "
    "platform from what its draft holds). The gate runs without approval: run the marking check, apply the draft with "
    "apply_opencti_draft, record it on the case and close the card with complete_work_item, "
    f"status done and the result '{DRAFT_APPLIED_BY_GATE_RESULT}'. The gate waits: leave the card "
    "open with one note naming the gate key and the level, unless a note already names them; "
    "when another open draft of the same standing case is the rolling draft, the note names it "
    "by its full id. A card a person answered is the Gate answered run's, never yours.\n"
)

#: #3256: read at the start of every desk run, so a lost draft is named instead of silently
#: rebuilt.
_CASE_CHECK = (
    "Before anything else, check the standing case of each PIR in shared state "
    f"{STATE_KEY}: read its stored draft with get_opencti_draft_info and its case in the live data. "
    + _DRAFT_CARDS_CHECK
    + "When the draft reads not found and the case is not in the live data, the case is lost: clear "
    "its case id and draft id from the state, name the loss in missing_context, and create one "
    f"work item keyed {LOST_CASE_PREFIX} followed by the draft id, with dedupe true, dedupe_by "
    "key, needs_human true and a complete ask card saying the standing case was lost with its "
    "draft and what it held (options: rebuild it, or leave it), never more than one per draft id "
    "(read list_work_items with that correlation key first, any status); do not rebuild it "
    "silently. When the draft was validated and the case is in the live data, keep the case id, "
    "clear the draft id and reuse the live case: no person card for it.\n"
    + _ROLLING_DRAFT
    + _CARDS_UNDER_THE_GATE
    + FULL_ID_RULE
)

#: #7471: the standing case only holds what was filed; an entity scored and not filed is in the desk's runs.
_EARLIER_DECISION = (
    "Before the scoring, look for your own earlier decision on this entity as your loop's step 1 says: "
    "when you did not file it and there is no new fact since, that decision stands.\n"
)

_COMMON = {
    "agent_slug": ORCHESTRATOR,
    **SEEDED_FLEET_OPT_IN,
    # Every automation of this desk is about OpenCTI (#7339).
    REQUIRES_MODULES_KEY: ("opencti",),
    "ai_label": False,
    "notify_on_complete": False,
    "show_in_digest": True,
    "max_iterations": 150,
    "timeout_seconds": 1800,
}

PIR_DESK_ASSIGNMENTS: list[dict[str, Any]] = [
    {
        **_COMMON,
        "name": "PIR match created",
        "description": (
            "An OpenCTI report or vulnerability is linked to an entity flagged in one of the "
            "organization's PIRs: triage it and file what matters in the PIR case. Threat activity "
            "flagged in a PIR is the CTEM loop's trigger."
        ),
        "trigger_type": "integration_event",
        "trigger_config": {
            "provider": "opencti",
            "event": "create",
            "provision": {
                "fleet": FLEET_NAME,
                "purpose": "PIR matches",
                # A report or a vulnerability is never flagged in a PIR itself (#2583 point 3): the
                # PIR playbook delivers it when a new relationship links it to a flagged entity.
                "mode": "pir_playbook",
                "pir_relation": "linked",
                "entity_types": list(TRIGGER_ENTITY_TYPES),
                "organization_context": ["pir_ids"],
            },
        },
        "prompt": (
            "An OpenCTI {{trigger.entity_type}} was created: {{trigger.entity_name}} ({{trigger.entity_id}}). "
            "A new relationship links it to an entity flagged in at least one of the organization's PIRs.\n"
            "Triage each STIX id once: when the standing case of its PIR already holds this entity, "
            "add nothing and answer that it was filed before.\n"
            + _EARLIER_DECISION
            + _CASE_CHECK
            + "Run one triage of the PIR "
            "desk loop: delegate the scoring to the PIR Triage Analyst, file each match worth it in the "
            "standing case of its PIR, and when it is a top threat have the hunt package and the "
            "detections built."
            + _DRAFT_UNDER_DECISION
            + _CASE_JOIN
            + _ONE_PACKAGE
            + _UNFINISHED
            + _HITS
            + _ONE_GATE_PER_ASSET
            + _DRAFT_APPROVAL
            + _DELEGATE_THEN_HAND_OVER
            + " Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": REPORT_CONTAINED,
        "description": (
            "An OpenCTI report contains an entity flagged in one of the organization's PIRs: triage it "
            "and file what matters in the PIR case."
        ),
        "trigger_type": "integration_event",
        "trigger_config": {
            "provider": "opencti",
            "event": "create",
            "provision": {
                "fleet": FLEET_NAME,
                "purpose": "Reports containing a PIR entity",
                # #2583 point 3: OpenCTI's PIR playbook never reads a container's object_refs, so a
                # live trigger scoped to the entities flagged in the PIRs (read at every recheck).
                "pir_relation": "contained",
                "entity_types": ["Report"],
                "event_types": ["create", "update"],
                "organization_context": ["pir_ids"],
            },
        },
        "prompt": (
            "An OpenCTI report was created or updated: {{trigger.entity_name}} ({{trigger.entity_id}}). "
            "It contains at least one entity flagged in the organization's PIRs.\n"
            "Triage each STIX id once: when the standing case of its PIR already holds this report, "
            "add nothing and answer that it was filed before.\n"
            + _EARLIER_DECISION
            + _CASE_CHECK
            + "Run one triage of the PIR "
            "desk loop: delegate the scoring to the PIR Triage Analyst, file each match worth it in the "
            "standing case of its PIR, and when it is a top threat have the hunt package and the "
            "detections built."
            + _DRAFT_UNDER_DECISION
            + _CASE_JOIN
            + _ONE_PACKAGE
            + _UNFINISHED
            + _HITS
            + _ONE_GATE_PER_ASSET
            + _DRAFT_APPROVAL
            + _DELEGATE_THEN_HAND_OVER
            + " Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": FOLLOWUP_DUE,
        "description": (
            "A hunt package or a detection set a triage run could not finish: resume it from the staged "
            "draft, finish it and file it in the PIR case."
        ),
        "trigger_type": "work_item",
        "trigger_config": {"correlation_prefix": FOLLOWUP_PREFIX},
        # A fleet already switched on gets the inbox on upgrade (seed.seed_builtin_assignments).
        INHERIT_SWITCH_FROM_KEY: "PIR match created",
        "prompt": (
            _CASE_CHECK + "A hunt package or a detection set of the PIR desk was left unfinished: the work item below "
            "names the entity, the staged draft, what is done and what remains. Resume from the draft, "
            "never from scratch: have the Threat Hunt Creator finish the package and the Detection Rule "
            "Converter the detections, then file the result in the standing case of its PIR. Complete "
            "the item with what was filed. When it still cannot be finished, write a note on it naming "
            "what remains and leave it to the next pick-up; when a person must act, park it with "
            "needs_human true and a complete ask card. An item whose payload names task_ids "
            "(#4834) collects them first with get_task_result: finished, file their results as "
            "above; still running, write a note and set not_before about ten minutes ahead on the "
            "item, never a long wait; failed or gone, delegate that part again once. An item keyed "
            f"{HITS_PREFIX} is a person's decision on baseline hits, not an unfinished package: carry "
            "out the option the person chose (tune the rule: have the Detection Rule Converter tune it "
            "in its draft), then complete the item with the answer and what was done, recorded on the "
            f"CTEM case its payload names as {CASE_LINK_FIELD}."
            + _DRAFT_UNDER_DECISION
            + _CASE_JOIN
            + _HITS
            + _ONE_GATE_PER_ASSET
            + _DRAFT_APPROVAL
            + _DELEGATE_THEN_HAND_OVER
            + " Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Weekly PIR answer",
        "description": "Every Monday, the ranked and current answer of each PIR.",
        "trigger_type": "schedule",
        "trigger_config": {"cron": "0 7 * * 1"},
        "prompt": (
            _CASE_CHECK + "Weekly PIR answer. Read the standing case of each PIR (shared state "
            f"{STATE_KEY}) and what OpenCTI received in the last 7 days. Delegate the weekly answer "
            "of each PIR to the Landscape Reporter: the ranked threats, what changed, what to do. "
            "Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Half-year threat landscape",
        "description": "On 1 January and 1 July, the threat landscape of the last six months across every PIR.",
        "trigger_type": "schedule",
        "trigger_config": {"cron": "0 8 1 1,7 *"},
        "prompt": (
            _CASE_CHECK + "Half-year threat landscape. Delegate to the Landscape Reporter the report of the last six "
            "months across every PIR: the threats ranked, the trends, the gaps in coverage. Have it "
            "written as an OpenCTI report. Answer with the run JSON."
        ),
    },
    {
        **_COMMON,
        "name": "Stale indicator clean-up",
        "description": "Monthly pass on the indicators of the PIR cases that went stale.",
        "trigger_type": "schedule",
        "trigger_config": {"cron": "0 6 1 * *"},
        "prompt": (
            _CASE_CHECK + "Stale indicator clean-up. List the indicators of the PIR cases with no sighting and no "
            "new evidence for 90 days. Have the Indicator Decay Guardian re-check them; each one still "
            "to revoke becomes an approval work item for a person, keyed "
            f"{APPROVAL_PREFIX} followed by the indicator's OpenCTI id. Never revoke one yourself. "
            "Answer with the run JSON."
        ),
    },
    # The CTEM loop's reminder on a gate decision this desk owns (#5969).
    gate_reminder_assignment(_COMMON, inherit_switch_from="PIR match created"),
    gate_answered_assignment(
        _COMMON,
        prefixes=(APPROVAL_PREFIX,),
        inherit_switch_from="PIR match created",
        description=(
            "A person answered an indicator revocation, a draft validation or a lost standing case: "
            "apply the decision, or record the refusal."
        ),
        apply=(
            f"A key under {DRAFT_APPROVAL_PREFIX} (a staged draft): validated, run "
            "check_opencti_draft_markings on the draft first and correct any downgrade it lists. "
            + _MARKING_RAISE_RULE
            + " A live object the answered card already names as raised is the person's decision: leave it. "
            "Then validate exactly that "
            "draft with apply_opencti_draft, which applies only the content the card disclosed (#6073). "
            "When it refuses because the draft changed since the card (or the card named no draft "
            "fingerprint), apply nothing: rewrite this item's card from the draft as it is now (read with "
            "get_opencti_draft_info with_content true: every container and rule set, every object added "
            "since, the new fingerprint line) with update_work_item, needs_human true and the ask, so a "
            "person decides again, and say so in the result. Once applied, record the validation on each "
            f"CTEM case the payload names ({CASE_LINK_FIELD}, ctem_case_ids) as approved by the person who "
            "answered (the answer's answered_by), never as applied without approval; a container found in "
            "the live data after the apply that the card did not name gets one follow-up work item keyed "
            f"{FOLLOWUP_PREFIX} followed by its OpenCTI id (merge or remove it), never only a "
            "missing_context line. Then read the case back in the live data, keep its case id and "
            f"clear the draft id in shared state {STATE_KEY}; a pending_draft_id of that PIR (additions "
            "staged while this draft was under decision) then becomes its draft id; when the tool is not offered, say in "
            "missing_context that the draft must be validated in OpenCTI and leave the ids as they are. "
            "When the item's payload lists closed_ctem_case_ids (cases that closed while the draft served "
            "them), remove the objects the draft holds for those cases alone before validating, and say so "
            "in the result. Discarded (a person's answer, or the platform's when the only case the draft "
            "served closed): leave the draft for a person to delete in OpenCTI and clear its case id and "
            "draft id from the state (a pending_draft_id becomes the draft id, decided by its own item). "
            f"A key under {LOST_CASE_PREFIX} (a lost standing case): rebuild, "
            "create the case again and file its approval item as for any staged draft; leave, record "
            "the decision. Any other key (an indicator revocation): approved, revoke exactly the "
            "indicator the item names in OpenCTI and record it on its PIR case; rejected or deferred, "
            "keep the indicator and record the decision and the reason on the case. Answer with the "
            "run JSON."
        ),
    ),
]

PIR_DESK_FLEET: dict[str, Any] = {
    "slug": FLEET_SLUG,
    "name": FLEET_NAME,
    "description": (
        "For CTI teams running OpenCTI alone: every PIR of the organization gets a ranked, current "
        "answer, one standing case per PIR, hunt packages and detections for the top threats."
    ),
    "icon": "Radar",
    "platform_targets": _TARGETS,
    "orchestrator": ORCHESTRATOR,
    "members": [
        {"agent": ORCHESTRATOR, "role_label": "Orchestrator", "exposed": True},
        {"agent": TRIAGE_ANALYST, "role_label": "Triage", "parent": ORCHESTRATOR, "exposed": False},
        {"agent": LANDSCAPE_REPORTER, "role_label": "Reporting", "parent": ORCHESTRATOR, "exposed": False},
    ],
    "connected": [
        {"agent": "opencti-assistant", "collaboration_instruction": "Answers the CTI team's questions in chat"},
        {"agent": "opencti-entity-insights", "collaboration_instruction": "Context on a triaged entity"},
        {"agent": "opencti-threat-hunt-creator", "collaboration_instruction": "Hunt package for a top threat"},
        {
            "agent": "opencti-detection-rule-converter",
            "collaboration_instruction": "Detections from the hunt package indicators",
        },
        {"agent": "opencti-dashboard-creator", "collaboration_instruction": "A PIR dashboard on request"},
        {"agent": "indicator-decay-guardian", "collaboration_instruction": "Re-checks stale indicators"},
        {"agent": "indicator-decay-judge", "collaboration_instruction": "Rules on a stale indicator"},
    ],
}
