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

"""How a built-in group is wired into a turn: its sub-suites.

Some built-in groups are wired function by function under internal
sub-suite keys: the ``observability`` group wires its trace tools under
``inspect_my_traces`` / ``inspect_agent_traces``, the ``coordination`` group
its work items, shared state and workset tools under ``work_items``,
``shared_state`` and ``workset``, and so on. A sub-suite key is an internal
wiring key, never a built-in id: it is not accepted from an agent, an
assignment, a settings row or any API (``BUILTIN_TOOL_GROUPS`` holds the ids
a caller may name, and every write path refuses anything else).

- :data:`GROUP_SUB_SUITES` maps a group to its sub-suites and the functions
  each wires. The function tuples are pinned against the builders by
  ``tests/test_builtin_tool_wiring.py``.
- :func:`builtin_wiring_keys` turns a stored selection (current group ids and
  their ``builtin_allowed_tools``) into the keys a turn wires from: each group
  present plus the sub-suites whose own functions its allow list keeps.
- :func:`caller_may_run` answers whether a platform function is offered to the
  caller (:data:`PLATFORM_ADMIN_FUNCTIONS`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

#: Group -> sub-suite key -> the functions the sub-suite wires, in wiring order.
GROUP_SUB_SUITES: dict[str, dict[str, tuple[str, ...]]] = {
    "observability": {
        "inspect_my_traces": ("inspect_my_traces", "get_trace_payload"),
        "inspect_agent_traces": ("inspect_agent_traces", "get_trace_payload"),
    },
    "design": {
        "template_search": ("search_templates", "get_template"),
        "template_authoring": (
            "create_template",
            "update_template",
            "delete_template",
            "attach_template_asset",
            "detach_template_asset",
            "validate_presentation",
        ),
        "document_vision": (
            "render_source_pages",
            "inspect_pptx_identity",
            "inspect_html_identity",
            "compare_palette",
        ),
    },
    "web": {
        "web_fetch": ("web_fetch", "fetch_image_asset"),
        "browser": ("browser",),
    },
    "cti": {
        "stix_bundle_validator": ("stix_bundle_validator",),
        "fimi_analytics": (
            "compare_stix_bundles",
            "analyze_stix_timeline",
            "compute_fimi_metrics",
            "run_statistical_test",
            "compute_fimi_derived_metrics",
        ),
    },
    "coordination": {
        "work_items": (
            "create_work_item",
            "update_work_item",
            "list_work_items",
            "get_work_item",
            "claim_work_item",
            "complete_work_item",
            "delegate_to_assignment",
            # Programs ride with work items (services/work_item_programs.py).
            "list_programs",
            "get_program_status",
            # An agent DMs a waiting item's decision card (#1156).
            "send_decision_card",
            # The person's notification bell, read (#2198) and marked read (#2994).
            "list_my_notifications",
            "dismiss_my_notifications",
        ),
        "shared_state": (
            "get_shared_state",
            "set_shared_state",
            "list_shared_state",
            "resolve_shared_state",
            "delete_shared_state",
            # The friction ledger rides with shared state (services/frictions.py).
            "record_friction",
            "list_frictions",
            "dispose_friction",
            # Per-object timers ride with shared state (services/platform_timers.py).
            "arm_timer",
            "cancel_timer",
            "list_timers",
        ),
        "workset": (
            "workset_add_item",
            "workset_next_pending",
            "workset_set_summary",
            "workset_set_priority",
            "workset_discard_item",
            "workset_list_items",
            "workset_search",
            "workset_read_item",
            "workset_digest",
            "workset_progress",
            "workset_declare_total",
            "workset_seal",
            "workset_resolve",
        ),
    },
    "files": {
        "generate_file": (
            "generate_file",
            "read_file_content",
            "query_file_json",
            "edit_file_content",
            "annotate_file",
            "delete_conversation_file",
            "render_html_to_image",
        ),
        "generate_image": ("generate_image",),
    },
    # One platform group with four sub-areas. The trace functions the
    # ``agent_builder`` sub-suite wires stay owned by ``observability`` (listed
    # first in the catalog); ``agent_chat._turn_trace_tool_ids`` wires them from it.
    "platform": {
        "agent_builder": (
            "list_agent_templates",
            "list_available_resources",
            "create_agent",
            "clone_agent",
            "run_agent_once",
            "list_integration_tools",
            "create_assignment",
            "get_agent",
            "list_agents",
            "list_groups",
            "list_runs",
            "cancel_runs",
            "get_run",
            "update_agent",
            "delete_agent",
            "list_assignments",
            "get_assignment",
            "update_assignment",
            "delete_assignment",
            "trigger_assignment",
            "list_knowledge_bases",
            "create_knowledge_base",
            "add_kb_document",
            "list_custom_tools",
            "get_custom_tool",
            "list_integrations",
            "create_custom_tool",
            "update_custom_tool",
            "delete_custom_tool",
            "list_platform_events",
            "watch_platform_event",
            "list_platform_event_watches",
            "cancel_platform_event_watch",
            "list_integration_catalog",
            "get_integration",
            "create_integration",
            "update_integration",
            "delete_integration",
            "request_integration_sign_in",
            "cancel_integration_sign_in",
            "import_agent_memory",
            "list_prompts",
            "get_prompt",
            "create_prompt",
            "update_prompt",
            "delete_prompt",
            "list_skills",
            "search_config_text",
            "get_skill",
            "create_skill",
            "update_skill",
            "delete_skill",
            "list_variables",
            "get_variable",
            "create_variable",
            "update_variable",
            "delete_variable",
            "list_mcp_servers",
            "get_mcp_server",
            "create_mcp_server",
            "update_mcp_server",
            "delete_mcp_server",
            "get_knowledge_base",
            "update_knowledge_base",
            "delete_knowledge_base",
            "list_kb_documents",
            "get_kb_document",
            "delete_kb_document",
            "update_kb_document",
            "list_workspaces",
            "get_workspace",
            "create_workspace",
            "update_workspace",
            "delete_workspace",
            "set_default_workspace",
            "update_workspace_knowledge_bases",
            "list_conversations",
            "move_conversations_to_workspace",
            "list_agent_accounts",
            "get_agent_account",
            "list_agent_account_options",
            "create_agent_account",
            "update_agent_account",
            "edit_agent_account_rule",
            "delete_agent_account",
            "preview_agent_account_decision",
            "list_agent_account_decisions",
            "list_agent_intent_bindings",
            "bind_agent_to_intent",
            "unbind_agent_from_intent",
            "get_knowledge_base_sources",
            "update_knowledge_base_source",
            "resync_knowledge_base",
            "inspect_my_traces",
            "inspect_agent_traces",
            "get_trace_payload",
            "list_evaluations",
            "get_evaluation",
            "list_evaluation_runs",
            "get_evaluation_run_values",
            "trigger_evaluation",
            "get_placebo_comparison",
            "compare_evaluation_runs",
            "get_agent_feedback",
            "inspect_github_repository",
            "read_github_file",
            "preview_github_dataset_conversion",
            "import_github_dataset",
            "list_training_plan",
            "get_training_job",
            "next_training_job",
            "plan_training_job",
            "update_training_plan",
            "start_training_job",
            "cancel_training_job",
            "rerun_training_job",
            "deliver_training_job",
        ),
        "fleets": (
            "list_fleets",
            "get_fleet",
            "create_fleet",
            "update_fleet",
            "set_fleet_automations",
            "reset_fleet",
            "delete_fleet",
            "set_fleet_members",
            "set_fleet_exposure",
            "share_fleet_workspace",
            "set_fleet_member_parent",
            "move_fleet_member",
            "get_fleet_prerequisites",
            "get_fleet_setup",
            "get_fleet_health",
            "dismiss_fleet_health_findings",
            "confirm_fleet_prerequisite",
            "regenerate_fleet_documentation",
            "list_fleet_doc_findings",
            "export_fleet_spec",
            "apply_fleet_spec",
            "generate_fleet_spec",
        ),
        "flow_builder": (
            "get_node_catalog",
            "list_flows",
            "get_flow",
            "get_flow_examples",
            "validate_flow_graph",
            "create_flow",
            "update_flow_graph",
            "create_flow_event_type",
            "list_flow_event_types",
            "run_flow",
            "get_flow_run",
            "activate_flow",
            "deactivate_flow",
        ),
        # ROI and outcomes as agent tools (#10006 S2): read the report, declare what a subject counts.
        "roi": (
            "list_roi_units",
            "get_roi_declarations",
            "set_roi_declaration",
            "delete_roi_declaration",
            "get_roi_report",
            "list_roi_records",
            "get_roi_chat_series",
            "adjust_roi_chat_line",
            # The unit catalog (#11881): the handlers refuse a caller who is not an administrator.
            "create_roi_unit",
            "update_roi_unit",
            "archive_roi_unit",
        ),
    },
}

#: Sub-suite key -> the group it belongs to.
SUB_SUITE_GROUP: dict[str, str] = {key: group for group, subs in GROUP_SUB_SUITES.items() for key in subs}

#: Sub-suites behind a feature flag: an unscoped group wires such a sub-suite
#: only while the flag is on; a group whose allow list names one of its
#: functions wires it whatever the flag.
SUB_SUITE_FEATURE_FLAGS: dict[str, str] = {"flow_builder": "FLOW_BUILDER"}

#: Functions of the platform group a caller who is not an administrator may
#: never run: each handler refuses such a caller outright (``cancel_runs``,
#: the evaluation reads and trigger). Sam's decision 2: the group
#: stays on by default, and these are not wired into a non-admin's turn
#: instead of being refused after the call. Everything else in the group is
#: scoped per entity by the handler (a company-managed write needs an admin,
#: the rest acts within what the caller may manage).
PLATFORM_ADMIN_FUNCTIONS: frozenset[str] = frozenset(
    {
        "cancel_runs",
        "list_evaluations",
        "get_evaluation",
        "list_evaluation_runs",
        "get_evaluation_run_values",
        "trigger_evaluation",
        "get_placebo_comparison",
        "compare_evaluation_runs",
        # The GitHub dataset import (#3420): the dataset routes are an administrator's.
        "inspect_github_repository",
        "read_github_file",
        "preview_github_dataset_conversion",
        "import_github_dataset",
        # The Training planning board: training jobs are an administrator's (dev-docs/training.md).
        "list_training_plan",
        "get_training_job",
        "next_training_job",
        "plan_training_job",
        "update_training_plan",
        "start_training_job",
        "cancel_training_job",
        "rerun_training_job",
        "deliver_training_job",
    }
)


def caller_may_run(name: str, *, is_admin: bool) -> bool:
    """Whether a platform function is offered to the caller (decision 2)."""
    return is_admin or name not in PLATFORM_ADMIN_FUNCTIONS


def sub_suite_group(key: str) -> str | None:
    """The group a sub-suite key wires for, ``None`` for any other key."""
    return SUB_SUITE_GROUP.get(key)


def sub_suite_functions(key: str) -> tuple[str, ...]:
    """The functions a sub-suite key wires (empty for any other key)."""
    group = SUB_SUITE_GROUP.get(key)
    return GROUP_SUB_SUITES[group][key] if group else ()


def group_sub_suites(group_id: str) -> tuple[str, ...]:
    """The sub-suite keys of *group_id*, in wiring order (empty when it has none)."""
    return tuple(GROUP_SUB_SUITES.get(group_id, {}))


def group_sub_suite_functions(group_id: str) -> tuple[str, ...]:
    """Every function the sub-suites of *group_id* wire, in wiring order."""
    out: list[str] = []
    for key in group_sub_suites(group_id):
        out.extend(fn for fn in sub_suite_functions(key) if fn not in out)
    return tuple(out)


def builtin_wiring_keys(
    tool_ids: Iterable[str] | None,
    allowed_map: Mapping[str, list[str] | None] | None,
) -> list[str]:
    """The keys a turn wires from: each group of *tool_ids*, then its sub-suites.

    *tool_ids* are current built-in group ids (the write paths refuse any
    other). Each group present is kept and followed by the sub-suites whose
    own functions (those no other sub-suite of the group shares) its allow
    list keeps: an unscoped group wires every sub-suite but those whose
    feature flag is off (:data:`SUB_SUITE_FEATURE_FLAGS`).
    """
    flags_off = _flags_off()
    out: list[str] = []
    for raw in tool_ids or ():
        tool_id = str(raw)
        if tool_id not in out:
            out.append(tool_id)
        subs = group_sub_suites(tool_id)
        if not subs:
            continue
        keep = (allowed_map or {}).get(tool_id)
        for key in subs:
            shared = {fn for other in subs if other != key for fn in sub_suite_functions(other)}
            own = [fn for fn in sub_suite_functions(key) if fn not in shared]
            if keep is None and key in flags_off:
                continue
            if (keep is None or any(fn in keep for fn in own)) and key not in out:
                out.append(key)
    return out


def turn_builtin_keys(
    tool_ids: Iterable[str] | None,
    allowed_map: Mapping[str, list[str] | None] | None,
    *,
    sandbox: bool = False,
) -> list[str]:
    """The keys an agent turn wires from its built-in selection *tool_ids*.

    The deck companions (``ensure_deck_tools``), then :func:`builtin_wiring_keys`,
    then, for a sandbox copy, without the groups no copy carries
    (``sandbox_tool_ids``). One expansion for the turn and for the evaluation
    variants, which refuse to remove a group it adds back.
    """
    from app.services.builtin_tools import ensure_deck_tools
    from app.services.health.sandbox.copies import sandbox_tool_ids

    keys = builtin_wiring_keys(ensure_deck_tools(list(tool_ids or ())), allowed_map)
    return sandbox_tool_ids(keys) if sandbox else keys


def seed_selection(
    groups: Iterable[str] = (),
    *,
    sub_suites: Iterable[str] = (),
    allowed: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    """A seeded agent's built-in selection, written in current group ids.

    *groups* are bound whole; each sub-suite of *sub_suites* binds its group
    scoped to the sub-suite's functions (several sub-suites of one group add
    up); *allowed* adds explicit lists. A group a sub-suite scoped is a list
    the platform wrote (``implicit_builtin_scope``, #39): the functions later
    releases add to the group reach the agent. Sub-suite keys are code-side
    composition only: they never reach a stored row or an API.
    """
    ids: list[str] = list(dict.fromkeys(str(group) for group in groups))
    scoped: dict[str, list[str]] = {}
    for key in sub_suites:
        group = SUB_SUITE_GROUP[key]
        if group not in ids:
            ids.append(group)
        if group in groups:
            continue
        names = scoped.setdefault(group, [])
        names.extend(fn for fn in GROUP_SUB_SUITES[group][key] if fn not in names)
    # Every sub-suite of a group named, none behind a flag: the group is bound whole.
    for group in list(scoped):
        whole = set(scoped[group]) >= set(group_sub_suite_functions(group))
        if whole and not any(key in SUB_SUITE_FEATURE_FLAGS for key in group_sub_suites(group)):
            del scoped[group]
    implicit = [group for group in scoped if group not in (allowed or {})]
    for group, names in (allowed or {}).items():
        if group not in ids:
            ids.append(group)
        scoped[group] = list(dict.fromkeys([*scoped.get(group, []), *names]))
    return {
        "builtin_tool_ids": ids,
        "builtin_allowed_tools": scoped or None,
        "implicit_builtin_scope": implicit,
    }


def _flags_off() -> frozenset[str]:
    """The sub-suites of ``SUB_SUITE_FEATURE_FLAGS`` whose flag is off now."""
    if not SUB_SUITE_FEATURE_FLAGS:
        return frozenset()
    from app.core.feature_flags import is_feature_enabled

    return frozenset(key for key, flag in SUB_SUITE_FEATURE_FLAGS.items() if not is_feature_enabled(flag))
