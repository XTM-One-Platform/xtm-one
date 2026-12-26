"""A tool that says its file is attached declares that sentence (#6761).

The loop used to find the sentence with a regular expression over the text of
the platform's tools, in English and in the wordings it knew. The tool now names
it (``ToolResult.attachment_sentence``) and the loop cuts exactly that when it
drops the pixels.
"""

from __future__ import annotations

import ast
import re
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any

import pytest

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse, FileRef
from app.tools import agent_loop
from app.tools.base import CallableToolExecutor, ToolCall, ToolDefinition, ToolResult
from tests import app_sources

#: The wordings the platform's own tools use, for this scan alone.
_CLAIM = re.compile(
    r"\b(?:is|are|has been|have been) attached "
    r"(?:to this (?:result|conversation)|as (?:a )?native vision blocks?|for analysis)"
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_SENTENCE = "Das Bild ist angeh\u00e4ngt, sieh es dir an."


def _own_nodes(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes of *function*, those of a function nested in it left out."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _claims_in(nodes: Iterable[ast.AST]) -> dict[int, int]:
    """``id(node) -> line`` of the strings of *nodes* that say a file is attached."""
    return {
        id(node): node.lineno
        for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CLAIM.search(node.value)
    }


def _undeclared(module: ast.Module) -> list[int]:
    """Lines of the claims a function returning files writes and does not declare.

    Declared: the text of a name some result of the function passes as its
    ``attachment_sentence``.
    """
    lines: list[int] = []
    for function in ast.walk(module):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = list(_own_nodes(function))
        results = [n for n in nodes if isinstance(n, ast.Call) and ast.unparse(n.func).endswith("ToolResult")]
        given = [{keyword.arg: keyword.value for keyword in result.keywords} for result in results]
        if not any("files" in arguments for arguments in given):
            continue
        declared = {ast.unparse(a["attachment_sentence"]) for a in given if "attachment_sentence" in a}
        claims = _claims_in(nodes)
        first = function.body[0]
        if isinstance(first, ast.Expr):
            claims.pop(id(first.value), None)
        for result, arguments in zip(results, given, strict=True):
            # An error carries no file: "no file 'x' is attached to this conversation" claims nothing.
            if "is_error" in arguments and "files" not in arguments:
                for claim in _claims_in(ast.walk(result)):
                    claims.pop(claim, None)
        for node in nodes:
            if isinstance(node, ast.Assign) and any(ast.unparse(target) in declared for target in node.targets):
                for claim in _claims_in(ast.walk(node.value)):
                    claims.pop(claim, None)
        lines.extend(claims.values())
    return sorted(lines)


def test_every_tool_that_claims_an_attachment_declares_the_sentence() -> None:
    undeclared = {
        app_sources.relative(path): lines
        for path in app_sources.python_files()
        if "ToolResult" in app_sources.source(path) and (lines := _undeclared(app_sources.tree(path)))
    }
    assert not undeclared, (
        f"{undeclared}: pass the sentence saying the file is attached as ``attachment_sentence``, or the result "
        "goes on saying so after the loop dropped the pixels."
    )


def test_the_scan_catches_an_undeclared_claim() -> None:
    module = ast.parse(
        "def tool(ref):\n"
        "    return ToolResult(tool_call_id='', content='The image is attached to this result.', files=[ref])\n"
        "def declared(ref, image):\n"
        "    said = 'The image is attached to this result.'\n"
        "    if image:\n"
        "        return ToolResult(tool_call_id='', content=said, files=[ref], attachment_sentence=said)\n"
        "    return ToolResult(tool_call_id='', content='Saved.', files=[ref])\n"
        "def second_claim(ref, image):\n"
        "    said = 'The image is attached to this result.'\n"
        "    if image:\n"
        "        return ToolResult(tool_call_id='', content=said, files=[ref], attachment_sentence=said)\n"
        "    return ToolResult(tool_call_id='', content='It is attached for analysis.', files=[ref])\n"
        "def error(ref):\n"
        "    if ref is None:\n"
        "        return ToolResult(tool_call_id='', content='no file is attached to this conversation', is_error=True)\n"
        "    return ToolResult(tool_call_id='', content='Saved.', files=[ref])\n"
    )
    assert _undeclared(module) == [2, 12]


class _Model(BaseLLMProvider):
    """Asks for the calls of *rounds* one round after the other, then answers."""

    provider_name = "stub"
    context_window = 200_000

    def __init__(self, rounds: list[list[ToolCall]]) -> None:
        self._rounds = rounds
        self.calls = 0

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: list[ToolDefinition] | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        index, self.calls = self.calls, self.calls + 1
        if index < len(self._rounds):
            return ChatResponse(
                content="", model=model or "stub", tool_calls=self._rounds[index], stop_reason="tool_use"
            )
        return ChatResponse(content="Done.", model=model or "stub")

    async def chat_stream(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: list[ToolDefinition] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        yield "Done."

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        return [0.0]

    async def list_models(self) -> list[Any]:
        return []


def _call(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name="grab", arguments={"page": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rounds",
    [
        pytest.param([[_call("a")]], id="one call"),
        pytest.param([[_call("a")], [_call("b")]], id="replayed from the cache"),
        pytest.param([[_call("a"), _call("b")]], id="twice in one round"),
        pytest.param([[_call("a")], [_call("b"), _call("c")]], id="replayed in a parallel round"),
    ],
)
async def test_the_sentence_follows_the_result_on_every_path_of_the_loop(rounds: list[list[ToolCall]]) -> None:
    """A direct result, a cached replay and a mirrored duplicate all lose the sentence with the pixels."""

    async def _grab(**_kwargs: Any) -> ToolResult:
        return ToolResult(
            tool_call_id="",
            content=f"Seite 1. {_SENTENCE} Quelle: a.png",
            files=[FileRef.from_bytes(_PNG, "a.png", "image/png", file_id="file-a")],
            attachment_sentence=_SENTENCE,
        )

    executor = CallableToolExecutor()
    executor.register("grab", _grab)
    grab = ToolDefinition(
        name="grab",
        description="Read a page",
        input_schema={"type": "object", "properties": {"page": {"type": "integer"}}},
        source="test",
    )
    messages = [ChatMessage(role="user", content="q")]
    await agent_loop.run_agent_loop(
        llm=_Model(rounds), messages=messages, tools=[grab], executor=executor, max_iterations=8
    )

    results = [message for message in messages if message.role == "tool"]
    assert len(results) == sum(len(calls) for calls in rounds)
    for result in results:
        assert result.attachment_sentence == _SENTENCE
        if result.files:
            assert _SENTENCE in result.content
            agent_loop._drop_tool_result_files(result)
        assert _SENTENCE not in result.content
        assert "Quelle: a.png" in result.content
