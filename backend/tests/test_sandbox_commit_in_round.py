"""A check started in the same tool round as a commit from the workspace (#6634).

``create_github_commit`` rewrites the checkout record it commits from, twice.
A ``sandbox_run_command`` of the same round read the file list in between and
failed on the record's old content, dropped since. The dispatcher now counts
such a commit on the session (``WorkspaceSession.committing``), apart from the
workspace writes: a check waits for it, while the commit still waits for the
edits of its round and never for itself.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from app.integrations.providers.github import contents
from app.services import code_interpreter
from app.services.builtin_tools import sandbox_workspace as tools_module
from app.services.builtin_tools.media import build_code_interpreter_tool
from app.services.sandbox_workspace import commands, services
from app.services.sandbox_workspace import session as session_module
from app.services.sandbox_workspace.checkout import build_record, write_record
from app.services.sandbox_workspace.session import WorkspaceSession
from app.services.sandbox_workspace.store import MemoryWorkspaceStore
from app.tools.base import (
    CallableToolExecutor,
    CompositeToolExecutor,
    FileContext,
    ToolCall,
    ToolDefinition,
    ToolResult,
    commits_workspace,
    current_workspace,
)

OLD, NEW = "a" * 40, "c" * 40
RECORD = "co/.xtm-checkout"


def _commit_definition(name: str = "create_github_commit") -> ToolDefinition:
    definitions = contents.register({}, CallableToolExecutor(), lambda *_a, **_k: None)
    return next(d for d in definitions if d.name == name)


class Round:
    """One run's tools: the real workspace tools, and the commit tool with GitHub left out of its handler."""

    def __init__(self, composite: CompositeToolExecutor, session: WorkspaceSession) -> None:
        self.composite = composite
        self.session = session
        #: The modified paths each from_checkout commit read as its change set.
        self.carried: list[tuple[str, ...]] = []
        #: The commit the checkout record named when each command started.
        self.seen: list[str] = []
        self.fail = False
        self.commit_seconds = 0.15

    async def commit_handler(self, from_checkout: str = "", files: list[dict[str, Any]] | None = None, **_: Any) -> str:
        sink = current_workspace()
        record = None
        if from_checkout:
            record, changes = await sink.checkout_changes(from_checkout, None)
            self.carried.append(changes.modified)
            await sink.note_checkout_pending(record, branch="b", parent="b" * 40, written={}, removed=[])
        await asyncio.sleep(self.commit_seconds)
        if self.fail:
            raise RuntimeError("GitHub refused")
        if record is not None:
            await sink.advance_checkout(record, commit=NEW, ref="b", written={"a.py": b"new\n"}, removed=[])
        elif files and files[0].get("file_id"):
            await sink.advance_checkout_files(
                repository="o/r", branch="b", parent=OLD, commit=NEW, written={"co/a.py": ("a.py", b"old\n")}
            )
        return "committed"

    async def call(self, name: str, **arguments: Any) -> ToolResult:
        return await self.composite.execute_tool(ToolCall(id=uuid.uuid4().hex, name=name, arguments=arguments))

    async def run(self, *calls: Any) -> list[ToolResult]:
        """The calls of one round, far under the 60 s bound of a wait."""
        return await asyncio.wait_for(asyncio.gather(*calls), 20)

    def commit(self) -> Any:
        return self.call("create_github_commit", repo="o/r", message="m", branch="b", from_checkout="co")

    def check(self) -> Any:
        return self.call("sandbox_run_command", checkout="co")

    def edit(self, kind: str) -> Any:
        if kind == "tool":
            return self.call("sandbox_write_file", path="co/a.py", content="new\n", overwrite=True)
        return self.call("code_interpreter", code="open('workspace/co/a.py', 'w').write('new\\n')")


