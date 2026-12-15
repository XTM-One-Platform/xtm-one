# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Live artifact preview from streamed tool-call fragments (#5194)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from app.tools.artifact_stream import (ARTIFACT_MAX_CHARS,
                                       ARTIFACT_PROGRESS_EVENT,
                                       ArtifactStreamTracker,
                                       artifact_language,
                                       bind_tool_call_delta_sink,
                                       report_tool_call_delta,
                                       reset_tool_call_delta_sink,
                                       tool_call_deltas_wanted)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _fragments(text: str, size: int = 7) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _rebuild(events: list[dict]) -> str:
    out = ""
    for ev in events:
        assert ev["offset"] == len(out)
        out += ev["append"]
    return out


@pytest.mark.parametrize(
    ("filename", "language"),
    [
        ("notes.md", "markdown"),
        ("rule.sigma", "sigma"),
        ("hunt.KQL", "kql"),
        ("page.html", "html"),
        ("data.csv", "csv"),
        ("detect.yar", "yara"),
        ("report.pdf", None),
        ("shot.png", None),
        ("", None),
        (None, None),
    ],
)
def test_artifact_language(filename, language):
    assert artifact_language(filename) == language


async def test_streams_content_of_a_text_file_incrementally():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    content = 'title: Suspicious "cmd"\ndetection:\n  sel:\n    Image|endswith: \\cmd.exe\n'
    args = json.dumps({"filename": "rule.sigma", "content": content, "file_tag": "download_file"})
    for frag in _fragments(args):
        clock.now += 0.3
        await tracker.on_delta("call_1", "generate_file", frag)
    await tracker.finish()

    assert events, "no progress was sent"
    assert all(ev["event"] == ARTIFACT_PROGRESS_EVENT for ev in events)
    assert all(ev["filename"] == "rule.sigma" and ev["language"] == "sigma" for ev in events)
    assert _rebuild(events) == content
    assert events[-1]["done"] is True
    assert sum(1 for ev in events if ev["done"]) == 1


async def test_filename_is_used_only_once_its_string_closes():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    args = json.dumps({"filename": "data.json", "file_tag": "download_file", "content": '{"a": 1}'})
    cut = args.index("data.js") + len("data.js")
    for frag in (args[:cut], args[cut:]):  # the boundary falls after a known extension
        clock.now += 0.3
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()

    assert events
    assert {ev["filename"] for ev in events} == {"data.json"}
    assert {ev["language"] for ev in events} == {"json"}
    assert _rebuild(events) == '{"a": 1}'
    assert events[-1]["done"] is True


async def test_throttles_progress_between_redraws():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    args = json.dumps({"filename": "a.md", "file_tag": "download_file", "content": "x" * 2000})
    frags = _fragments(args)
    for frag in frags:  # the clock never moves: one event, then the final one
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    assert len(events) <= 3
    assert _rebuild(events) == "x" * 2000


async def test_ignores_other_tools_binaries_and_unknown_formats():
    events: list[dict] = []

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink)
    await tracker.on_delta("a", "store_memory", json.dumps({"filename": "x.md", "content": "y"}))
    await tracker.on_delta("b", "generate_file", json.dumps({"filename": "x.pdf", "content": "y"}))
    await tracker.on_delta(
        "c", "generate_file", json.dumps({"filename": "x.md", "content": "eQ==", "encoding": "base64"})
    )
    await tracker.finish()
    assert events == []


async def test_decodes_escapes_and_unicode_split_across_fragments():
    events: list[dict] = []

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink)
    content = 'line "one"\n\tcafé \u2713 \\path'
    # The tag written last: the text so far goes in one frame once it closes.
    args = json.dumps({"content": content, "filename": "n.txt", "file_tag": "download_file"})
    for frag in _fragments(args, 1):
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    assert _rebuild([ev for ev in events if "append" in ev]) == content


