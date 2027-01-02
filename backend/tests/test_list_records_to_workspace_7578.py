"""``to_workspace_path`` on a list tool: its records land in the workspace, one JSON object per line (#7578).

An agent that counts, groups or compares the rows of a list does it in code or
with ``sandbox_grep(group_by=...)`` instead of reading them. The four tools that
take the argument run here through the real dispatcher, their source's HTTP
answer mocked; the workspace store is in memory.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.integrations.providers.purview import PurviewClient, audit
from app.services.builtin_tools.media import build_code_interpreter_tool
from app.services.flow_runner import FlowWalker
from app.services.integration_tools import PROVIDER_TOOLS, _SafeIntegrationExecutor
from app.services.sandbox_workspace import local
from app.services.sandbox_workspace import session as session_module
from app.services.sandbox_workspace.local import BlobCache
from app.services.sandbox_workspace.store import MemoryWorkspaceStore
from app.tools.base import (
    WORKSPACE_PATH_ARGUMENT,
    CallableToolExecutor,
    CompositeToolExecutor,
    FileContext,
    ToolCall,
    ToolDefinition,
    ToolResult,
)

_TARGET = "data/rows.jsonl"
_DATABASE = "11111111-1111-1111-1111-111111111111"
_LIST_TOOLS = {
    "notion": "query_notion_database",
    "hubspot": "search_hubspot_companies",
    "planhat": "list_planhat_companies",
    "purview": "get_purview_audit_records",
}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MemoryWorkspaceStore:
    from app.core.config import settings

    monkeypatch.setattr(settings, "custom_tool_sandbox", "subprocess")
    monkeypatch.setattr(settings, "disable_code_interpreter", False)
    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)
    monkeypatch.setattr(local, "_cache", BlobCache(root=str(tmp_path / "cache"), max_bytes=64 * 1024 * 1024))
    memory = MemoryWorkspaceStore()
    monkeypatch.setattr(session_module, "default_store", lambda: memory)
    return memory


def _composite() -> CompositeToolExecutor:
    composite = CompositeToolExecutor()
    composite.set_file_context(FileContext())
    composite.add_tools(
        *build_code_interpreter_tool(user_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4())),
    )
    return composite


def _with_provider(provider: str) -> CompositeToolExecutor:
    composite = _composite()
    inner = _SafeIntegrationExecutor()
    composite.add_tools(PROVIDER_TOOLS[provider](build_dummy_token(provider), inner, refresh_fn=lambda: None), inner)
    return composite


def _with_list(
    result: ToolResult, *, meanwhile: Callable[[], None] = lambda: None, **declared: Any
) -> CompositeToolExecutor:
    """A composite whose ``list_things`` answers *result*; *meanwhile* is what happens while it runs."""
    composite = _composite()
    executor = CallableToolExecutor()

    async def list_things() -> ToolResult:
        meanwhile()
        return result

    executor.register("list_things", list_things)
    schema = {"type": "object", "properties": {}}
    composite.add_tools(
        [ToolDefinition(name="list_things", description="d", input_schema=schema, workspace_ingest=True, **declared)],
        executor,
    )
    return composite


async def _run(composite: CompositeToolExecutor, name: str, **arguments: Any) -> ToolResult:
    return await composite.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))


async def _to_workspace(composite: CompositeToolExecutor, name: str, **arguments: Any) -> ToolResult:
    return await _run(composite, name, **arguments, **{WORKSPACE_PATH_ARGUMENT: _TARGET})


async def _written(store: MemoryWorkspaceStore) -> bytes:
    (record,) = store.records.values()
    return await store.read_blob(record.id, store.files[record.id][_TARGET].sha256)


async def _records(store: MemoryWorkspaceStore) -> list[Any]:
    return [json.loads(line) for line in (await _written(store)).decode().splitlines()]


def _serve(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[str, dict[str, Any]], Any]
) -> list[tuple[str, dict[str, Any]]]:
    """Every HTTP request of the tools answered by *answer* (path, query and JSON body merged)."""
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_request(_self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
        path = httpx.URL(url).path
        sent = {**(kwargs.get("params") or {}), **(kwargs.get("json") or {})}
        calls.append((path, sent))
        return httpx.Response(200, json=answer(path, sent), request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return calls


# -- The ingest ---------------------------------------------------------------


async def test_a_list_is_written_one_record_per_line_and_answered_by_its_count(store: MemoryWorkspaceStore) -> None:
    rows = [{"name": "Zoé\u2028line", "n": 1}, {"name": "a\nb\x85c", "n": 2}]
    composite = _with_list(ToolResult("", "- Zoé\n- a", structured=rows))
    result = await _to_workspace(composite, "list_things")
    assert not result.is_error, result.content
    assert f"workspace/{_TARGET}" in result.content
    assert "2 records written, one JSON object per line." in result.content
    assert "Zoé" not in result.content and "NOT COMPLETE" not in result.content
    # A line break inside a value never cuts a record, for a reader that splits on any of them.
    assert await _records(store) == rows
    assert "Zoé" in (await _written(store)).decode()


async def test_an_empty_list_writes_an_empty_file_and_says_zero(store: MemoryWorkspaceStore) -> None:
    result = await _to_workspace(_with_list(ToolResult("", "Nothing found.", structured=[])), "list_things")
    assert "0 records written" in result.content
    assert await _written(store) == b""


@pytest.mark.parametrize(
    ("note", "said"),
    [
        ("Call again with after=20.", "NOT COMPLETE: Call again with after=20."),
        ("", "NOT COMPLETE: the source holds more than what was written."),
    ],
)
async def test_an_incomplete_list_says_so(store: MemoryWorkspaceStore, note: str, said: str) -> None:
    partial = ToolResult("", "- a", structured=[{"n": 1}], partial=True, structured_note=note)
    result = await _to_workspace(_with_list(partial), "list_things")
    assert "1 record written" in result.content and said in result.content


@pytest.mark.parametrize("structured", [None, {"total": 3}])
async def test_a_result_that_is_no_list_still_writes_its_text(store: MemoryWorkspaceStore, structured: Any) -> None:
    result = await _to_workspace(_with_list(ToolResult("", "three things", structured=structured)), "list_things")
    assert await _written(store) == b"three things"
    assert "record" not in result.content


async def test_a_file_the_call_brings_in_wins_over_its_records(store: MemoryWorkspaceStore) -> None:
    from app.llm.base import FileRef

    ref = FileRef.from_bytes(data=b"raw", filename="a.bin", content_type="application/octet-stream")
    result = await _to_workspace(_with_list(ToolResult("", "x", files=[ref], structured=[{"n": 1}])), "list_things")
    assert await _written(store) == b"raw"
    assert "record" not in result.content


@pytest.mark.parametrize("refused_at", ["while the tool runs", "at the write"])
async def test_records_the_workspace_refuses_are_returned(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore, refused_at: str
) -> None:
    """A list tool may answer with a receipt: its records never end up neither written nor shown."""

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise session_module.WorkspaceUnavailableError("the store is down")

    def go_down() -> None:
        if refused_at == "at the write":
            monkeypatch.setattr(session_module.WorkspaceSession, "put_bytes", refuse)
        else:
            monkeypatch.setattr(session_module.WorkspaceSession, "available", property(lambda _self: False))

    rows = [{"n": 1}, {"n": 2}]
    receipt = ToolResult("", "2 row(s).", structured=rows, partial=True, structured_note="Raise count.")
    result = await _to_workspace(_with_list(receipt, meanwhile=go_down), "list_things")
    assert "to_workspace_path ignored" in result.content
    assert "2 records returned" in result.content and "NOT COMPLETE: Raise count." in result.content
    assert [json.loads(line) for line in result.content.splitlines()[-2:]] == rows
    assert result.structured == rows and result.partial
    assert not store.records


async def test_a_tool_of_personal_records_is_not_offered_the_argument(store: MemoryWorkspaceStore) -> None:
    rows = ToolResult("", "- a person", structured=[{"email": "a@example.com"}])
    composite = _with_list(rows, personal_records=True)
    (definition,) = [d for d in composite.all_tools if d.name == "list_things"]
    assert WORKSPACE_PATH_ARGUMENT not in definition.input_schema["properties"]
    await _to_workspace(composite, "list_things")
    assert not store.records, "nothing is written even when the model passes the argument"


# -- The four tools -----------------------------------------------------------


@pytest.mark.parametrize(("provider", "tool"), _LIST_TOOLS.items())
def test_the_list_tool_is_offered_the_argument(store: MemoryWorkspaceStore, provider: str, tool: str) -> None:
    (definition,) = [d for d in _with_provider(provider).all_tools if d.name == tool]
    assert WORKSPACE_PATH_ARGUMENT in definition.input_schema["properties"]
    assert definition.answers_data and not definition.personal_records


def _companies(count: int, first: int = 0) -> list[dict[str, Any]]:
    return [{"id": str(i), "properties": {"name": f"Company {i}"}} for i in range(first, first + count)]


async def test_hubspot_companies_are_written_and_a_further_page_is_said(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    page = {"total": 3, "results": _companies(2), "paging": {"next": {"after": "2"}}}
    _serve(monkeypatch, lambda path, _sent: page if path.endswith("/search") else {"results": []})
    composite = _with_provider("hubspot")
    result = await _to_workspace(composite, "search_hubspot_companies", count=2, raw_values=True)
    assert await _records(store) == page["results"]
    assert "2 records written" in result.content and "Company 0" not in result.content
    assert "NOT COMPLETE: 3 match in HubSpot. Call again with after=2" in result.content


async def test_the_last_hubspot_page_is_complete_from_its_cursor(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    page = {"total": 3, "results": _companies(1, first=2)}
    _serve(monkeypatch, lambda path, _sent: page if path.endswith("/search") else {"results": []})
    composite = _with_provider("hubspot")
    shown = await _run(composite, "search_hubspot_companies", after="2", raw_values=True)
    assert not shown.partial
    written = await _to_workspace(composite, "search_hubspot_companies", after="2", raw_values=True)
    assert "1 record written" in written.content and "NOT COMPLETE" not in written.content


@pytest.mark.parametrize(
    ("returned", "partial"), [(3, False), (5, True)], ids=["shorter than asked", "as long as asked"]
)
async def test_planhat_companies_are_written_whole(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore, returned: int, partial: bool
) -> None:
    companies = [{"_id": str(i), "name": f"Company {i}", "custom": {"Tier": "A"}} for i in range(returned)]
    _serve(monkeypatch, lambda *_: companies)
    composite = _with_provider("planhat")
    result = await _to_workspace(composite, "list_planhat_companies", count=5)
    assert await _records(store) == companies
    assert f"{returned} records written" in result.content
    assert ("NOT COMPLETE" in result.content) is partial

    shown = await _run(composite, "list_planhat_companies", count=5)
    assert "Company 0 | Health" in shown.content
    assert shown.partial is partial
    assert [c["name"] for c in shown.structured] == [c["name"] for c in companies]
    assert all("custom" not in c for c in shown.structured)


def _row(number: int) -> dict[str, Any]:
    status = {"type": "select", "select": {"name": "Late"}}
    return {
        "object": "page",
        "id": f"p{number}",
        "url": f"https://notion.so/p{number}",
        "properties": {"Status": status},
    }


@pytest.mark.parametrize("output_format", ["text", "json"])
async def test_notion_rows_are_written_without_reading_each_page(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore, output_format: str
) -> None:
    def answer(path: str, _sent: dict[str, Any]) -> dict[str, Any]:
        if path.endswith("/query"):
            return {"results": [_row(1), _row(2)], "has_more": True, "next_cursor": "c2"}
        return {"data_sources": [{"id": "ds-1"}]}

    calls = _serve(monkeypatch, answer)
    result = await _to_workspace(
        _with_provider("notion"), "query_notion_database", database_id=_DATABASE, count=2, output_format=output_format
    )
    assert not result.is_error, result.content
    assert [(r["id"], r["properties"]["Status"]) for r in await _records(store)] == [("p1", "Late"), ("p2", "Late")]
    assert "2 records written" in result.content
    assert "NOT COMPLETE: More rows match than count=2: raise count." in result.content
    assert not [path for path, _sent in calls if "/blocks/" in path or "/pages/" in path]


async def test_a_notion_answer_without_rows_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    _serve(monkeypatch, lambda path, _sent: {} if path.endswith("/query") else {"data_sources": [{"id": "ds-1"}]})
    result = await _to_workspace(_with_provider("notion"), "query_notion_database", database_id=_DATABASE)
    assert result.is_error and "nothing was written" in result.content
    assert not store.records


# -- Purview ------------------------------------------------------------------

_SITES = ("https://example.sharepoint.com/sites/a", "https://example.sharepoint.com/sites/b")


def _audit_record(number: int) -> dict[str, Any]:
    return {
        "id": f"rec-{number:03d}",
        "createdDateTime": f"2026-11-06T{number // 60:02d}:{number % 60:02d}:00Z",
        "operation": "FileDownloaded",
        "service": "SharePoint",
        "userPrincipalName": "user@example.com",
        "auditData": {"SiteUrl": _SITES[number % 7 == 0], "ClientIP": "192.0.2.1", "EventData": "x" * 2000},
    }


class _Answer:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self.content = b"{}"
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _purview(monkeypatch: pytest.MonkeyPatch, count: int, *, status: str = "succeeded") -> CompositeToolExecutor:
    """A composite with the Purview tools, over one audit query of *count* records paged by 150."""
    records = [_audit_record(i) for i in range(count)]

    async def graph_request(_self: Any, _method: str, path: str, _action: str, **kwargs: Any) -> tuple[_Answer, None]:
        if not path.endswith("/records"):
            return _Answer({"id": "q-1", "status": status}), None
        start = int((kwargs.get("params") or {}).get("$skiptoken") or 0)
        body: dict[str, Any] = {"value": records[start : start + 150]}
        if start + 150 < count:
            body["@odata.nextLink"] = f"https://graph.microsoft.com/beta/records?$skiptoken={start + 150}"
        return _Answer(body), None

    monkeypatch.setattr(PurviewClient, "graph_request", graph_request)
    return _with_provider("purview")


async def test_every_purview_record_is_written_and_counted_per_site(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    composite = _purview(monkeypatch, 175)
    result = await _to_workspace(composite, "get_purview_audit_records", query_id="q-1", top=10)
    assert "175 records written" in result.content and "NOT COMPLETE" not in result.content
    records = await _records(store)
    assert len({r["id"] for r in records}) == 175
    assert {"time", "operation", "user", "ip", "site"} <= set(records[0])
    assert records[0]["ip"] == "192.0.2.1"
    assert len(records[0]["audit_data"]["EventData"]) == 2000, "the payload is whole in the file"

    grouped = await _run(
        composite, "sandbox_grep", pattern=".", path_prefix=_TARGET, group_by="site", time_field="time"
    )
    counts = {site: sum(r["site"] == site for r in records) for site in _SITES}
    assert sum(counts.values()) == 175 and all(counts.values())
    for site, count in counts.items():
        (line,) = [row for row in grouped.content.splitlines() if site in row]
        assert f"{count} (L" in line


async def test_purview_filters_and_order_apply_to_what_is_written(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    await _to_workspace(
        _purview(monkeypatch, 175),
        "get_purview_audit_records",
        query_id="q-1",
        order="newest_first",
        created_after="2026-11-06T02:50:00Z",
        audit_data_chars=0,
    )
    records = await _records(store)
    assert [r["id"] for r in records] == [f"rec-{i}" for i in range(174, 169, -1)]
    assert "audit_data" not in records[0]


async def test_the_purview_scan_cap_is_said(monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore) -> None:
    monkeypatch.setattr(audit, "_SCAN_MAX_RECORDS", 150)
    result = await _to_workspace(_purview(monkeypatch, 175), "get_purview_audit_records", query_id="q-1")
    assert "150 records written" in result.content
    assert "NOT COMPLETE" in result.content and "stopped at its cap of 150 records" in result.content


async def test_a_purview_search_still_running_never_reads_as_zero(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    composite = _purview(monkeypatch, 0, status="running")
    result = await _to_workspace(composite, "get_purview_audit_records", query_id="q-1")
    assert "0 records written" in result.content
    assert "NOT COMPLETE" in result.content and "status is 'running'" in result.content

    shown = await _run(composite, "get_purview_audit_records", query_id="q-1")
    assert shown.structured == [] and shown.partial


async def _flow_outputs(
    monkeypatch: pytest.MonkeyPatch, provider: str, operation: str, **parameters: Any
) -> dict[str, Any]:
    """What a flow's Integration node publishes for *operation* of the real provider tools."""
    integration = SimpleNamespace(id=uuid.uuid4(), provider=provider)

    async def build(*_args: Any, **_kwargs: Any) -> tuple[list[ToolDefinition], _SafeIntegrationExecutor]:
        inner = _SafeIntegrationExecutor()
        return PROVIDER_TOOLS[provider](build_dummy_token(provider), inner, refresh_fn=lambda: None), inner

    async def execute(_statement: Any) -> SimpleNamespace:
        return SimpleNamespace(scalar_one_or_none=lambda: integration)

    monkeypatch.setattr("app.services.integration_tools.build_integration_tools", build)
    walker: Any = object.__new__(FlowWalker)
    walker.db = SimpleNamespace(execute=execute)
    walker.user = SimpleNamespace(id=uuid.uuid4())
    walker._renderer = None
    walker.state = {}
    node = {"integration_id": str(integration.id), "operation": operation, "parameters": parameters}
    outputs: dict[str, Any] = (await walker._exec_integration(node)).outputs
    return outputs


