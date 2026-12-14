"""``get_opencti_container_full`` in a draft marks each member and offers a live view (#5111).

A fake OpenCTI holds a container with 3 live members; a draft adds one
(``draft_operation: create``) and removes one. The default read in the draft
marks the added member ``draft-added`` and the others ``live``; ``view="live"``
reads the live container without the draft id; ``view="both"`` lists the 4
members marked live, draft-added or draft-removed. The run's draft header is
never changed, and a read without a draft is the read it always was.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.opencti import build_tools
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

_DRAFT = "draft-1"


def _member(i: str, operation: str | None = None) -> dict:
    node = {"id": i, "entity_type": "Malware", "name": f"Malware {i}", "description": f"about {i}"}
    if operation is not None:
        node["draftVersion"] = {"draft_operation": operation}
    return node


_LIVE = [_member("m-1"), _member("m-2"), _member("m-3")]
# In the draft: m-1 and m-2 kept, m-3 removed, m-4 added.
_IN_DRAFT = [_member("m-1"), _member("m-2", "update_linked"), _member("m-4", "create")]
# The live container reports more members than the compared window.
_LIVE_HAS_MORE = False


async def _call(arguments: dict, *, draft: str | None) -> tuple[object, list[dict], dict]:
    executor = CallableToolExecutor()
    scope = {"opencti-draft-id": draft} if draft else {}
    build_tools("https://octi.test||static-token", executor, scope_headers=scope)
    sent: list[dict] = []

    async def _fake(self, method, url, **kwargs):
        body = kwargs.get("json") or json.loads(kwargs.get("content") or "{}")
        headers = kwargs.get("headers") or {}
        in_draft = bool(headers.get("opencti-draft-id"))
        query = body.get("query", "")
        sent.append({"draft": headers.get("opencti-draft-id"), "query": query})
        members = _IN_DRAFT if in_draft else _LIVE
        if "draftVersion" not in query:
            members = [{k: v for k, v in m.items() if k != "draftVersion"} for m in members]
        container = {
            "id": "case-1",
            "entity_type": "Case-Incident",
            "name": "Case",
            "objects": {
                "edges": [{"node": dict(m)} for m in members],
                "pageInfo": {
                    "endCursor": None,
                    "hasNextPage": _LIVE_HAS_MORE and not in_draft,
                    "globalCount": len(members),
                },
            },
        }
        return httpx.Response(200, json={"data": {"stixDomainObject": container}}, request=httpx.Request("POST", url))

    with patch.object(httpx.AsyncClient, "request", _fake):
        result = await executor.execute_tool(
            ToolCall(id="1", name="get_opencti_container_full", arguments={"container_id": "case-1", **arguments})
        )
    return result, sent, scope


def _marks(result) -> dict[str, tuple[str, str]]:
    return {e["id"]: (e["membership"], e["draft_operation"]) for e in result.structured["entities"]}


@pytest.mark.asyncio
async def test_the_default_draft_read_marks_the_added_member():
    result, sent, scope = await _call({"compact": True}, draft=_DRAFT)
    assert _marks(result) == {
        "m-1": ("live", "live"),
        "m-2": ("live", "update_linked"),
        "m-4": ("draft-added", "create"),
    }
    assert "Malware m-4 (ID: m-4) [draft-added]" in result.content
    assert "Malware m-1 (ID: m-1) [live]" in result.content
    assert "Malware m-2 (ID: m-2) [live, draft_operation update_linked]" in result.content
    assert "draftVersion" in sent[0]["query"] and sent[0]["draft"] == _DRAFT
    assert scope["opencti-draft-id"] == _DRAFT


@pytest.mark.asyncio
async def test_the_live_view_sends_no_draft_id_and_lists_the_live_members():
    result, sent, scope = await _call({"view": "live"}, draft=_DRAFT)
    assert [e["id"] for e in result.structured["entities"]] == ["m-1", "m-2", "m-3"]
    assert [s["draft"] for s in sent] == [""], "the live graph: an empty draft header, no draft id"
    assert "[live]" not in result.content and "draft-added" not in result.content
    assert scope["opencti-draft-id"] == _DRAFT, "the run's draft is unchanged"


@pytest.mark.asyncio
async def test_both_lists_four_members_marked_live_added_or_removed():
    result, sent, scope = await _call({"view": "both"}, draft=_DRAFT)
    assert _marks(result) == {
        "m-1": ("live", "live"),
        "m-2": ("live", "update_linked"),
        "m-4": ("draft-added", "create"),
        "m-3": ("draft-removed", "removed_from_container"),
    }
    assert "Malware m-3 (ID: m-3) [draft-removed]" in result.content
    assert sorted(s["draft"] for s in sent) == ["", _DRAFT, _DRAFT]
    assert scope["opencti-draft-id"] == _DRAFT
    assert isinstance(result, ToolResult) and result.structured is not None
    assert result.structured["membership_exact"] is True
    assert "membership markers compare" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [None, "both"])
async def test_a_container_larger_than_the_window_says_the_markers_are_bounded(view: str | None) -> None:
    global _LIVE_HAS_MORE
    _LIVE_HAS_MORE = True
    try:
        result, _, _ = await _call({"view": view} if view else {}, draft=_DRAFT)
    finally:
        _LIVE_HAS_MORE = False
    assert isinstance(result, ToolResult) and result.structured is not None
    assert result.structured["membership_exact"] is False
    assert "Note: membership markers compare the first 1000 members" in result.content


@pytest.mark.asyncio
async def test_a_member_the_draft_deletes_is_marked_removed():
    global _IN_DRAFT
    saved = _IN_DRAFT
    _IN_DRAFT = [*saved, _member("m-3", "delete")]
    try:
        result, _, _ = await _call({}, draft=_DRAFT)
    finally:
        _IN_DRAFT = saved
    assert _marks(result)["m-3"] == ("draft-removed", "delete")


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [None, "draft", "both", "live"])
async def test_without_a_draft_the_read_is_unchanged(view):
    arguments = {"view": view} if view else {}
    result, sent, _ = await _call(arguments, draft=None)
    assert len(sent) == 1
    assert "draftVersion" not in sent[0]["query"]
    assert [e["id"] for e in result.structured["entities"]] == ["m-1", "m-2", "m-3"]
    assert "membership" not in result.structured["entities"][0]
    assert "[live]" not in result.content


@pytest.mark.asyncio
async def test_an_unknown_view_is_refused():
    result, sent, _ = await _call({"view": "staged"}, draft=_DRAFT)
    assert "Unknown view" in str(getattr(result, "content", result))
    assert sent == []
