"""#4556: ``read_collected`` receives its path, never the value the path points to.

The loop resolves every ``$collected...`` string argument to its value before
a tool runs; ``read_collected.path`` is marked ``x-session-path`` so it is
passed as written, the tool walks it itself and no receipt is appended.
"""

from __future__ import annotations

from typing import Any

from app.services.builtin_tools.handover import (_collected_shape,
                                                 _normalize_collected_path,
                                                 build_sub_agent_tools)
from app.tools.agent_loop import session_path_arguments
from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                            ToolDefinition)

_COLLECTED = {"rules": [{"pattern": "abc", "main_observable_type": "Domain-Name"}]}


def test_normalize_collected_path() -> None:
    assert _normalize_collected_path("$collected.rules[0].pattern") == "$collected.rules[0].pattern"
    assert _normalize_collected_path("`$collected.rules[0]`") == "$collected.rules[0]"
    assert _normalize_collected_path("$collected") == "$collected"
    assert _normalize_collected_path("rules[0].main_observable_type") == "$collected.rules[0].main_observable_type"
    assert _normalize_collected_path(".rules[0].pattern") == "$collected.rules[0].pattern"
    assert _normalize_collected_path("[0]") == "$collected[0]"
    assert _normalize_collected_path("rules") == "$collected.rules"
    assert _normalize_collected_path("") is None
    assert _normalize_collected_path(None) is None
    assert _normalize_collected_path("$collectedx") is None
    assert _normalize_collected_path("$input.a") is None
    assert _normalize_collected_path("Domain Name with spaces") is None


def test_collected_shape_names_the_keys() -> None:
    assert _collected_shape(_COLLECTED) == "$collected holds the keys: rules (1 items)."
    assert "list of 2 items" in _collected_shape([1, 2])


def test_session_path_arguments_reads_the_marker() -> None:
    schema = {"properties": {"path": {"type": "string", "x-session-path": True}, "other": {"type": "string"}}}
    assert session_path_arguments(schema) == frozenset({"path"})
    assert session_path_arguments(None) == frozenset()
    assert session_path_arguments({"properties": {"path": {"x-session-path": "yes"}}}) == frozenset()


def _tools(session_vars: dict[str, Any]) -> tuple[list[ToolDefinition], CallableToolExecutor]:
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
    return built


def test_read_collected_schema_marks_its_path() -> None:
    definitions, _ = _tools({"$collected": _COLLECTED})
    read = next(d for d in definitions if d.name == "read_collected")
    assert session_path_arguments(read.input_schema) == frozenset({"path"})


async def test_read_collected_answers_a_relative_path_and_a_malformed_one() -> None:
    from app.tools.base import ToolCall

    _, executor = _tools({"$collected": _COLLECTED})
    answer = await executor.execute_tool(
        ToolCall(id="a", name="read_collected", arguments={"path": "rules[0].main_observable_type"})
    )
    assert answer.content.endswith("\nDomain-Name")
    refused = await executor.execute_tool(ToolCall(id="b", name="read_collected", arguments={"path": "Domain Name"}))
    assert refused.content.startswith("Error:") and "rules (1 items)" in refused.content


async def test_loop_passes_the_path_unresolved_and_still_resolves_other_tools(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
    from app.tools import agent_loop as al
    from app.tools.base import ToolCall

    for name in ("_lf_start_llm_gen", "_lf_end_generation", "_lf_end_span", "_lf_end_tool_span"):
        monkeypatch.setattr(al, name, lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_start_iter_span", lambda **kw: None)
    monkeypatch.setattr(al, "_lf_start_tool_span", lambda **kw: None)

    session_vars: dict[str, Any] = {"$collected": _COLLECTED}
    definitions, sub_exec = _tools(session_vars)
    read = next(d for d in definitions if d.name == "read_collected")

    echoed: list[str] = []
    echo_exec = CallableToolExecutor()

    async def _echo(text: str) -> str:
        echoed.append(text)
        return f"echo {text}"

    echo_exec.register("echo", _echo)
    composite = CompositeToolExecutor()
    composite.add_tools([read], sub_exec)
    composite.add_tools(
        [
            ToolDefinition(
                name="echo",
                description="echo",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                source="builtin:test",
            )
        ],
        echo_exec,
    )

    class _Scripted(BaseLLMProvider):
        provider_name = "stub"
        context_window = 100_000

        def __init__(self) -> None:
            self._script = [
                ChatResponse(
                    content="",
                    model="stub",
                    stop_reason="tool_calls",
                    tool_calls=[
                        ToolCall(id="r1", name="read_collected", arguments={"path": "$collected.rules[0].pattern"}),
                        ToolCall(id="e1", name="echo", arguments={"text": "$collected.rules[0].pattern"}),
                    ],
                ),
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

    messages = [ChatMessage(role="user", content="go")]
    await al.run_agent_loop(
        llm=_Scripted(),
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=5,
        progressive_tools=False,
        session_vars=session_vars,
    )
    by_id = {m.tool_call_id: m.content for m in messages if m.role == "tool"}
    assert by_id["r1"].startswith("$collected.rules[0].pattern (3 characters)")
    assert by_id["r1"].rstrip().endswith("abc")
    assert "Resolved by reference" not in by_id["r1"]
    # Another tool still gets the reference resolved, with its receipt.
    assert echoed == ["abc"]
    assert "text <- $collected.rules[0].pattern" in by_id["e1"]