async def test_skips_nested_values_before_the_fields():
    events: list[dict] = []

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink)
    args = json.dumps(
        {
            "file_context": {"a": [1, {"b": "}"}]},
            "filename": "x.json",
            "file_tag": "download_file",
            "content": '{"k": 1}',
        }
    )
    for frag in _fragments(args, 3):
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    assert _rebuild(events) == '{"k": 1}'


async def test_too_large_artifact_is_announced_without_its_text():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    args = json.dumps({"filename": "big.log", "file_tag": "download_file", "content": "a" * (ARTIFACT_MAX_CHARS + 10)})
    started = time.monotonic()
    for frag in _fragments(args, 50_000):
        clock.now += 1
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    # Linear in the input: the parser never re-joins the whole value per character.
    assert time.monotonic() - started < 10
    assert events[-1]["too_large"] is True
    assert events[-1]["chars"] == ARTIFACT_MAX_CHARS + 10
    assert "append" not in events[-1]
    assert sum(1 for ev in events if ev.get("too_large")) == 2  # announced once, then the final state


async def test_a_long_value_streams_in_linear_time():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    content = "b" * 300_000
    started = time.monotonic()
    for frag in _fragments(json.dumps({"filename": "long.md", "file_tag": "download_file", "content": content}), 50):
        clock.now += 0.01
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    assert time.monotonic() - started < 10
    assert _rebuild(events) == content


async def test_openai_deltas_name_the_tool_once():
    """OpenAI sends the name on the first delta only: later deltas carry ''."""
    events: list[dict] = []

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink)
    frags = _fragments(
        json.dumps({"filename": "q.kql", "file_tag": "download_file", "content": "SigninLogs | take 10"})
    )
    await tracker.on_delta("idx-0", "generate_file", frags[0])
    for frag in frags[1:]:
        await tracker.on_delta("idx-0", "", frag)
    await tracker.finish()
    assert _rebuild(events) == "SigninLogs | take 10"


async def test_report_without_sink_is_a_no_op_and_sink_errors_never_raise():
    assert not tool_call_deltas_wanted()
    await report_tool_call_delta("c", "generate_file", "{")

    async def broken(_c, _n, _f):
        raise RuntimeError("boom")

    token = bind_tool_call_delta_sink(broken)
    try:
        assert tool_call_deltas_wanted()
        await report_tool_call_delta("c", "generate_file", "{")
    finally:
        reset_tool_call_delta_sink(token)
    assert not tool_call_deltas_wanted()


async def test_code_interpreter_never_reaches_the_panel():
    """#5260: the code a tool runs is internal, it stays in the tool step."""
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    code = 'rows = ["a,b"]\nopen("out.csv", "w").write("\\n".join(rows))\n'
    for frag in _fragments(json.dumps({"code": code, "timeout": 30})):
        clock.now += 0.3
        await tracker.on_delta("ci", "code_interpreter", frag)
    await tracker.finish()
    assert events == []


@pytest.mark.parametrize("tag", [None, "working_file"])
async def test_a_working_file_never_reaches_the_panel(tag):
    """#5260: only a file handed to the user (download_file) opens the panel."""
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    body: dict[str, Any] = {"filename": "scratch.md", "content": "# notes\n" * 50}
    if tag is not None:
        body["file_tag"] = tag
    for frag in _fragments(json.dumps(body)):
        clock.now += 0.3
        await tracker.on_delta("g", "generate_file", frag)
    await tracker.finish()
    assert events == []


async def test_a_download_file_carries_its_tag_on_every_frame():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    for frag in _fragments(json.dumps({"filename": "plan.md", "file_tag": "download_file", "content": "step\n" * 40})):
        clock.now += 0.3
        await tracker.on_delta("g", "generate_file", frag)
    await tracker.finish()
    assert events
    assert {ev["file_tag"] for ev in events} == {"download_file"}
    assert _rebuild(events) == "step\n" * 40


