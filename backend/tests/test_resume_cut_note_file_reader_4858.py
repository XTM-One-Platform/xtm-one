"""#4858: a replay cut note and the resume note name ``read_file_content`` only
to a run that is offered it; a run without the files group gets a path it holds
(the code interpreter's mount, else the call to make again)."""

from __future__ import annotations

import pytest
from app.llm.base import ChatMessage
from app.services import turn_checkpoint
from app.services.turn_checkpoint import (ResumedWork, file_reader_callable,
                                          resume_note)
from app.tools.base import ToolCall, ToolDefinition, offering_tools


@pytest.fixture(autouse=True)
def _code_interpreter_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "disable_code_interpreter", False)


def _tool(name: str, source: str) -> ToolDefinition:
    return ToolDefinition(name=name, description="d", input_schema={"type": "object", "properties": {}}, source=source)


_READER = _tool("read_file_content", "builtin:files")
_INTERPRETER = _tool("code_interpreter", "builtin:code_interpreter")
_OTHER = _tool("search_github_code", "integration:github")


def _resumed_with_a_spill() -> ResumedWork:
    call = ToolCall(id="c1", name="load_skill", arguments={"name": "x"})
    return ResumedWork(
        found=True,
        messages=[ChatMessage(role="assistant", content="", tool_calls=[call])],
        spilled=[
            {
                "call_id": "c1",
                "name": "load_skill",
                "chars": 40_000,
                "file_id": "f-1",
                "call": 'load_skill({"name": "x"})',
            }
        ],
    )


# --- the cut marker on a replayed result ---------------------------------------------------------


def test_cut_marker_names_the_reader_when_the_files_suite_is_offered() -> None:
    with offering_tools([_READER, _OTHER]):
        text = turn_checkpoint._cut_note(40_000, "f-1", "r.txt", call='load_skill({"name": "x"})')
    assert 'read_file_content(file_id="f-1") reads it.' in text


def test_cut_marker_never_names_the_reader_without_the_files_suite() -> None:
    with offering_tools([_OTHER]):
        text = turn_checkpoint._cut_note(40_000, "f-1", "r.txt", call='load_skill({"name": "x"})')
    assert "read_file_content" not in text
    # A path the run holds: the call that returned the result, with a narrower page.
    assert 'call load_skill({"name": "x"}) again' in text
    assert "narrower page" in text


def test_cut_marker_without_the_reader_names_the_mount_when_the_interpreter_is_offered() -> None:
    with offering_tools([_INTERPRETER]):
        text = turn_checkpoint._cut_note(40_000, "f-1", "r.txt")
    assert "read_file_content" not in text
    assert "code_interpreter opens it as attachments/" in text


def test_cut_marker_with_both_names_the_reader_and_the_mount() -> None:
    with offering_tools([_READER, _INTERPRETER]):
        text = turn_checkpoint._cut_note(40_000, "f-1", "r.txt")
    assert 'read_file_content(file_id="f-1") reads it, and code_interpreter opens it as attachments/' in text


def test_explicit_decision_wins_over_the_surface() -> None:
    """A resume entry point decides before any loop: its flag is the answer."""
    text = turn_checkpoint._cut_note(40_000, "f-1", "r.txt", call="t()", file_reader=False)
    assert "is in no file this turn can read" in text
    assert "read_file_content" not in text and "call t() again" in text
    assert "read_file_content" in turn_checkpoint._cut_note(40_000, "f-1", "r.txt", file_reader=True)


# --- the resume note ------------------------------------------------------------------------------


def test_resume_note_names_the_reader_when_it_is_offered() -> None:
    note = resume_note(_resumed_with_a_spill(), file_reader=True)
    assert note is not None
    assert "(read_file_content): load_skill" in note.content


def test_resume_note_without_the_files_suite_names_the_call_to_make_again() -> None:
    note = resume_note(_resumed_with_a_spill(), file_reader=False)
    assert note is not None
    assert "read_file_content" not in note.content
    assert 'load_skill({"name": "x"}) (40,000 characters)' in note.content
    assert "call the tool again" in note.content


def test_resume_note_without_the_reader_but_with_the_interpreter_names_the_mount() -> None:
    note = resume_note(_resumed_with_a_spill(), file_reader=False, code_interpreter=True)
    assert note is not None
    assert "read_file_content" not in note.content
    assert "(attachments/ in code_interpreter): load_skill" in note.content


# --- the decision an entry point makes ------------------------------------------------------------


def test_file_reader_callable_reads_the_group_the_allow_list_and_the_deny_list() -> None:
    assert file_reader_callable(["files", "web"]) is True
    assert file_reader_callable(["web", "code_interpreter"]) is False
    assert file_reader_callable([]) is False
    assert file_reader_callable(None) is False
    assert file_reader_callable(["files"], ["read_file_content"]) is False
    assert file_reader_callable(["files"], None, {"files": ["generate_file"]}) is False
    assert file_reader_callable(["files"], None, {"files": ["read_file_content"]}) is True
    # #5257: a former id is read as it is and enables nothing.
    assert file_reader_callable(["generate_file"]) is False


def test_every_resume_entry_point_passes_the_file_reader_decision() -> None:
    """The web, REST, channel, cut-turn and A2A / assignment resumes resolve the flag."""
    import inspect

    from app.a2a import tasks
    from app.api.v1 import chat
    from app.channels import router
    from app.services import assignment_engine, parent_wake

    for module in (chat, router, parent_wake, tasks, assignment_engine):
        source = inspect.getsource(module)
        starts = [i for i in range(len(source)) if source.startswith(".load_replay(", i)]
        assert starts, module.__name__
        for start in starts:
            # The call's arguments: up to the parenthesis that closes it.
            depth, end = 0, start + len(".load_replay")
            while end < len(source):
                depth += {"(": 1, ")": -1}.get(source[end], 0)
                if depth == 0:
                    break
                end += 1
            call = source[start:end]
            assert "file_reader=" in call, f"{module.__name__}: {call}"