@pytest.mark.parametrize(("count", "partial"), [(2, True), (5, False)])
async def test_a_flow_sees_that_a_planhat_list_stops_at_its_count(
    monkeypatch: pytest.MonkeyPatch, count: int, partial: bool
) -> None:
    _serve(monkeypatch, lambda *_: [{"_id": "1", "name": "A"}, {"_id": "2", "name": "B"}])
    outputs = await _flow_outputs(monkeypatch, "planhat", "list_planhat_companies", count=count)
    assert [item["name"] for item in outputs["items"]] == ["A", "B"]
    assert outputs["partial"] is partial
    assert ("more may exist" in outputs["partial_note"]) is partial


@pytest.mark.parametrize(
    ("count", "stopped", "note"),
    [(1, False, "More rows match than count=1"), (5, True, "Notion stopped the query early"), (5, False, "")],
    ids=["more rows than count", "stopped early", "complete"],
)
async def test_a_flow_sees_whether_notion_json_rows_are_complete(
    monkeypatch: pytest.MonkeyPatch, count: int, stopped: bool, note: str
) -> None:
    def answer(path: str, _sent: dict[str, Any]) -> dict[str, Any]:
        if path.endswith("/query"):
            status = {"request_status": {"type": "incomplete"}} if stopped else {}
            return {"results": [_row(1), _row(2)], "has_more": False, **status}
        return {"data_sources": [{"id": "ds-1"}]}

    _serve(monkeypatch, answer)
    outputs = await _flow_outputs(
        monkeypatch, "notion", "query_notion_database", database_id=_DATABASE, count=count, output_format="json"
    )
    assert json.loads(outputs["result"]) == outputs["fields"]
    assert outputs["fields"]["has_more"] is (count == 1)
    assert outputs["partial"] is bool(note)
    assert outputs["partial_note"].startswith(note) and bool(outputs["partial_note"]) is bool(note)


async def test_a_flow_sees_the_purview_scan_cap(monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore) -> None:
    monkeypatch.setattr(audit, "_SCAN_MAX_RECORDS", 150)
    _purview(monkeypatch, 175)
    outputs = await _flow_outputs(
        monkeypatch, "purview", "get_purview_audit_records", query_id="q-1", order="newest_first", top=150
    )
    assert len(outputs["items"]) == 150
    assert outputs["partial"] is True and outputs["partial_note"]


async def test_a_purview_page_keeps_its_text_and_gains_its_records(
    monkeypatch: pytest.MonkeyPatch, store: MemoryWorkspaceStore
) -> None:
    composite = _purview(monkeypatch, 175)
    page = await _run(composite, "get_purview_audit_records", query_id="q-1")
    assert "auditData: {" in page.content and page.partial
    assert page.structured[0]["site"] == _SITES[1] and "audit_data" not in page.structured[0]
    assert not store.records
