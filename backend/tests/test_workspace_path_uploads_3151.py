"""The drive and Teams file uploads take a sandbox workspace file (#3151).

``upload_microsoft_drive_file``, ``send_microsoft_chat_file``,
``send_microsoft_channel_file`` and ``upload_google_drive_file`` declare
``workspace_files=("file_id",)``: with a workspace the run is offered
``workspace_path``, the bytes are handed to the tool as a one-call reference
(no conversation file, no storage object, no download card), and a bad path
is refused before the tool runs. Synthetic fixtures only: an in-memory
workspace store and an httpx mock transport for Graph.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from app.integrations import file_delivery
from app.integrations.providers import google
from app.integrations.providers import microsoft as ms
from app.services.builtin_tools.media import build_code_interpreter_tool
from app.services.sandbox_workspace import local
from app.services.sandbox_workspace import session as session_module
from app.services.sandbox_workspace.local import BlobCache
from app.services.sandbox_workspace.store import MemoryWorkspaceStore
from app.tools.base import (WORKSPACE_FILE_ARGUMENT, CallableToolExecutor,
                            CompositeToolExecutor, FileContext, ToolCall)

MB = 1024 * 1024
UPLOADS = ("upload_microsoft_drive_file", "send_microsoft_chat_file", "send_microsoft_channel_file")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> MemoryWorkspaceStore:
    from app.core.config import settings

    monkeypatch.setattr(settings, "custom_tool_sandbox", "subprocess")
    monkeypatch.setattr(settings, "disable_code_interpreter", False)
    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)
    monkeypatch.setattr(settings, "code_interpreter_package_allowlist", "")
    monkeypatch.setattr(local, "_cache", BlobCache(root=str(tmp_path / "cache"), max_bytes=64 * MB))
    memory = MemoryWorkspaceStore()
    monkeypatch.setattr(session_module, "default_store", lambda: memory)
    return memory


class FakeGraph:
    """Routes ``(method, path)`` to canned responses and records every request."""

    def __init__(self) -> None:
        self.routes: list[tuple[str, str, Any]] = []
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, response: Any) -> None:
        self.routes.append((method.upper(), path, response))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for method, path, response in self.routes:
            if request.method == method and request.url.path == path:
                answer: httpx.Response = response(request)
                return answer
        raise AssertionError(f"no fake route for {request.method} {request.url}")


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    async def _public(url: str) -> str:
        return url

    monkeypatch.setattr(file_delivery, "validate_outbound_url_async", _public)
    return fake


def _json(payload: Any, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _request: httpx.Response(status, json=payload)


def _composite(*, with_google: bool = False) -> tuple[CompositeToolExecutor, Any]:
    composite = CompositeToolExecutor()
    composite.set_file_context(FileContext())
    definitions, sandbox = build_code_interpreter_tool(user_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4()))
    composite.add_tools(definitions, sandbox)
    microsoft = CallableToolExecutor()
    composite.add_tools(ms.build_tools("tok", microsoft), microsoft)
    if with_google:
        drive = CallableToolExecutor()
        composite.add_tools(google.build_tools("tok", drive), drive)
    return composite, sandbox


def _offered(composite: CompositeToolExecutor) -> dict[str, Any]:
    return {d.name: d for d in composite.all_tools}


def _files(composite: CompositeToolExecutor) -> set[str]:
    assert composite.file_context is not None
    return {f.file_id for f in composite.file_context.list_files()}


async def test_the_uploads_are_offered_workspace_path_and_no_longer_require_file_id(
    store: MemoryWorkspaceStore,
) -> None:
    composite, _ = _composite(with_google=True)
    offered = _offered(composite)
    for name in (*UPLOADS, "upload_google_drive_file"):
        definition = composite.get_tool_definition(name)
        assert definition is not None and definition.workspace_files == ("file_id",), name
        schema = offered[name].input_schema
        assert WORKSPACE_FILE_ARGUMENT in schema["properties"], name
        assert "file_id" not in schema.get("required", []), name
    plain = CompositeToolExecutor()
    microsoft = CallableToolExecutor()
    plain.add_tools(ms.build_tools("tok", microsoft), microsoft)
    for name in UPLOADS:
        assert WORKSPACE_FILE_ARGUMENT not in {d.name: d for d in plain.all_tools}[name].input_schema["properties"]


async def test_a_drive_upload_from_workspace_path_sends_the_bytes_and_leaves_no_conversation_file(
    store: MemoryWorkspaceStore, graph: FakeGraph
) -> None:
    composite, sandbox = _composite()
    await sandbox.session.put_bytes("work/log.xlsx", b"PK\x03\x04 weekly log")
    site = "contoso.sharepoint.com,11111111-2222,33333333-4444"
    graph.on(
        "PUT",
        f"/v1.0/sites/{site}/drive/root:/Legal/log.xlsx:/content",
        _json({"id": "I1", "webUrl": "https://contoso.sharepoint.com/sites/x/log.xlsx"}, status=201),
    )
    before = _files(composite)

    result = await composite.execute_tool(
        ToolCall(
            id="u1",
            name="upload_microsoft_drive_file",
            arguments={WORKSPACE_FILE_ARGUMENT: "work/log.xlsx", "folder": "Legal", "site_id": site},
        )
    )

    assert not result.is_error, result.content
    assert "Web URL: https://contoso.sharepoint.com/sites/x/log.xlsx" in result.content
    assert [r.content for r in graph.requests if r.method == "PUT"] == [b"PK\x03\x04 weekly log"]
    assert _files(composite) == before
    assert "[[FILE:" not in result.content
    assert not result.files


async def test_a_channel_file_from_workspace_path_is_posted_without_a_conversation_file(
    store: MemoryWorkspaceStore, graph: FakeGraph
) -> None:
    composite, sandbox = _composite()
    await sandbox.session.put_bytes("out/report.pdf", b"%PDF-1.7 report")
    item = {
        "id": "I1",
        "name": "report.pdf",
        "eTag": '"{11111111-2222-3333-4444-555555555555},1"',
        "webUrl": "https://contoso.sharepoint.com/sites/sales/General/report.pdf",
    }
    channel = "/v1.0/teams/T1/channels/19:c@thread.tacv2"
    graph.on("GET", f"{channel}/filesFolder", _json({"id": "F1", "parentReference": {"driveId": "D1"}}))
    graph.on("PUT", "/v1.0/drives/D1/items/F1:/report.pdf:/content", _json(item, status=201))
    graph.on("GET", "/v1.0/drives/D1/items/I1", _json(item))
    graph.on("POST", f"{channel}/messages", _json({"id": "m1"}, status=201))
    before = _files(composite)

    result = await composite.execute_tool(
        ToolCall(
            id="c1",
            name="send_microsoft_channel_file",
            arguments={"team_id": "T1", "channel_id": "19:c@thread.tacv2", WORKSPACE_FILE_ARGUMENT: "out/report.pdf"},
        )
    )

    assert not result.is_error, result.content
    assert "Message ID: m1" in result.content
    assert [r.content for r in graph.requests if r.method == "PUT"] == [b"%PDF-1.7 report"]
    assert _files(composite) == before


@pytest.mark.parametrize("tool", UPLOADS)
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"file_id": "x", WORKSPACE_FILE_ARGUMENT: "work/log.xlsx"}, "either file_id or workspace_path"),
        ({WORKSPACE_FILE_ARGUMENT: "../etc/passwd"}, "no empty or '..' segment in a workspace path"),
        ({WORKSPACE_FILE_ARGUMENT: "work/nowhere.xlsx"}, "is not in the workspace"),
    ],
)
async def test_a_bad_workspace_path_is_refused_before_the_tool_runs(
    store: MemoryWorkspaceStore, graph: FakeGraph, tool: str, arguments: dict[str, str], expected: str
) -> None:
    composite, sandbox = _composite()
    await sandbox.session.put_bytes("work/log.xlsx", b"PK")
    ids = {
        "send_microsoft_chat_file": {"chat_id": "19:chat@thread.v2"},
        "send_microsoft_channel_file": {"team_id": "T1", "channel_id": "19:c@thread.tacv2"},
    }.get(tool, {})

    result = await composite.execute_tool(ToolCall(id="b1", name=tool, arguments={**ids, **arguments}))

    assert result.is_error and expected in result.content
    assert graph.requests == [], "nothing was run"


@pytest.mark.parametrize("tool", UPLOADS)
async def test_neither_file_id_nor_workspace_path_is_refused_before_any_graph_call(
    store: MemoryWorkspaceStore, graph: FakeGraph, tool: str
) -> None:
    composite, _ = _composite()
    ids = {
        "send_microsoft_chat_file": {"chat_id": "19:chat@thread.v2"},
        "send_microsoft_channel_file": {"team_id": "T1", "channel_id": "19:c@thread.tacv2"},
    }.get(tool, {})

    result = await composite.execute_tool(ToolCall(id="n1", name=tool, arguments=ids))

    assert "give file_id" in result.content and "workspace_path" in result.content
    assert graph.requests == []