@pytest.fixture
async def tool_round(monkeypatch: pytest.MonkeyPatch) -> Round:
    from app.core.config import settings

    monkeypatch.setattr(settings, "custom_tool_sandbox", "opensandbox")
    monkeypatch.setattr(settings, "disable_code_interpreter", False)
    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)
    memory = MemoryWorkspaceStore()
    monkeypatch.setattr(session_module, "default_store", lambda: memory)

    composite = CompositeToolExecutor()
    composite.set_file_context(FileContext())
    definitions, executor = build_code_interpreter_tool(user_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4()))
    composite.add_tools(definitions, executor)
    session = executor.session  # type: ignore[attr-defined]
    current = Round(composite, session)
    commit = CallableToolExecutor()
    commit.register("create_github_commit", current.commit_handler)
    composite.add_tools([_commit_definition()], commit)

    async def execute_python(_code: str, *, workspace: WorkspaceSession, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        await workspace.put_bytes("co/a.py", b"new\n")
        return {"stdout": "ok", "stderr": "", "images": [], "output_files": []}

    async def list_checks(workspace: WorkspaceSession, **_kwargs: Any) -> str:
        _entry, data = await workspace.get_bytes(RECORD)
        current.seen.append(json.loads(data)["commit"])
        return "checks"

    monkeypatch.setattr(code_interpreter, "execute_python", execute_python)
    monkeypatch.setattr(commands, "list_checks", list_checks)
    monkeypatch.setattr(services, "list_declared", list_checks)

    files = [("a.py", b"old\n"), ("b.py", b"b\n")]
    await session.put_tree(files, under="co")
    record = build_record(
        provider="github", repository="o/r", ref="b", commit=OLD, path="co", sub_paths=(), files=files
    )
    await write_record(session, record, operation="put")
    return current


@pytest.mark.parametrize(
    ("arguments", "counted"),
    [
        ({"from_checkout": "co"}, True),
        ({"files": [{"path": "x"}, {"path": "a.py", "workspace_path": "co/a.py"}]}, True),
        ({"files": [{"path": "a.py", "content": "x"}]}, False),
        ({"files": [{"path": "a.py", "file_id": "f"}], "from_checkout": " "}, False),
        ({"delete_paths": ["a.py"]}, False),
        (None, False),
    ],
)
def test_only_a_commit_of_workspace_files_is_counted(arguments: Any, counted: bool) -> None:
    assert commits_workspace(_commit_definition(), arguments) is counted


def test_a_one_file_commit_of_a_workspace_file_is_counted_too() -> None:
    definition = _commit_definition("create_or_update_github_file")
    assert commits_workspace(definition, {"path": "a.py", "workspace_path": "co/a.py"})
    assert not commits_workspace(definition, {"path": "a.py", "content": "x"})


@pytest.mark.parametrize("command", ["sandbox_run_command", "sandbox_start_service"])
async def test_a_command_next_to_a_commit_runs_after_the_record_moved_and_says_so(
    tool_round: Round, command: str
) -> None:
    result, _commit = await tool_round.run(tool_round.call(command, checkout="co"), tool_round.commit())
    assert tool_round.seen == [NEW]
    assert result.content.startswith("Ran after the commit(s) of this round made from the workspace ended (")


async def test_a_command_waits_for_a_files_commit_of_a_checkout_file_too(tool_round: Round) -> None:
    files = [{"path": "a.py", "workspace_path": "co/a.py"}]
    await tool_round.run(
        tool_round.check(),
        tool_round.call("create_github_commit", repo="o/r", message="m", branch="b", files=files),
    )
    assert tool_round.seen == [NEW]


async def test_a_command_does_not_wait_for_a_commit_that_touches_no_workspace_file(tool_round: Round) -> None:
    ended: list[str] = []

    async def then(name: str, call: Any) -> None:
        await call
        ended.append(name)

    tool_round.commit_seconds = 0.5
    files = [{"path": "z.py", "content": "z\n"}]
    commit = tool_round.call("create_github_commit", repo="o/r", message="m", branch="b", files=files)
    await tool_round.run(then("commit", commit), then("check", tool_round.check()))
    assert ended == ["check", "commit"] and tool_round.seen == [OLD]


@pytest.mark.parametrize("kind", ["tool", "code_interpreter"])
@pytest.mark.parametrize("edit_first", [True, False])
async def test_a_commit_carries_the_edit_of_its_round(tool_round: Round, kind: str, edit_first: bool) -> None:
    calls = [tool_round.edit(kind), tool_round.commit()]
    await tool_round.run(*(calls if edit_first else reversed(calls)))
    assert tool_round.carried == [("a.py",)]


async def test_a_commit_an_interpreter_call_and_a_check_of_one_round_all_end(tool_round: Round) -> None:
    results = await tool_round.run(tool_round.check(), tool_round.commit(), tool_round.edit("code_interpreter"))
    assert not any(result.is_error for result in results)
    assert tool_round.carried == [("a.py",)] and tool_round.seen == [NEW]


async def test_a_failed_commit_releases_the_check(tool_round: Round) -> None:
    tool_round.fail = True
    _result, commit = await tool_round.run(tool_round.check(), tool_round.commit())
    assert commit.is_error
    assert tool_round.seen == [OLD]
    assert await tool_round.session.commits_settled(0) == (0.0, 0)


async def test_a_commit_past_the_bound_is_named_in_the_answer(
    tool_round: Round, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools_module, "SETTLE_TIMEOUT_SECONDS", 0.05)
    tool_round.commit_seconds = 0.5
    result, _commit = await tool_round.run(tool_round.check(), tool_round.commit())
    assert "for 1 commit(s) of this round still in flight" in result.content
    assert "may not see the checkout record" in result.content
