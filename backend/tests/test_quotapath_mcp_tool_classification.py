"""The QuotaPath MCP server's tools ask a person before every change (#4716).

QuotaPath's public REST API v1 (the ``quotapath`` integration) has no plan
writes; its hosted MCP server (https://mcp.quotapath.com/api/mcp, offered as an
MCP preset) builds and edits compensation plans. A remote MCP tool is gated by
its name (``classify_tool_name``): these are the names QuotaPath publishes
(https://help.quotapath.com/en/articles/17316493-quotapath-mcp-available-tools),
pinned so a change to the classifier can never turn a plan write into an
unattended read.
"""

from __future__ import annotations

import pytest

from app.services.tool_classification import infer_tool_type

#: The plan builder tools: every one changes the workspace.
PLAN_WRITES = (
    "create_plan_from_spec",
    "update_plan_draft",
    "delete_plan_draft",
    "rollover_plan",
    "add_components_from_plan",
    "generate_plan_components",
    "add_quota",
    "update_quota",
    "delete_quota",
    "move_quota",
    "add_component",
    "update_component",
    "delete_component",
    "move_component",
    "add_folder",
    "update_folder",
    "delete_folder",
    "add_draw",
    "update_draw",
    "delete_draw",
    "set_draw_assignments",
    "assign_members",
    "unassign_members",
    "set_quota_assignments",
    "set_rate_assignments",
    "set_member_compensation",
    "calculate_rates",
    "create_team",
    "set_team_members",
    "set_team_managers",
    "archive_team",
    "unarchive_team",
    "create_mapping",
    "apply_mapping",
    "update_mapping",
    "remove_mapping",
    "publish_plan",
    "archive_plan",
)

#: Reads, and the previews QuotaPath requires before a live change (they change nothing).
READS = (
    "list_plans",
    "get_plan",
    "list_plan_assignments",
    "list_members",
    "list_teams",
    "list_earnings",
    "get_earnings_summary",
    "list_payouts",
    "preview_plan_change",
    "preview_publish",
    "preview_archive_plan",
    "get_workspace",
)


@pytest.mark.parametrize("name", PLAN_WRITES)
def test_every_plan_builder_tool_is_a_write(name: str) -> None:
    assert infer_tool_type(name) == "write"


@pytest.mark.parametrize("name", READS)
def test_reads_and_previews_run_unattended(name: str) -> None:
    assert infer_tool_type(name) == "read"