def test_generate_file_declares_file_tag_before_content():
    """#5260: the model writes the tag before the text, so a download file builds live."""
    import inspect

    from app.services.builtin_tools import media

    source = inspect.getsource(media)
    schema = source[source.index('name="generate_file"') :]
    assert schema.index('"file_tag": {') < schema.index('"content": {')


def test_code_interpreter_output_files_raise_no_saved_event():
    """#5260: a file the code writes is a card, never pushed to the panel."""
    import inspect

    from app.services.builtin_tools import media

    source = inspect.getsource(media)
    start = source.index("Skipping code-interpreter output file")
    end = source.index("The code wrote {len(produced)} file(s)")
    assert "report_artifact_saved" not in source[start:end]


def test_file_tool_descriptions_carry_no_panel_nudge():
    """#5260: the panel is never sold to the model; the file_tag split decides."""
    import inspect
    import re

    from app.services.builtin_tools import media

    source = inspect.getsource(media)
    described = source[source.index('name="generate_file"') :]
    for phrase in ("side panel", "long chat answer", "build live", "builds live"):
        assert not re.search(phrase, described, re.IGNORECASE), phrase


async def test_edit_marks_the_named_file_updating_once_then_done():
    events: list[dict] = []
    clock = _Clock()

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink, clock=clock)
    args = json.dumps({"file_id": "report.md", "edits": [{"find": "a" * 200, "replace": "b" * 200}]})
    for frag in _fragments(args):
        clock.now += 0.3
        await tracker.on_delta("ed", "edit_file_content", frag)
    await tracker.finish()

    assert [(ev["kind"], ev["file"], ev["done"]) for ev in events] == [
        ("updating", "report.md", False),
        ("updating", "report.md", True),
    ]


async def test_artifact_saved_is_emitted_for_text_files_only():
    from app.tools.artifact_stream import (ARTIFACT_SAVED_EVENT,
                                           report_artifact_saved)
    from app.tools.tool_events import (bind_tool_event_sink,
                                       reset_tool_event_sink)

    frames: list[dict] = []

    async def sink(frame):
        frames.append(frame)

    binding = bind_tool_event_sink(sink, tool_name="code_interpreter", iteration=1, timeout=30)
    try:
        await report_artifact_saved("f1", "out.csv", 120)
        await report_artifact_saved("f2", "chart.png", 120)
        await report_artifact_saved("f3", "huge.md", ARTIFACT_MAX_CHARS + 1)
    finally:
        reset_tool_event_sink(binding)
    assert [(f["event"], f["file_id"], f["language"]) for f in frames] == [(ARTIFACT_SAVED_EVENT, "f1", "csv")]


async def test_edit_ended_is_emitted_with_the_named_file():
    """#5249 review: an edit that stores nothing ends the panel's Updating state."""
    from app.tools.artifact_stream import (ARTIFACT_EDIT_ENDED_EVENT,
                                           report_artifact_edit_ended)
    from app.tools.tool_events import (bind_tool_event_sink,
                                       reset_tool_event_sink)

    frames: list[dict] = []

    async def sink(frame):
        frames.append(frame)

    binding = bind_tool_event_sink(sink, tool_name="edit_file_content", iteration=1, timeout=30)
    try:
        await report_artifact_edit_ended(" notes.md ")
        await report_artifact_edit_ended("")
        await report_artifact_edit_ended(None)
    finally:
        reset_tool_event_sink(binding)
    assert [(f["event"], f["file"]) for f in frames] == [(ARTIFACT_EDIT_ENDED_EVENT, "notes.md")]


