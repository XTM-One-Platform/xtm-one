"""Custom-field support for the Jira integration.

Covers the gap reported in production: the integration could not surface custom
fields at all. These tests verify the three layers of the fix:
  1. ``format_issue`` renders populated custom fields (with their human labels).
  2. ``list_jira_fields`` resolves a field NAME to its ``customfield_<n>`` id.
  3. ``get_jira_issue`` renders a custom field value with its label.
  4. ``create_jira_issue`` / ``update_jira_issue`` send ``custom_fields`` in the
     ``fields`` payload.
  5. ``search_jira_issues`` shows the fields Jira returned, says which named ones
     are empty or were not returned, and never states a field it did not read.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.integrations.providers.jira import build_tools
from app.integrations.providers.jira._common import format_field_value, format_issue
from app.services.integration_tools import _SafeIntegrationExecutor
from app.tools.base import ToolCall

_ISSUES = "app.integrations.providers.jira.issues.jira_request"
_FIELDS = "app.integrations.providers.jira.fields.jira_request"
_ATTACH = "app.integrations.providers.jira.attachments.jira_request"


def test_format_issue_renders_custom_fields_with_labels():
    issue = {
        "key": "ENG-68",
        "names": {"customfield_11226": "Github url"},
        "fields": {
            "summary": "Dynamic users resolution",
            "status": {"name": "In Development"},
            "issuetype": {"name": "Story"},
            "priority": {"name": "High"},
            "assignee": {"displayName": "Romain"},
            "reporter": {"displayName": "JP"},
            "customfield_11226": "https://github.com/OpenCTI-Platform/opencti/pull/16618",
        },
    }
    out = format_issue(issue, detail=True)
    assert "Github url: https://github.com/OpenCTI-Platform/opencti/pull/16618" in out


def test_format_issue_renders_custom_field_object_value():
    issue = {
        "key": "ENG-1",
        "names": {"customfield_10050": "Team"},
        "fields": {
            "summary": "x",
            "customfield_10050": {"value": "Platform"},
        },
    }
    out = format_issue(issue, detail=True)
    assert "Team: Platform" in out


def test_format_issue_falls_back_to_field_id_without_names():
    issue = {
        "key": "ENG-2",
        "fields": {"summary": "x", "customfield_99999": "value-here"},
    }
    out = format_issue(issue, detail=True)
    assert "customfield_99999: value-here" in out


@pytest.mark.asyncio
async def test_list_jira_fields_resolves_name_to_custom_id():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_FIELDS, new_callable=AsyncMock) as mock_request:
        mock_request.return_value = (
            httpx.Response(
                200,
                json={
                    "total": 1,
                    "values": [
                        {
                            "id": "customfield_11226",
                            "name": "Github url",
                            "custom": True,
                            "schema": {"type": "string"},
                        }
                    ],
                },
            ),
            None,
        )
        result = await executor.execute_tool(
            ToolCall(
                id="f1",
                name="list_jira_fields",
                arguments={"query": "github", "field_type": "custom"},
            )
        )

    assert not result.is_error
    assert "customfield_11226" in result.content
    assert "Github url" in result.content
    # The name filter is forwarded to /field/search.
    assert mock_request.call_args.kwargs["params"]["query"] == "github"
    assert mock_request.call_args.kwargs["params"]["type"] == "custom"


@pytest.mark.asyncio
async def test_get_jira_issue_renders_custom_field_with_label():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_ISSUES, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            (
                httpx.Response(
                    200,
                    json={
                        "key": "ENG-68",
                        "names": {"customfield_11226": "Github url"},
                        "fields": {
                            "summary": "Dynamic users resolution",
                            "customfield_11226": "https://github.com/x/y/pull/16618",
                        },
                    },
                ),
                None,
            ),
            (httpx.Response(200, json={"comments": []}), None),
        ]
        result = await executor.execute_tool(
            ToolCall(id="i1", name="get_jira_issue", arguments={"issue_key": "ENG-68"})
        )

    assert not result.is_error
    assert "Github url: https://github.com/x/y/pull/16618" in result.content
    # The first call requests expand=names so the labels resolve.
    first_call = mock_request.call_args_list[0]
    assert "names" in first_call.kwargs["params"]["expand"]


@pytest.mark.asyncio
async def test_create_jira_issue_sends_custom_fields():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_ISSUES, new_callable=AsyncMock) as mock_request:
        mock_request.return_value = (
            httpx.Response(200, json={"key": "ENG-100", "id": "100"}),
            None,
        )
        result = await executor.execute_tool(
            ToolCall(
                id="c1",
                name="create_jira_issue",
                arguments={
                    "project_key": "ENG",
                    "summary": "New",
                    "custom_fields": {"customfield_11226": "https://github.com/x/y"},
                },
            )
        )

    assert not result.is_error
    assert "ENG-100" in result.content
    sent_fields = mock_request.call_args.kwargs["json"]["fields"]
    assert sent_fields["customfield_11226"] == "https://github.com/x/y"


@pytest.mark.asyncio
async def test_update_jira_issue_sends_custom_fields():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_ISSUES, new_callable=AsyncMock) as mock_request:
        mock_request.return_value = (httpx.Response(204, json=None), None)
        result = await executor.execute_tool(
            ToolCall(
                id="u1",
                name="update_jira_issue",
                arguments={
                    "issue_key": "ENG-68",
                    "custom_fields": {"customfield_11226": "https://github.com/x/z"},
                },
            )
        )

    assert not result.is_error
    sent_fields = mock_request.call_args.kwargs["json"]["fields"]
    assert sent_fields["customfield_11226"] == "https://github.com/x/z"


# ---------------------------------------------------------------------------
# format_field_value must never silently drop an object-shaped value: an object with only an ``id``, or an unknown shape, still renders.
# ---------------------------------------------------------------------------


def test_format_field_value_renders_id_only_object():
    assert format_field_value({"id": "42", "self": "https://x/42"}) == "42"


def test_format_field_value_renders_unknown_shape_compactly():
    # No known label key -> compact str fallback, never an empty string.
    rendered = format_field_value({"foo": "bar", "baz": 1})
    assert rendered != ""
    assert "foo" in rendered


def test_format_issue_renders_id_only_custom_field():
    issue = {
        "key": "ENG-5",
        "names": {"customfield_10010": "Sprint"},
        "fields": {"summary": "x", "customfield_10010": {"id": "42", "self": "https://x"}},
    }
    out = format_issue(issue, detail=True)
    assert "Sprint: 42" in out


# ---------------------------------------------------------------------------
# search_jira_issues `fields` argument coercion: a comma string
# is split into a list; an invalid type errors out instead of a Jira 400.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_fields_accepts_comma_separated_string():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_ISSUES, new_callable=AsyncMock) as mock_request:
        mock_request.return_value = (httpx.Response(200, json={"issues": []}), None)
        result = await executor.execute_tool(
            ToolCall(
                id="s1",
                name="search_jira_issues",
                arguments={
                    "jql": "project = ENG",
                    "fields": "summary, status ,customfield_11226",
                },
            )
        )

    assert not result.is_error
    assert mock_request.call_args.kwargs["json"]["fields"] == [
        "summary",
        "status",
        "customfield_11226",
    ]


@pytest.mark.asyncio
async def test_search_fields_rejects_invalid_type():
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)

    with patch(_ISSUES, new_callable=AsyncMock) as mock_request:
        result = await executor.execute_tool(
            ToolCall(
                id="s2",
                name="search_jira_issues",
                arguments={"jql": "project = ENG", "fields": {"bad": 1}},
            )
        )

    assert result.is_error
    assert "fields" in result.content.lower()
    mock_request.assert_not_called()


# ---------------------------------------------------------------------------
# download_jira_attachment inline (no-persistence) fallback must include the
# [[FILE:...]] marker instruction too.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_attachment_inline_fallback_includes_marker_instruction():
    executor = _SafeIntegrationExecutor()
    # No persist_file_fn -> the inline FileRef.from_bytes fallback is used.
    build_tools("cloud-id||token", executor)

    with patch(_ATTACH, new_callable=AsyncMock) as mock_request:
        mock_request.side_effect = [
            (
                httpx.Response(
                    200,
                    json={"filename": "report.txt", "mimeType": "text/plain", "size": 5},
                ),
                None,
            ),
            (httpx.Response(200, content=b"hello"), None),
        ]
        result = await executor.execute_tool(
            ToolCall(
                id="d1",
                name="download_jira_attachment",
                arguments={"attachment_id": "10001"},
            )
        )

    assert not result.is_error
    assert "[[FILE:" in result.content
    assert "verbatim" in result.content


# ---------------------------------------------------------------------------
# search_jira_issues output follows the requested fields: a field that was not
# read is never shown as empty, a named one is always accounted for (#7066).
# ---------------------------------------------------------------------------

_AGILE = "app.integrations.providers.jira.agile.jira_request"


async def _run(target: str, name: str, arguments: dict[str, Any], issues: list[dict[str, Any]]) -> str:
    executor = _SafeIntegrationExecutor()
    build_tools("cloud-id||token", executor)
    with patch(target, new_callable=AsyncMock) as mock_request:
        mock_request.return_value = (httpx.Response(200, json={"issues": issues}), None)
        result = await executor.execute_tool(ToolCall(id="r1", name=name, arguments=arguments))
    assert not result.is_error
    return result.content


async def _search(returned: dict[str, Any], requested: list[str] | None = None) -> str:
    arguments: dict[str, Any] = {"jql": "project = ENG"}
    if requested is not None:
        arguments["fields"] = requested
    return await _run(_ISSUES, "search_jira_issues", arguments, [{"id": "1", "key": "ENG-1", "fields": returned}])


@pytest.mark.asyncio
async def test_search_leaves_out_the_fields_that_were_not_requested() -> None:
    out = await _search({"status": {"name": "Open"}}, ["status"])
    assert out == "Found 1 issue(s):\n\nENG-1\n  Status: Open"


@pytest.mark.asyncio
async def test_search_says_unassigned_only_for_a_returned_null_assignee() -> None:
    assert "  Assignee: Unassigned" in await _search({"assignee": None}, ["assignee"])
    assert "  Assignee: Unassigned" in await _search({"summary": "x", "assignee": None})


@pytest.mark.asyncio
async def test_search_shows_the_requested_dates_and_resolution() -> None:
    returned = {
        "created": "2026-01-01T08:00:00.000+0000",
        "updated": "2026-01-02T08:00:00.000+0000",
        "duedate": "2026-01-03",
        "resolution": {"name": "Done"},
        "resolutiondate": "2026-01-04T08:00:00.000+0000",
        "parent": {"key": "ENG-9", "fields": {"summary": "Epic"}},
    }
    out = await _search(returned, list(returned))
    for line in (
        "Created: 2026-01-01T08:00:00.000+0000",
        "Updated: 2026-01-02T08:00:00.000+0000",
        "Due: 2026-01-03",
        "Resolution: Done",
        "Resolved: 2026-01-04T08:00:00.000+0000",
        "Parent: ENG-9 - Epic",
    ):
        assert f"  {line}" in out
    assert "Not returned" not in out


@pytest.mark.asyncio
async def test_search_without_fields_shows_dates_and_keeps_empty_fields_quiet() -> None:
    out = await _search(
        {
            "summary": "x",
            "priority": None,
            "labels": [],
            "created": "2026-01-01",
            "updated": "2026-01-02",
            "customfield_1": None,
        }
    )
    assert "Created: 2026-01-01" in out
    assert "Updated: 2026-01-02" in out
    assert "none" not in out
    assert "Not returned" not in out


@pytest.mark.asyncio
async def test_search_says_none_for_every_named_empty_field() -> None:
    returned: dict[str, Any] = {
        "priority": None,
        "labels": [],
        "duedate": None,
        "description": None,
        "environment": None,
        "customfield_1": None,
        "customfield_2": None,
    }
    named = [field for field in returned if field != "customfield_2"]
    out = await _search(returned, named)
    for label in ("Priority", "Labels", "Due", "Description", "environment", "customfield_1"):
        assert f"  {label}: none" in out
    assert "customfield_2" not in out


@pytest.mark.asyncio
async def test_search_truncates_a_requested_description() -> None:
    out = await _search({"description": "word " * 400}, ["description"])
    assert "  Description: word word" in out
    assert "read it with get_jira_issue" in out
    assert len(out) < 500


@pytest.mark.asyncio
async def test_search_renders_other_named_standard_fields() -> None:
    returned = {
        "creator": {"displayName": "Ada"},
        "comment": {"comments": [], "total": 3},
        "issuelinks": [{"type": {"outward": "blocks"}, "outwardIssue": {"key": "ENG-2"}}],
        "attachment": [{"id": "7", "filename": "log.txt"}],
        "watches": {"watchCount": 0},
    }
    out = await _search(returned, list(returned))
    for line in ("creator: Ada", "comment: 3 ", "issuelinks: blocks ENG-2", "attachment: log.txt", "watches: 0"):
        assert f"  {line}" in out


@pytest.mark.asyncio
async def test_search_names_the_requested_fields_jira_did_not_return() -> None:
    out = await _search({"summary": "x"}, ["summary", "dueDate", "Assignee"])
    assert "[Not returned by Jira: dueDate, Assignee." in out


@pytest.mark.asyncio
async def test_search_names_the_issues_a_field_is_missing_from() -> None:
    issues = [
        {"key": "ENG-1", "fields": {"parent": {"key": "ENG-9", "fields": {"summary": "Epic"}}}},
        {"key": "ENG-2", "fields": {}},
    ]
    out = await _run(_ISSUES, "search_jira_issues", {"jql": "project = ENG", "fields": ["parent"]}, issues)
    assert "[Not returned by Jira for some issues, hidden or without a value there: parent (ENG-2).]" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested",
    [["*all"], ["*navigable", "-comment"], ["-comment"], ["comment", "-comment"], ["key", "issuekey", "id"]],
)
async def test_search_expects_no_field_for_wildcards_exclusions_and_the_key(requested: list[str]) -> None:
    assert "Not returned" not in await _search({"summary": "x"}, requested)


@pytest.mark.asyncio
async def test_search_says_which_wildcard_fields_it_does_not_show() -> None:
    out = await _search({"summary": "x", "creator": {"displayName": "Ada"}, "environment": None}, ["*all"])
    assert "name them in 'fields' to read them: creator.]" in out


@pytest.mark.asyncio
async def test_sprint_issues_show_only_the_returned_fields() -> None:
    issues = [{"key": "ENG-1", "fields": {"summary": "x", "status": {"name": "Open"}, "assignee": None}}]
    out = await _run(_AGILE, "get_jira_sprint_issues", {"sprint_id": 4}, issues)
    assert "ENG-1: x\n  Status: Open\n  Assignee: Unassigned" in out
    assert "Reporter" not in out
    assert "?" not in out


def test_issue_detail_states_no_assignee_it_did_not_read() -> None:
    out = format_issue({"key": "ENG-1", "fields": {"summary": "x", "status": {"name": "Open"}}}, detail=True)
    assert "Unassigned" not in out
    assert "  Reporter: ?" in out
    assert "  Assignee: Unassigned | Reporter: ?" in format_issue(
        {"key": "ENG-1", "fields": {"summary": "x", "assignee": None}}, detail=True
    )
