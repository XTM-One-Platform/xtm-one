"""#7199: a ``$collected`` reference never reaches a tool as text when nothing is collected.

With no ``$collected`` in the session store the loop did not recognise the
reference and ran the tool with the placeholder as its value. A value that is
one reference as a whole is now refused; text that only names ``$collected``
still reaches the tool as written.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services.builtin_tools.handover import build_sub_agent_tools
from app.tools import agent_loop as al
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, ToolCall, ToolDefinition


class _Scripted(BaseLLMProvider):
    provider_name = "stub"
    context_window = 100_000

    def __init__(self, call: ToolCall) -> None:
        self._script = [
            ChatResponse(content="", model="stub", stop_reason="tool_calls", tool_calls=[call]),
            ChatResponse(content="done", model="stub"),
        ]

    async def chat(self, messages, model=None, tools=None, **kwargs):  # type: ignore[no-untyped-def,override]
        return self._script.pop(0)

    async def chat_stream(self, messages, **kwargs):  # type: ignore[no-untyped-def,override]
        yield ""

    async def embed(self, text, model=None):  # type: ignore[no-untyped-def]
        return [0.0]

    async def list_models(self):  # type: ignore[no-untyped-def]
        return []


@pytest.fixture(autouse=True)
def _no_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "_lf_start_llm_gen",
        "_lf_end_generation",
        "_lf_end_span",
        "_lf_end_tool_span",
        "_lf_start_iter_span",
        "_lf_start_tool_span",
    ):
        monkeypatch.setattr(al, name, lambda *a, **kw: None)


async def _run(composite: CompositeToolExecutor, call: ToolCall, session_vars: dict[str, Any] | None) -> str:
    """Run one scripted call through the real loop and return its tool result."""
    messages = [ChatMessage(role="user", content="go")]
    await al.run_agent_loop(
        llm=_Scripted(call),
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=5,
        progressive_tools=False,
        session_vars=session_vars,
    )
    return next(m.content for m in messages if m.role == "tool" and m.tool_call_id == call.id)


async def _echo(text: Any, session_vars: dict[str, Any] | None) -> tuple[list[Any], str]:
    """What a tool taking *text* received, and the result the model reads."""
    received: list[Any] = []
    executor = CallableToolExecutor()

    async def echo(text: Any) -> str:
        received.append(text)
        return "ran"

    executor.register("echo", echo)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            ToolDefinition(
                name="echo",
                description="echo",
                input_schema={"type": "object", "properties": {"text": {}}, "required": ["text"]},
                source="builtin:test",
            )
        ],
        executor,
    )
    result = await _run(
        composite, ToolCall(id="e1", name="echo", arguments={"text": copy.deepcopy(text)}), session_vars
    )
    return received, result


@pytest.mark.parametrize("session_vars", [None, {}, {"$other": {"a": 1}}], ids=["absent", "empty", "other-variable"])
@pytest.mark.parametrize(
    ("argument", "path"),
    [
        ("$collected", "$collected"),
        ("$collected[0]", "$collected[0]"),
        ("$collected.rules[0].pattern", "$collected.rules[0].pattern"),
        ('$collected.rules[0]["a-b"]', '$collected.rules[0]["a-b"]'),
        ({"$ref": "$collected.rules[0].pattern"}, "$collected.rules[0].pattern"),
        (
            {"collected_ref": {"output_key": "rules", "index": 0, "field": "pattern"}},
            "$collected.rules[0].pattern",
        ),
        ({"collected_ref": {"path": "$collected.rules[0]"}}, "$collected.rules[0]"),
    ],
    ids=["whole", "index", "path", "quoted-key", "ref-object", "collected-ref-index", "collected-ref-path"],
)
async def test_a_reference_is_refused_when_nothing_is_collected(
    argument: Any, path: str, session_vars: dict[str, Any] | None
) -> None:
    received, result = await _echo(argument, session_vars)
    assert received == []
    assert f"Could not resolve session reference '{path}' for argument 'text'" in result
    assert "nothing is collected in this run" in result
    assert "The tool was NOT executed" in result
    assert "collect_task_results" in result


@pytest.mark.parametrize(
    "text",
    [
        "Use $collected to pass the rules",
        "$collected holds the rules",
        "$collected.Count | Out-File x",
        "$collected[0].Name; $collected[1].Name",
        "$collected.rules[0].pattern\n",
        "$collectedx",
        "$collected.",
    ],
)
@pytest.mark.parametrize("session_vars", [None, {}], ids=["absent", "empty"])
async def test_text_that_only_names_the_variable_reaches_the_tool(
    text: str, session_vars: dict[str, Any] | None
) -> None:
    received, _ = await _echo(text, session_vars)
    assert received == [text]


async def test_a_json_schema_ref_is_not_a_session_reference() -> None:
    received, _ = await _echo({"$ref": "#/definitions/rule"}, {})
    assert received == [{"$ref": "#/definitions/rule"}]


async def test_a_filled_store_still_resolves_the_reference() -> None:
    received, _ = await _echo("$collected.rules[0].pattern", {"$collected": {"rules": [{"pattern": "DeviceEvents"}]}})
    assert received == ["DeviceEvents"]


async def test_an_empty_list_keeps_its_own_error() -> None:
    received, result = await _echo("$collected.rules[0].pattern", {"$collected": {"rules": []}})
    assert received == []
    assert "index [0] out of range" in result
    assert "nothing is collected in this run" not in result


async def test_read_collected_keeps_its_own_answer() -> None:
    session_vars: dict[str, Any] = {}

    async def _no_owned(_: str) -> None:
        return None

    built = build_sub_agent_tools(
        db=None,  # type: ignore[arg-type]
        user_id="u",
        parent_agent_id="a",
        handover_agents=[],
        session_vars=session_vars,
        resolve_owned_target=_no_owned,
    )
    assert built is not None
    definitions, executor = built
    composite = CompositeToolExecutor()
    composite.add_tools([next(d for d in definitions if d.name == "read_collected")], executor)
    call = ToolCall(id="r1", name="read_collected", arguments={"path": "$collected.rules[0].pattern"})
    result = await _run(composite, call, session_vars)
    assert "Nothing is collected in this run: call collect_task_results first." in result
    assert "Could not resolve session reference" not in result