def test_anthropic_streams_the_input_of_document_tools_eagerly():
    """#5248: without ``eager_input_streaming`` the API buffers a parameter
    and the panel got an 11 KB document in one burst after 37 s."""
    from app.llm.anthropic_provider import _wire_tools
    from app.tools.artifact_stream import STREAMED_INPUT_TOOLS
    from app.tools.base import ToolDefinition

    schema = {"type": "object", "properties": {"content": {"type": "string"}}}
    names = [*sorted(STREAMED_INPUT_TOOLS), "search_knowledge"]
    wired = {
        t["name"]: t
        for t in _wire_tools([ToolDefinition(name=n, description=n, input_schema=schema) for n in names]) or []
    }
    assert {"generate_file", "edit_file_content"} == STREAMED_INPUT_TOOLS
    for name in STREAMED_INPUT_TOOLS:
        assert wired[name]["eager_input_streaming"] is True
    assert "eager_input_streaming" not in wired["search_knowledge"]


@pytest.mark.parametrize(
    ("model", "eager"),
    [
        ("claude-opus-5-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", True),
        ("claude-fable-5-2", True),
        ("claude-opus-4-8", True),
        ("claude-opus-4-6", True),
        ("claude-sonnet-4-6", True),
        ("us.anthropic.claude-sonnet-4-6", True),
        ("anthropic/claude-opus-4.6", True),
        ("claude-sonnet-4-5-20250929", False),
        ("claude-haiku-4-5-20251001", False),
        ("anthropic.claude-haiku-4-5-20251001-v1:0", False),
        ("claude-opus-4-5", False),
        ("claude-opus-4-1", False),
        ("claude-3-7-sonnet-latest", False),
    ],
)
def test_eager_input_streaming_only_where_the_model_takes_it(model: str, eager: bool) -> None:
    """Claude 4.5 and older answer the field with HTTP 400 'Extra inputs are
    not permitted' (#5256): the direct route, the gateway marker and the
    proxy pass-through send it only to a model that takes it."""
    from app.llm.anthropic_provider import _wire_tools
    from app.llm.model_capabilities import streams_tool_input_eagerly
    from app.llm.openai_compat import stream_document_tool_inputs
    from app.tools.base import ToolDefinition

    assert streams_tool_input_eagerly(model) is eager
    schema = {"type": "object", "properties": {"content": {"type": "string"}}}
    wired = _wire_tools([ToolDefinition(name="generate_file", description="g", input_schema=schema)], model) or []
    assert ("eager_input_streaming" in wired[0]) is eager
    marked = stream_document_tool_inputs([_openai_tool("generate_file")], model) or []
    assert ("eager_input_streaming" in marked[0]) is eager


def _bedrock_params(model: str, names: list[str]) -> dict[str, Any]:
    from app.llm.bedrock_provider import _apply_tool_input_streaming
    from app.tools.base import ToolDefinition

    params: dict[str, Any] = {"modelId": model}
    tools = [ToolDefinition(name=n, description=n, input_schema={"type": "object"}) for n in names]
    _apply_tool_input_streaming(params, model, tools)
    return params


def test_bedrock_converse_asks_claude_to_stream_document_tool_inputs() -> None:
    """#5256: Converse has no per-tool field; the beta flag rides in
    additionalModelRequestFields for a Claude model that takes it, never for
    an older Claude, another family or a request without a document tool."""
    flag = "fine-grained-tool-streaming-2025-05-14"
    params = _bedrock_params("us.anthropic.claude-sonnet-4-6", ["generate_file", "search_knowledge"])
    assert params["additionalModelRequestFields"] == {"anthropic_beta": [flag]}
    assert "additionalModelRequestFields" not in _bedrock_params(
        "global.anthropic.claude-opus-5-5", ["search_knowledge"]
    )
    assert "additionalModelRequestFields" not in _bedrock_params(
        "anthropic.claude-haiku-4-5-20251001-v1:0", ["generate_file"]
    )
    assert "additionalModelRequestFields" not in _bedrock_params("amazon.nova-pro-v1:0", ["generate_file"])
    assert "additionalModelRequestFields" not in _bedrock_params(
        "mistral.mistral-large-2407-v1:0", ["code_interpreter"]
    )

    # An existing beta list is kept, the flag added once.
    from app.llm.bedrock_provider import _apply_tool_input_streaming
    from app.tools.base import ToolDefinition

    kept: dict[str, Any] = {"additionalModelRequestFields": {"anthropic_beta": ["other", flag]}}
    tool = ToolDefinition(name="edit_file_content", description="e", input_schema={"type": "object"})
    _apply_tool_input_streaming(kept, "us.anthropic.claude-opus-4-8", [tool])
    assert kept["additionalModelRequestFields"]["anthropic_beta"] == ["other", flag]


