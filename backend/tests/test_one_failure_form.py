"""A tool of the platform writes a failure in one form, and a flag carries the rest.

``tools/base.py`` used to recognise a failure by a list of openings ("failed
to", "partial failure", "rate limit", ...). A failure is now written ``Error:
...`` where it is written, or carried as data: ``ToolResult.is_error``, the
``isError`` of the MCP protocol, ``ChatMessage.is_error``.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.llm.base import ChatMessage
from app.services import turn_checkpoint
from app.services.builtin_tools.prompting import serialize_messages
from app.tools import mcp_client
from app.tools.agent_loop import summarise_tool_results
from app.tools.base import ToolCall, looks_like_tool_error

_APP = Path(__file__).resolve().parents[1] / "app"
_TOOL_CODE = ("integrations/providers", "services/builtin_tools")
#: Openings of a sentence that reports a failure without the platform's lead.
_OTHER_OPENINGS = ("failed to ", "failure:", "partial failure", "exception:", "timeout:", "traceback (")


def _opening(node: ast.expr) -> str:
    if isinstance(node, ast.JoinedStr) and node.values:
        return _opening(node.values[0])
    if isinstance(node, ast.BinOp):
        return _opening(node.left)
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _returned(tree: ast.AST) -> Iterator[ast.expr]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            yield from node.value.elts if isinstance(node.value, ast.Tuple) else (node.value,)


def test_no_tool_returns_a_failure_in_another_form() -> None:
    found = [
        f"{path.relative_to(_APP)}:{value.lineno}"
        for folder in _TOOL_CODE
        for path in sorted((_APP / folder).rglob("*.py"))
        for value in _returned(ast.parse(path.read_text(encoding="utf-8")))
        if _opening(value).lower().lstrip().startswith(_OTHER_OPENINGS)
    ]
    assert found == [], "open the returned failure with 'Error: '"


@pytest.mark.parametrize(
    ("content", "failed"),
    [
        ("Error: failed to add label 'x'", True),
        ("error: nope", True),
        ("503 Service Unavailable", True),
        ("GraphQL error in 'AddLabel': nope", True),
        ("GraphQL error (HTTP 500) in 'AddLabel': nope", True),
        ("GraphQL upload error in 'UploadFile': nope", True),
        ("GraphQL upload error (HTTP 500) in 'UploadFile': nope", True),
        ("Error executing tool 'x': boom", True),
        ("Tool 'x' failed with error: boom", True),
        ("Failed to connect: 12 hosts, see the scan report", False),
        ("Failed to patch: a retrospective", False),
        ("Rate limit design for public APIs", False),
        ("Timeout: the default is 30 seconds", False),
        ("GraphQL error handling guide", False),
    ],
)
def test_only_the_platforms_own_forms_open_a_failure(content: str, failed: bool) -> None:
    assert looks_like_tool_error(content) is failed


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["API rate limit exceeded", "Accès refusé", "項目が見つかりません"])
@pytest.mark.parametrize("flag", [True, False])
async def test_an_mcp_server_says_itself_that_its_tool_failed(
    monkeypatch: pytest.MonkeyPatch, text: str, flag: bool
) -> None:
    resets: list[str] = []

    async def _reset(key: str) -> None:
        resets.append(key)

    monkeypatch.setattr(mcp_client, "_reset_mcp_auth_failures", _reset)

    class _Session:
        async def call_tool(self, _name: str, _arguments: dict[str, object] | None) -> SimpleNamespace:
            return SimpleNamespace(content=[SimpleNamespace(text=text, data=None)], isError=flag)

    connection = mcp_client.MCPConnection(
        mcp_client.MCPServerRuntime(name="Server", transport="stdio", command="server")
    )
    monkeypatch.setattr(connection, "_session", _Session())
    monkeypatch.setattr(connection, "_connected", True)

    result = await connection.execute_tool(ToolCall(id="c1", name="search", arguments={}))

    assert result.is_error is flag
    assert result.content == text
    assert bool(resets) is not flag


def _tool_message(text: str, *, is_error: bool) -> ChatMessage:
    return ChatMessage(role="tool", content=text, tool_call_id="c1", name="search_pages", is_error=is_error)


@pytest.mark.parametrize("text", ["Accès refusé", "Quota reached for today"])
def test_the_digest_reads_the_flag_of_the_call(text: str) -> None:
    assert "✗" in summarise_tool_results([_tool_message(text, is_error=True)])
    assert "✗" not in summarise_tool_results([_tool_message(text, is_error=False)])


def test_the_flag_survives_a_pause_and_a_resume() -> None:
    failed, fine = _tool_message("Accès refusé", is_error=True), _tool_message("ok", is_error=False)
    for serialize in (serialize_messages, turn_checkpoint._entries):
        stored = serialize([failed, fine])
        assert stored[0]["is_error"] is True
        assert "is_error" not in stored[1]
