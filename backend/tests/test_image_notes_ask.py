"""A result that shows an image asks for notes on it, once per round (#7296).

An image reaches the model once per turn, whatever tool made it. That rule was
told by two tools out of the dozen that attach one: the others' pictures were
pruned, then refused, before the agent had read that notes were expected. The
loop now ends every image-bearing result with the ask, at the boundary where the
rule itself is applied.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.llm.base import AGENT_CHECK_FILE_SOURCE, ChatMessage, ChatResponse, FileRef
from app.tools import agent_loop as al
from app.tools.base import (
    CallableToolExecutor,
    CompositeToolExecutor,
    FileContext,
    ToolCall,
    ToolDefinition,
    ToolResult,
    files_for_reply,
)
from tests.test_tool_call_dedup import (
    _quiet_langfuse,  # noqa: F401 - pytest fixture
    _ScriptedLLM,
    _tool_call_response,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_quiet_langfuse")]

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
ONCE = "are not sent again this turn"
CLAIM = "The PNG is attached to this result."


class _LLM(_ScriptedLLM):
    """Keeps what each request carried; drops every image already seen before request *drop_at*."""

    def __init__(self, script: list[ChatResponse], *, drop_at: int | None = None) -> None:
        super().__init__(script)
        self.requests: list[list[ChatMessage]] = []
        self._drop_at = drop_at

    async def chat(self, messages, model=None, tools=None, **kwargs):
        if len(self.requests) + 1 == self._drop_at:
            for message in messages:
                if message.role == "tool" and message.files:
                    al._drop_tool_result_files(message)
        self.requests.append([dataclasses.replace(message) for message in messages])
        return await super().chat(messages, model=model, tools=tools, **kwargs)

    def results(self, request: int) -> list[ChatMessage]:
        """The tool results request *request* (1-based) carried."""
        return [message for message in self.requests[request - 1] if message.role == "tool"]


def _png(name: str) -> FileRef:
    return FileRef.from_bytes(PNG, name, "image/png", file_id=str(uuid.uuid5(uuid.NAMESPACE_URL, name)))


def _definition(name: str) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        source="test",
    )


def _shooter(results: dict[int, ToolResult]) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """A tool ``shoot(n)`` answering the prepared result *n*."""

    async def _shoot(n: int = 1, **_kw: object) -> ToolResult:
        return results[n]

    executor = CallableToolExecutor()
    executor.register("shoot", _shoot)
    return [_definition("shoot")], executor


def _shot(*refs: FileRef, text: str = "Captured.") -> ToolResult:
    return ToolResult(tool_call_id="", content=f"{text} {CLAIM}", files=list(refs), attachment_sentence=CLAIM)


def _shoot(call_id: str, n: int = 1) -> ToolCall:
    return ToolCall(id=call_id, name="shoot", arguments={"n": n})


def _files_suite(monkeypatch) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    from tests.test_file_read_edit_tools import _build

    return _build(monkeypatch, [])


async def _run(llm: _LLM, *suites, ctx: FileContext | None = None) -> list[ChatMessage]:
    composite = CompositeToolExecutor()
    for definitions, executor in suites:
        composite.add_tools(definitions, executor)
    messages = [ChatMessage(role="user", content="look")]
    await al.run_agent_loop(
        llm=llm,
        messages=messages,
        tools=composite.all_tools,
        executor=composite,
        max_iterations=10,
        file_context=ctx if ctx is not None else FileContext(),
    )
    return messages


DONE = ChatResponse(content="Done.", model="stub")


async def test_any_result_showing_an_image_asks_for_notes_and_names_the_file(monkeypatch) -> None:
    """A tool that says nothing about notes, and names its file only inside a link."""
    ref = _png("a.png")
    result = _shot(ref, text=f"![shot](/api/v1/chat/files/{ref.file_id}/download)")
    llm = _LLM([_tool_call_response(_shoot("a")), DONE])
    await _run(llm, _shooter({1: result}), _files_suite(monkeypatch))
    (sent,) = llm.results(2)
    assert sent.files == [ref]
    assert "annotate_file(file_id=..., notes=...)" in sent.content
    assert ONCE in sent.content
    assert f"Image file_id: {ref.file_id}" in sent.content


@pytest.mark.parametrize(
    "calls",
    [
        pytest.param([_shoot("a", 1)], id="sequential"),
        pytest.param([_shoot("a", 1), _shoot("b", 2), _shoot("c", 3)], id="parallel round"),
        pytest.param([_shoot("a", 1), _shoot("b", 1)], id="mirrored duplicate"),
    ],
)
async def test_a_round_asks_once(monkeypatch, calls: list[ToolCall]) -> None:
    refs = {n: _png(f"{n}.png") for n in (1, 2, 3)}
    llm = _LLM([_tool_call_response(*calls), DONE])
    await _run(llm, _shooter({n: _shot(ref) for n, ref in refs.items()}), _files_suite(monkeypatch))
    sent = llm.results(2)
    assert len(sent) == len(calls) and all(message.files for message in sent)
    assert "".join(message.content for message in sent).count("annotate_file") == 1
    for call, message in zip(calls, sent, strict=True):
        assert f"Image file_id: {refs[call.arguments['n']].file_id}" in message.content


async def test_the_next_round_asks_again(monkeypatch) -> None:
    llm = _LLM([_tool_call_response(_shoot("a", 1)), _tool_call_response(_shoot("b", 2)), DONE])
    await _run(llm, _shooter({1: _shot(_png("1.png")), 2: _shot(_png("2.png"))}), _files_suite(monkeypatch))
    assert ONCE in llm.results(3)[-1].content


async def test_an_image_that_has_notes_is_not_asked_for_them_again(monkeypatch) -> None:
    noted, bare = _png("noted.png"), _png("bare.png")
    noted.notes = "a blue square"
    llm = _LLM([_tool_call_response(_shoot("a", 1)), _tool_call_response(_shoot("b", 2)), DONE])
    await _run(llm, _shooter({1: _shot(noted), 2: _shot(noted, bare)}), _files_suite(monkeypatch))
    assert ONCE not in llm.results(2)[0].content
    assert ONCE in llm.results(3)[-1].content, "one of its images has none"


async def test_a_file_that_is_no_image_asks_for_nothing(monkeypatch) -> None:
    sheet = FileRef.from_bytes(b"a,b", "a.csv", "text/csv")
    result = ToolResult(tool_call_id="", content="Saved.", files=[sheet])
    llm = _LLM([_tool_call_response(_shoot("a")), DONE])
    await _run(llm, _shooter({1: result}), _files_suite(monkeypatch))
    assert llm.results(2)[0].content == "Saved."


async def test_a_run_without_annotate_file_is_never_told_to_call_it() -> None:
    """Told the image is shown once all the same, in the result and once its pixels are gone."""
    llm = _LLM([_tool_call_response(_shoot("a")), _tool_call_response(_shoot("b", 2)), DONE], drop_at=3)
    await _run(llm, _shooter({1: _shot(_png("a.png")), 2: ToolResult(tool_call_id="", content="ok")}))
    shown, dropped = llm.results(2)[0], llm.results(3)[0]
    assert ONCE in shown.content and "Write down in your answer" in shown.content
    assert dropped.files is None and "Already viewed at step 1" in dropped.content
    for message in (shown, dropped):
        assert "annotate_file" not in message.content


async def test_a_same_named_tool_of_another_source_is_not_the_one_that_saves_notes() -> None:
    other = CallableToolExecutor()

    async def _annotate(**_kw: object) -> str:
        return "ok"

    other.register("annotate_file", _annotate)
    llm = _LLM([_tool_call_response(_shoot("a")), DONE])
    await _run(llm, _shooter({1: _shot(_png("a.png"))}), ([_definition("annotate_file")], other))
    assert "annotate_file" not in llm.results(2)[0].content


async def test_the_ask_goes_with_the_pixels_and_the_ids_stay(monkeypatch) -> None:
    first, second = _png("1.png"), _png("2.png")
    llm = _LLM(
        [
            _tool_call_response(_shoot("a", 1)),
            _tool_call_response(_shoot("b", 2)),
            DONE,
        ],
        drop_at=3,
    )
    results = {1: _shot(first, second, text="Two pages."), 2: ToolResult(tool_call_id="", content="ok")}
    await _run(llm, _shooter(results), _files_suite(monkeypatch))
    dropped = llm.results(3)[0]
    assert dropped.files is None
    assert "Look at the image(s)" not in dropped.content and CLAIM not in dropped.content
    assert dropped.content.count("Already viewed at step 1") == 1
    assert dropped.content.startswith("Two pages.")
    assert f"\n\nImage file_id: {first.file_id}, {second.file_id}\n\n" in dropped.content


async def test_the_ask_is_not_stored_with_a_message_whose_files_are_not() -> None:
    from app.services.builtin_tools.prompting import serialize_messages
    from app.services.turn_checkpoint import _entries

    llm = _LLM([_tool_call_response(_shoot("a")), DONE])
    messages = await _run(llm, _shooter({1: _shot(_png("a.png"))}))
    result = next(message for message in messages if message.role == "tool")
    assert ONCE in result.content
    for stored in (_entries([result]), serialize_messages([result])):
        assert ONCE not in stored[0]["content"]
        assert "Image file_id: " in stored[0]["content"]


async def test_notes_on_a_check_picture_are_quoted_and_change_nothing_on_the_reply(monkeypatch) -> None:
    """A page render or a slide capture is a working file of the turn once its
    result is appended (``test_check_files_working``): the notes land on that
    very ref, and add no file."""
    page = _png("page-01.png")
    page.source = AGENT_CHECK_FILE_SOURCE
    without_notes = FileContext()
    await _run(_LLM([_tool_call_response(_shoot("a")), DONE]), _shooter({1: _shot(page)}), ctx=without_notes)
    ctx = FileContext()
    note = ToolCall(id="n", name="annotate_file", arguments={"file_id": page.file_id, "notes": "a title and a table"})
    read = ToolCall(id="r", name="read_file_content", arguments={"file_id": page.file_id})
    llm = _LLM(
        [_tool_call_response(_shoot("a")), _tool_call_response(note), _tool_call_response(read), DONE],
        drop_at=3,
    )
    await _run(llm, _shooter({1: _shot(page)}), _files_suite(monkeypatch), ctx=ctx)

    assert "your notes: a title and a table" in llm.results(3)[0].content, "the pruned capture quotes them"
    again = llm.results(4)[-1]
    assert not again.is_error and "Your notes: a title and a table" in again.content
    assert [ref.file_id for ref in ctx.list_files()] == [ref.file_id for ref in without_notes.list_files()]
    assert all(ref.is_working_file for ref in ctx.list_files())


@pytest.mark.parametrize(
    ("source", "carried"),
    [pytest.param(AGENT_CHECK_FILE_SOURCE, False, id="check picture"), pytest.param("agent", True, id="deliverable")],
)
async def test_notes_on_a_picture_of_an_earlier_turn_do_not_put_it_on_this_reply(
    monkeypatch, source: str, carried: bool
) -> None:
    """Looked up by its id, a check picture joins the turn as a file fetched to
    read: this reply carries it only when it names it."""
    from app.services.builtin_tools import media

    page = _png("page-01.png")
    page.source = source

    async def _load(_file_id: str, **_kw: object) -> FileRef:
        return page

    monkeypatch.setattr(media, "_load_scoped_file_ref", _load)
    ctx = FileContext()
    note = ToolCall(id="n", name="annotate_file", arguments={"file_id": page.file_id, "notes": "a title"})
    await _run(_LLM([_tool_call_response(note), DONE]), _files_suite(monkeypatch), ctx=ctx)
    assert page.notes == "a title"
    ids = [ref.file_id for ref in ctx.list_files()]
    assert ids == [page.file_id]
    assert files_for_reply(ctx, ids, "The page has a title.") == (ids if carried else [])
    assert files_for_reply(ctx, ids, f"[[FILE:{page.file_id}]]") == ids


def _browser(monkeypatch) -> tuple[list[ToolDefinition], CallableToolExecutor, str]:
    from app.services.builtin_tools import build_browser_tool

    stored = SimpleNamespace(
        id=uuid.uuid4(), filename="shot.png", content_type="image/png", size=len(PNG), s3_object_name="chat/shot.png"
    )

    async def _screenshot(_session_key, full_page=False, selector=None) -> bytes:
        return PNG

    async def _persist(**_kw: object) -> SimpleNamespace:
        return stored

    monkeypatch.setattr("app.services.browser_tool.browser_screenshot", _screenshot)
    monkeypatch.setattr("app.services.builtin_tools._shared._persist_generated_file", _persist)
    definitions, executor = build_browser_tool("agent:conv", db=object(), user_id=str(uuid.uuid4()))
    return definitions, executor, str(stored.id)


def _computer(monkeypatch) -> tuple[list[ToolDefinition], CallableToolExecutor, str]:
    from app.models.runner import Runner
    from app.services.builtin_tools import computer_use
    from tests.test_runner_read_truncation import _Session

    owner = uuid.uuid4()
    runner = Runner(
        id=uuid.uuid4(),
        user_id=owner,
        name="desk",
        platform="linux",
        key_prefix="run-xxxxxxxx",
        key_hash="hash",
        permission_mode="restricted",
        capabilities=["screenshot"],
        labels=[],
        is_active=True,
        status="online",
        last_seen_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    stored = SimpleNamespace(
        id=uuid.uuid4(), filename="desk.png", content_type="image/png", size=len(PNG), s3_object_name="runner/desk.png"
    )

    async def _dispatch(**_kw: object) -> tuple[str, str]:
        return "cmd-1", "pending"

    async def _await_result(_command_id, timeout=None, *, not_after=None) -> dict:
        return {
            "id": "cmd-1",
            "status": "completed",
            "result": {},
            "error": None,
            "result_file_id": str(stored.id),
            "kind": "screenshot",
        }

    monkeypatch.setattr(computer_use, "async_session", lambda: _Session(runner, stored))
    monkeypatch.setattr(computer_use, "authorize_command", lambda *_a, **_k: None)
    monkeypatch.setattr(computer_use, "command_requires_approval", lambda *_a, **_k: False)
    monkeypatch.setattr(computer_use, "dispatch_command", _dispatch)
    monkeypatch.setattr(computer_use, "await_result", _await_result)
    definitions, executor = computer_use.build_computer_use_tools(
        user_id=str(owner),
        is_admin=False,
        user_group_ids=[],
        agent_runner_ids=None,
        agent_runner_labels=None,
        conversation_id=str(uuid.uuid4()),
    )
    return definitions, executor, str(stored.id)


@pytest.mark.parametrize(
    ("suite", "tool", "arguments"),
    [
        pytest.param(_browser, "browser", {"action": "screenshot"}, id="browser"),
        pytest.param(_computer, "computer_screenshot", {}, id="computer_screenshot"),
    ],
)
async def test_a_screenshot_annotated_then_pruned_is_answered_with_its_notes(
    monkeypatch, suite, tool: str, arguments: dict
) -> None:
    files = _files_suite(monkeypatch)
    definitions, executor, file_id = suite(monkeypatch)
    shoot = ToolCall(id="s", name=tool, arguments=arguments)
    note = ToolCall(id="n", name="annotate_file", arguments={"file_id": file_id, "notes": "a login form"})
    read = ToolCall(id="r", name="read_file_content", arguments={"file_id": file_id})
    llm = _LLM(
        [_tool_call_response(shoot), _tool_call_response(note), _tool_call_response(read), DONE],
        drop_at=3,
    )
    await _run(llm, (definitions, executor), files)

    shown = llm.results(2)[0]
    assert shown.files, shown.content
    assert shown.content.count("annotate_file") == 1 and ONCE in shown.content
    assert f"file_id {file_id}" in shown.content or f"file_id: {file_id}" in shown.content
    pruned = llm.results(3)[0]
    assert pruned.files is None and ONCE not in pruned.content
    assert "your notes: a login form" in pruned.content
    again = llm.results(4)[-1]
    assert not again.is_error and not again.files
    assert "Your notes: a login form" in again.content


async def test_the_openai_notice_goes_with_the_ask() -> None:
    """The follow-up user message that carries the pixels on the OpenAI path
    says they are visible: it must be there exactly as long as the ask is."""
    from app.llm.base import TOOL_RESULT_VISION_NOTICE, build_openai_messages_async
    from tests.test_tool_result_image_note import _png as _decodable_png

    llm = _LLM([_tool_call_response(_shoot("a")), _tool_call_response(_shoot("b", 2)), DONE], drop_at=3)
    await _run(llm, _shooter({1: _shot(_decodable_png("a.png")), 2: ToolResult(tool_call_id="", content="ok")}))
    shown, dropped = [json.dumps(await build_openai_messages_async(sent, "openai")) for sent in llm.requests[1:3]]
    assert ONCE in shown and TOOL_RESULT_VISION_NOTICE in shown
    assert ONCE not in dropped and TOOL_RESULT_VISION_NOTICE not in dropped