async def test_bedrock_stream_hands_tool_input_deltas_to_the_artifact_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5256: the Bedrock loop accumulated ``toolUse`` input but never reported
    it, so the live document view stayed empty on Bedrock."""
    from app.llm import bedrock_provider
    from app.llm.base import ChatMessage
    from app.tools.artifact_stream import (bind_tool_call_delta_sink,
                                           reset_tool_call_delta_sink)
    from app.tools.base import ToolDefinition

    events = [
        {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "t1", "name": "generate_file"}}}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": '{"filename": "a.md", '}}}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": '"content": "# Hi"}'}}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "tool_use"}},
    ]
    sent: dict[str, Any] = {}

    class _Client:
        def converse_stream(self, **params: Any) -> dict[str, Any]:
            sent.update(params)
            return {"stream": iter(events)}

    provider = bedrock_provider.BedrockProvider.__new__(bedrock_provider.BedrockProvider)

    async def _client() -> _Client:
        return _Client()

    async def _prepare(messages: Any, tools: Any, model: Any) -> tuple[list, list]:
        return [], [{"role": "user", "content": [{"text": "hi"}]}]

    monkeypatch.setattr(provider, "_get_client", _client, raising=False)
    monkeypatch.setattr(provider, "_prepare_request", _prepare, raising=False)
    monkeypatch.setattr(provider, "default_model", "us.anthropic.claude-sonnet-4-6", raising=False)

    fragments: list[tuple[str, str, str]] = []

    async def _sink(call_id: str, name: str, fragment: str) -> None:
        fragments.append((call_id, name, fragment))

    token = bind_tool_call_delta_sink(_sink)
    try:
        response = await provider.chat_stream_with_tools(
            [ChatMessage(role="user", content="hi")],
            [ToolDefinition(name="generate_file", description="g", input_schema={"type": "object"})],
        )
    finally:
        reset_tool_call_delta_sink(token)

    assert [f[2] for f in fragments] == ['{"filename": "a.md", ', '"content": "# Hi"}']
    assert {(f[0], f[1]) for f in fragments} == {("t1", "generate_file")}
    assert response.tool_calls[0].arguments == {"filename": "a.md", "content": "# Hi"}
    assert sent["additionalModelRequestFields"] == {"anthropic_beta": ["fine-grained-tool-streaming-2025-05-14"]}


async def test_chat_completions_route_hands_argument_deltas_to_the_artifact_stream() -> None:
    """#5266: OpenAI, Azure, Mistral, OpenRouter, vLLM, LiteLLM and the gateway stream
    ``tool_calls[].function.arguments`` deltas; each one reaches the sink as it comes."""
    from types import SimpleNamespace

    from app.llm.openai_compat import consume_openai_stream_with_tools
    from app.tools.base import ToolDefinition

    def _chunk(*, id: str | None = None, name: str | None = None, arguments: str | None = None) -> Any:
        function = SimpleNamespace(name=name, arguments=arguments)
        call = SimpleNamespace(index=0, id=id, function=function)
        delta = SimpleNamespace(content=None, tool_calls=[call], reasoning_content=None)
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)

    chunks = [
        _chunk(id="call_1", name="generate_file", arguments='{"filename": "a.md", '),
        _chunk(arguments='"content": "# Hi"}'),
    ]

    async def _stream() -> Any:
        for chunk in chunks:
            yield chunk

    async def _create(**_params: Any) -> Any:
        return _stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    fragments: list[tuple[str, str, str]] = []

    async def _sink(call_id: str, name: str, fragment: str) -> None:
        fragments.append((call_id, name, fragment))

    token = bind_tool_call_delta_sink(_sink)
    try:
        response = await consume_openai_stream_with_tools(
            client,
            model="gpt-4o",
            oai_messages=[{"role": "user", "content": "hi"}],
            tools=[ToolDefinition(name="generate_file", description="g", input_schema={"type": "object"})],
        )
    finally:
        reset_tool_call_delta_sink(token)

    assert fragments == [
        ("call_1", "generate_file", '{"filename": "a.md", '),
        ("call_1", "generate_file", '"content": "# Hi"}'),
    ]
    assert response.tool_calls is not None
    assert response.tool_calls[0].arguments == {"filename": "a.md", "content": "# Hi"}


async def test_responses_api_route_hands_argument_deltas_to_the_artifact_stream() -> None:
    """#5266: a model sent to ``/v1/responses`` with tools streamed its function call
    arguments as ``response.function_call_arguments.delta`` and the loop dropped them."""
    from types import SimpleNamespace

    from app.llm.openai_responses import responses_chat
    from app.tools.base import ToolDefinition

    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "generate_file", "arguments": ""}
    done = dict(item, arguments='{"filename": "a.md", "content": "# Hi"}')
    events = [
        {"type": "response.output_item.added", "item": item},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"filename": "a.md", '},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '"content": "# Hi"}'},
        {"type": "response.completed", "response": {"output": [done], "status": "completed"}},
    ]

    async def _stream() -> Any:
        for event in events:
            yield event

    class _Responses:
        async def create(self, **_kwargs: Any) -> Any:
            return _stream()

    fragments: list[tuple[str, str, str]] = []

    async def _sink(call_id: str, name: str, fragment: str) -> None:
        fragments.append((call_id, name, fragment))

    token = bind_tool_call_delta_sink(_sink)
    try:
        response = await responses_chat(
            SimpleNamespace(responses=_Responses()),
            model="gpt-6.2-astra",
            oai_messages=[{"role": "user", "content": "hi"}],
            tools=[ToolDefinition(name="generate_file", description="g", input_schema={"type": "object"})],
            is_retryable=lambda exc: False,
            stream=True,
        )
    finally:
        reset_tool_call_delta_sink(token)

    assert fragments == [
        ("call_1", "generate_file", '{"filename": "a.md", '),
        ("call_1", "generate_file", '"content": "# Hi"}'),
    ]
    assert response.tool_calls is not None
    assert response.tool_calls[0].arguments == {"filename": "a.md", "content": "# Hi"}


if TYPE_CHECKING:
    from app.llm.gateway_provider import FiligranGatewayProvider


def _openai_tool(name: str) -> dict[str, Any]:
    schema = {"type": "object", "properties": {"content": {"type": "string"}}}
    return {"type": "function", "function": {"name": name, "description": name, "parameters": schema}}


def test_openai_format_document_tools_carry_the_flag_beside_function() -> None:
    """#5248 reopen: the OpenAI-format routes (AI Gateway, LLM proxy pass-through)
    sent no flag, so Claude buffered the 10 KB content for 32 s."""
    from app.llm.openai_compat import stream_document_tool_inputs
    from app.tools.artifact_stream import STREAMED_INPUT_TOOLS

    tools = [_openai_tool(n) for n in [*sorted(STREAMED_INPUT_TOOLS), "search_knowledge"]]
    marked = {t["function"]["name"]: t for t in stream_document_tool_inputs(tools) or []}
    for name in STREAMED_INPUT_TOOLS:
        assert marked[name]["eager_input_streaming"] is True
        assert "eager_input_streaming" not in marked[name]["function"]
    assert "eager_input_streaming" not in marked["search_knowledge"]
    # The client's own objects are never changed in place, and its own value wins.
    assert all("eager_input_streaming" not in t for t in tools)
    own = {**_openai_tool("generate_file"), "eager_input_streaming": False}
    assert stream_document_tool_inputs([own]) == [own]
    assert stream_document_tool_inputs(None) is None


class _GatewayRecorder:
    def __init__(self, owner: str = "anthropic") -> None:
        self.owner = owner
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "default", "object": "model", "created": 1, "owned_by": self.owner},
                    ],
                },
            )
        self.sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 1,
                "model": "m",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    def provider(self) -> FiligranGatewayProvider:
        from app.core.xtm_auth import _normalize_url
        from app.llm.gateway_provider import (FiligranGatewayProvider,
                                              XtmJwtAuth, _gateway_http_client)

        url = "http://gateway.local:8080"
        client = _gateway_http_client(XtmJwtAuth(_normalize_url(url)), None, transport=httpx.MockTransport(self))
        return FiligranGatewayProvider(api_key=url, http_client=client)


@pytest.fixture
def _gateway_caller() -> Iterator[None]:
    import uuid

    from app.llm.identity import _llm_caller, set_llm_caller

    token = _llm_caller.set(None)
    set_llm_caller(uuid.uuid4(), "alice@example.com")
    yield
    _llm_caller.reset(token)


@pytest.mark.parametrize(
    ("model", "owner", "eager"),
    [
        ("claude-opus-5-5", "anthropic", True),
        ("default", "anthropic", True),
        ("gemini-4-argon", "gemini", False),
        ("default", "openai", False),
    ],
)
async def test_the_gateway_route_streams_document_tool_inputs_of_claude(
    _gateway_caller: None, model: str, owner: str, eager: bool
) -> None:
    """#5248 reopen: claude-opus-5-5 is served through the AI Gateway on the
    Copilot; its tools went out with no ``eager_input_streaming``."""
    from app.llm.base import ChatMessage
    from app.tools.base import ToolDefinition

    schema = {"type": "object", "properties": {"content": {"type": "string"}}}
    tools = [ToolDefinition(name=n, description=n, input_schema=schema) for n in ("generate_file", "search_knowledge")]
    gateway = _GatewayRecorder(owner)
    await gateway.provider().chat([ChatMessage(role="user", content="Write it")], model=model, tools=tools)
    sent = {t["function"]["name"]: t for t in gateway.sent[0]["tools"]}
    assert (sent["generate_file"].get("eager_input_streaming") is True) is eager
    assert "eager_input_streaming" not in sent["search_knowledge"]


async def test_the_proxy_pass_through_streams_document_tool_inputs_through_the_gateway(_gateway_caller: None) -> None:
    """#5248 reopen: the LLM proxy's OpenAI-compatible pass-through sends the
    client's tools as they came, so the lab's generate_file reached Claude with
    no flag; any other OpenAI-compatible endpoint gets the tools unchanged."""
    from app.api.v1.llm_proxy import _pass_through_tools
    from app.llm.custom_openai_provider import CustomOpenAIProvider

    tools = [_openai_tool("generate_file"), _openai_tool("search_knowledge")]
    gateway = _GatewayRecorder("anthropic").provider()
    sent = {t["function"]["name"]: t for t in await _pass_through_tools(gateway, "claude-opus-5-5", tools)}
    assert sent["generate_file"]["eager_input_streaming"] is True
    assert "eager_input_streaming" not in sent["search_knowledge"]
    assert await _pass_through_tools(_GatewayRecorder("gemini").provider(), "gemini-4-argon", tools) == tools
    custom = CustomOpenAIProvider(api_key="none||http://vllm.local:8000/v1")
    assert await _pass_through_tools(custom, "claude-opus-5-5", tools) == tools
