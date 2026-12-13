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

import pytest

from app.tools.artifact_stream import (
    ARTIFACT_MAX_CHARS,
    ARTIFACT_PROGRESS_EVENT,
    ArtifactStreamTracker,
    artifact_language,
    bind_tool_call_delta_sink,
    report_tool_call_delta,
    reset_tool_call_delta_sink,
    tool_call_deltas_wanted,
)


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
    args = json.dumps({"filename": "data.json", "content": '{"a": 1}'})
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
    args = json.dumps({"filename": "a.md", "content": "x" * 2000})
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
    args = json.dumps({"content": content, "filename": "n.txt"})
    for frag in _fragments(args, 1):
        await tracker.on_delta("c", "generate_file", frag)
    await tracker.finish()
    assert _rebuild([ev for ev in events if "append" in ev]) == content


async def test_skips_nested_values_before_the_fields():
    events: list[dict] = []

    async def sink(payload):
        events.append(payload)

    tracker = ArtifactStreamTracker(sink)
    args = json.dumps({"file_context": {"a": [1, {"b": "}"}]}, "filename": "x.json", "content": '{"k": 1}'})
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
    args = json.dumps({"filename": "big.log", "content": "a" * (ARTIFACT_MAX_CHARS + 10)})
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
    for frag in _fragments(json.dumps({"filename": "long.md", "content": content}), 50):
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
    frags = _fragments(json.dumps({"filename": "q.kql", "content": "SigninLogs | take 10"}))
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


async def test_code_interpreter_code_streams_as_a_python_working_view():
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

    assert events
    assert {ev["kind"] for ev in events} == {"working"}
    assert {ev["language"] for ev in events} == {"python"}
    assert {ev["tool"] for ev in events} == {"code_interpreter"}
    assert _rebuild(events) == code
    assert events[-1]["done"] is True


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
    from app.tools.artifact_stream import ARTIFACT_SAVED_EVENT, report_artifact_saved
    from app.tools.tool_events import bind_tool_event_sink, reset_tool_event_sink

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
    from app.tools.artifact_stream import ARTIFACT_EDIT_ENDED_EVENT, report_artifact_edit_ended
    from app.tools.tool_events import bind_tool_event_sink, reset_tool_event_sink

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
    assert {"generate_file", "edit_file_content", "code_interpreter"} <= STREAMED_INPUT_TOOLS
    for name in STREAMED_INPUT_TOOLS:
        assert wired[name]["eager_input_streaming"] is True
    assert "eager_input_streaming" not in wired["search_knowledge"]
