from __future__ import annotations

import uuid

import pytest

import app.services.integration_tools as integration_tools
from app.services.assignment_engine import (
    _format_missing_integration_notice,
    _format_missing_integration_prompt_note,
)


class _EmptyRowsResult:
    def scalars(self):
        return self

    def all(self):
        return []


class _FakeDB:
    async def execute(self, _statement):
        return _EmptyRowsResult()


@pytest.mark.asyncio
async def test_build_integration_tools_records_missing_binding_in_context():
    missing_id = str(uuid.uuid4())
    context: dict[str, object] = {"source": "assignment", "assignment": "Weekly XTM One Demo Audit"}

    defs, _executor = await integration_tools._build_integration_tools_inner(  # type: ignore[arg-type]
        _FakeDB(),
        {"hubspot": missing_id},
        context,
    )

    assert defs == []
    assert context["missing_integration_bindings"] == [
        {
            "binding_key": "hubspot",
            "provider": "hubspot",
            "integration_id": missing_id,
        }
    ]


def test_format_missing_integration_notice_markdown_and_html():
    missing = [
        {"provider": "hubspot", "integration_id": str(uuid.uuid4())},
    ]

    markdown_notice = _format_missing_integration_notice(missing, "markdown")
    html_notice = _format_missing_integration_notice(missing, "html")

    assert markdown_notice.startswith("⚠️ Tool Availability Notice:")
    assert "hubspot (" in markdown_notice
    assert html_notice.startswith("<p><strong>Tool Availability Notice:</strong>")


def test_the_notice_says_why_each_binding_was_skipped():
    from app.services.integration_credentials import INTEGRATION_NOT_VISIBLE_REASON, OWNER_LOST_ACCESS_REASON

    missing = [
        {"provider": "github", "integration_id": "a", "reason": INTEGRATION_NOT_VISIBLE_REASON},
        {"provider": "jira", "integration_id": "b", "reason": OWNER_LOST_ACCESS_REASON},
        {"provider": "notion", "integration_id": "c", "reason": "something_new"},
    ]

    notice = _format_missing_integration_notice(missing, "markdown")

    assert "github (a): not lent to the person the run acts for" in notice
    assert "jira (b): the agent's owner no longer has access to it" in notice
    # A reason the run cannot word is left out, never guessed.
    assert "notion (c)." in notice


def test_format_missing_integration_notice_empty_and_blank_entries():
    assert _format_missing_integration_notice([], "markdown") == ""
    # Entries that sanitize down to nothing fall back to "unknown".
    notice = _format_missing_integration_notice(
        [{"provider": "   ", "integration_id": ""}], "markdown"
    )
    assert "unknown" in notice


def test_format_missing_integration_notice_dedupes_and_truncates():
    dup = {"provider": "hubspot", "integration_id": "abc"}
    extras = [
        {"provider": f"provider{i}", "integration_id": ""} for i in range(4)
    ]
    notice = _format_missing_integration_notice([dup, dup, *extras], "markdown")

    # Duplicate (provider, id) pairs collapse to one label.
    assert notice.count("hubspot (abc)") == 1
    # 5 unique labels -> 3 shown + "+2 more".
    assert "+2 more" in notice
    assert "provider2" not in notice


def test_format_missing_integration_notice_escapes_html_and_control_chars():
    missing = [
        {"provider": "<script>alert(1)</script>", "integration_id": "x\ny"},
    ]

    html_notice = _format_missing_integration_notice(missing, "html")
    assert "<script>" not in html_notice
    assert "&lt;script&gt;" in html_notice

    markdown_notice = _format_missing_integration_notice(missing, "markdown")
    # Control characters are collapsed so labels stay single-line.
    assert "\n" not in markdown_notice.replace("⚠️", "")
    assert "x y" in markdown_notice


def test_format_missing_integration_prompt_note():
    missing = [
        {"provider": "hubspot", "integration_id": "a"},
        {"provider": "hubspot", "integration_id": "b"},
        {"provider": 'not"ion', "integration_id": ""},
    ]

    note = _format_missing_integration_prompt_note(missing)

    assert note.startswith("\n\n**Tool Availability Notice**")
    # Providers dedupe and are json.dumps-escaped.
    assert note.count('"hubspot"') == 1
    assert '"not\\"ion"' in note

    assert _format_missing_integration_prompt_note([]) == ""


def test_every_reason_a_run_skips_a_binding_for_is_worded_both_ways():
    """The tool gate's sentence and the run notice's few words: a new reason
    added to one map and not the other fails here."""
    from app.services import integration_credentials

    reasons = {
        value
        for name, value in vars(integration_credentials).items()
        if name.endswith("_REASON") and isinstance(value, str)
    }
    assert reasons
    for reason in reasons:
        assert integration_credentials.run_notice_reason(reason), reason
        assert integration_credentials.unavailable_integration_reasons(
            [{"provider": "github", "reason": reason}]
        ), reason
