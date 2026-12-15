"""#2686: a bulk writer receives ``$collected.<output_key>`` server side.

13 seeded converted rules reach the writer byte-identical, with no model-typed
pattern in any argument; the helpers of ``create_opencti_indicators_from_collected``
read the list, the created id, the update targets and the digest.
"""

import json

from app.integrations.providers.opencti.collected_writes import (
    collected_records, indicator_id_of, match_targets, pattern_digest)
from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                            ToolDefinition)

_RULES = {
    f"_item_{i}": {
        "name": f"rule-{i}",
        "description": f"Converted rule {i} for the hunt package, verbatim from the converter.",
        "pattern": f"DeviceProcessEvents | where ProcessCommandLine has 'cradle-{i}' | project Timestamp",
        "source_indicator_ids": [f"indicator--{i}"],
    }
    for i in range(13)
}


def test_collected_records_reads_object_list_and_json() -> None:
    assert [r["name"] for r in collected_records(_RULES) or []] == [f"rule-{i}" for i in range(13)]
    assert collected_records(json.dumps(_RULES)) == list(_RULES.values())
    assert collected_records([{"a": 1}, "x"]) == [{"a": 1}]
    assert collected_records("not json") is None
    assert collected_records(None) is None


def test_indicator_id_and_targets_and_digest() -> None:
    answer = "Indicator created: rule-0\n  ID: 1234-abcd\n  STIX ID: indicator--x"
    assert indicator_id_of(answer) == "1234-abcd"
    assert indicator_id_of("Error: refused") is None
    assert match_targets(["indicator--1", ""]) == ["indicator--1"]
    assert match_targets("indicator--2") == ["indicator--2"]
    assert match_targets(None) == []
    assert len(pattern_digest("x")) == 12


async def test_loop_fills_items_from_collected_byte_identical(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
    from app.tools import agent_loop as al
    from app.tools.base import ToolCall

    for name in ("_lf_start_llm_gen", "_lf_end_generation", "_lf_end_span", "_lf_end_tool_span"):
        monkeypatch.setattr(al, name, lambda *a, **kw: None)
    monkeypatch.setattr(al, "_lf_start_iter_span", lambda **kw: None)
    monkeypatch.setattr(al, "_lf_start_tool_span", lambda **kw: None)

    received: list[list[dict[str, object]]] = []
    callable_exec = CallableToolExecutor()

    async def _bulk(output_key: str, items: str = "", pattern_type: str = "") -> str:
        records = collected_records(items) or []
        received.append(records)
        return f"created {len(records)}"

    callable_exec.register("create_opencti_indicators_from_collected", _bulk)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [
            ToolDefinition(
                name="create_opencti_indicators_from_collected",
                description="bulk",
                input_schema={
                    "type": "object",
                    "properties": {
                        "output_key": {"type": "string", "x-collected-items": "items"},
                        "pattern_type": {"type": "string"},
                    },
                    "required": ["output_key"],
                },
                source="integration:opencti",
            )
        ],
        callable_exec,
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
                        ToolCall(
                            id="b1",
                            name="create_opencti_indicators_from_collected",
                            arguments={"output_key": "rules", "pattern_type": "kql"},
                        )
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
        session_vars={"$collected": {"rules": {k: dict(v) for k, v in _RULES.items()}}},
    )
    assert len(received) == 1
    assert [r["pattern"] for r in received[0]] == [r["pattern"] for r in _RULES.values()]
    results = [m.content for m in messages if m.role == "tool" and m.tool_call_id == "b1"]
    assert results and results[0].startswith("created 13")
    assert "items <- $collected.rules: " in results[0]


def test_the_receipt_keeps_a_json_result_parseable() -> None:
    from app.tools.agent_loop import _with_receipts

    lines = ["pattern <- $collected.rules[0].pattern: 80 chars, sha256 0123456789ab"]
    shown = json.loads(_with_receipts('{"valid": false}', lines))
    assert shown == {"valid": False, "resolved_by_reference": lines}
    assert _with_receipts("[1, 2]", lines) == "[1, 2]"
    assert _with_receipts("stored", lines) == "stored\n\nResolved by reference:\n" + lines[0]
    assert _with_receipts("{not json", lines).endswith(lines[0])
    assert _with_receipts("stored", None) == "stored"
