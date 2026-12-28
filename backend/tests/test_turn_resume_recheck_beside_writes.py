"""A resumed turn repeats an interrupted check in the same round as an edit (#7003).

Seen on 27 December 2026: the edit fixed a lint finding, and the lint repeated
beside it was answered with the run made before the edit. The guard asked the
check's ``landed_probe`` while it sorted the round, before any call of it ran.
A tool declared ``recheck_after_write`` sent next to another call is now probed
when it is dispatched, once the writes and the commits of its round ended.

Every test goes through the agent loop with the real workspace tools: the
interrupted attempt's command ran for real (the fake container of
``test_sandbox_run_command.py``), and the calls of the resumed turn's first
round run together.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from app.integrations.providers.github import contents
from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services.builtin_tools import sandbox_workspace as tools_module
from app.services.builtin_tools.media import build_code_interpreter_tool
from app.services.sandbox_workspace import commands
from app.services.sandbox_workspace import session as session_module
from app.services.sandbox_workspace.checkout import build_record, write_record
from app.services.sandbox_workspace.store import MemoryWorkspaceStore
from app.services.turn_checkpoint import ResumedWork, in_flight_calls, resume_note
from app.tools.agent_loop import run_agent_loop
from app.tools.base import (
    RECHECK_PROBE_TIMEOUT,
    CallableToolExecutor,
    CompositeToolExecutor,
    FileContext,
    HumanInputRequestedError,
    ToolCall,
    ToolDefinition,
    ToolResult,
    current_workspace,
)
from tests import test_sandbox_run_command as run_command_tests

#: The fake OpenSandbox API of the run-command tests: a real detached process per command.
api = run_command_tests.api

Call = tuple[str, dict[str, Any]]

READS = "print('read', open('a.py').read().strip(), 'record', open('.xtm-checkout').read().count('c' * 40))"
CHECK: Call = ("sandbox_run_command", {"checkout": "co", "check": "quick"})
#: A free command: it may have effects, so it must never run again unseen.
FREE: Call = ("sandbox_run_command", {"checkout": "co", "argv": ["python", "-c", READS]})
EDIT: Call = ("sandbox_edit_file", {"path": "co/a.py", "edits": [{"find": "old", "replace": "edited"}]})
REFUSED: Call = ("sandbox_edit_file", {"path": "co/a.py", "edits": [{"find": "absent", "replace": "edited"}]})
READ: Call = ("sandbox_read_file", {"path": "co/a.py"})
COMMIT: Call = ("create_github_commit", {"repo": "o/r", "message": "m", "branch": "b", "from_checkout": "co"})

both_orders = pytest.mark.parametrize("check_first", [False, True])


class _Rounds(BaseLLMProvider):
    """Sends each of *rounds* in one response, then ends."""

    provider_name = "scripted"

    def __init__(self, *rounds: list[Call]) -> None:
        self.rounds = list(rounds)
        self.sent = 0

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        tools: list[ToolDefinition] | None = None,
        **kwargs: Any,
    ) -> ChatResponse:
        if not self.rounds:
            return ChatResponse(content="done", model="m")
        calls = []
        for name, arguments in self.rounds.pop(0):
            self.sent += 1
            calls.append(ToolCall(id=f"r{self.sent}", name=name, arguments=dict(arguments)))
        return ChatResponse(content="", model="m", tool_calls=calls)

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        raise NotImplementedError

    async def list_models(self) -> list[str]:
        return ["m"]


def _resumed(*interrupted: Call) -> list[ChatMessage]:
    """The messages of a turn whose attempt was cut while *interrupted* ran, all in one round."""
    calls = [ToolCall(id=f"b{i}", name=name, arguments=dict(a)) for i, (name, a) in enumerate(interrupted)]
    cut = [ChatMessage(role="assistant", content="", tool_calls=calls)]
    note = resume_note(ResumedWork(found=True, in_flight=in_flight_calls(cut)))
    assert note is not None
    return [ChatMessage(role="system", content="s"), ChatMessage(role="user", content="go"), note]


class Turn:
    """A resumed turn on a workspace whose checkout holds ``a.py`` ("old"), with the real tools."""

    def __init__(self, tools: list[ToolDefinition], executor: CompositeToolExecutor, session: Any, api: Any) -> None:
        self.tools, self.executor, self.session, self._api = tools, executor, session, api
        self.commit_seconds = 0.3

    @property
    def runs(self) -> int:
        """How many commands were started."""
        return sum(len(container.launched) for container in self._api.containers.values())

    async def before(self, call: Call) -> None:
        """What the interrupted attempt did: *call*, whose answer the turn never got."""
        name, arguments = call
        result = await self.executor.execute_tool(ToolCall(id=uuid.uuid4().hex, name=name, arguments=dict(arguments)))
        assert not result.is_error, result.content

    async def loop(self, interrupted: list[Call], *rounds: list[Call], **kwargs: Any) -> list[ChatMessage]:
        """The resumed turn; the answers of ``sandbox_run_command``, in order."""
        messages = _resumed(*interrupted)
        await run_agent_loop(
            llm=_Rounds(*rounds),
            messages=messages,
            tools=self.tools,
            executor=self.executor,
            max_iterations=6,
            **kwargs,
        )
        return [m for m in messages if m.role == "tool" and m.name == "sandbox_run_command"]


@pytest.fixture
async def turn(api: Any, monkeypatch: pytest.MonkeyPatch) -> Turn:
    from app.core.config import settings

    monkeypatch.setattr(settings, "disable_code_interpreter", False)
    monkeypatch.setattr(settings, "code_interpreter_workspace_enabled", True)
    monkeypatch.setattr(settings, "code_interpreter_command_allow_argv", True)
    monkeypatch.setattr(commands, "_default_api", lambda _user_id: api)
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    memory = MemoryWorkspaceStore()
    monkeypatch.setattr(session_module, "default_store", lambda: memory)

    composite = CompositeToolExecutor()
    composite.set_file_context(FileContext())
    definitions, executor = build_code_interpreter_tool(user_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4()))
    composite.add_tools(definitions, executor)
    session = executor.session  # type: ignore[attr-defined]

    async def commit(from_checkout: str = "", **_: Any) -> str:
        """The commit tool with GitHub left out: it moves the checkout record once its calls ended."""
        sink = current_workspace()
        record, _changes = await sink.checkout_changes(from_checkout, None)
        await asyncio.sleep(current.commit_seconds)
        await sink.advance_checkout(record, commit="c" * 40, ref="b", written={}, removed=[])
        return "committed"

    commits = CallableToolExecutor()
    commits.register("create_github_commit", commit)
    registered = contents.register({}, CallableToolExecutor(), lambda *_a, **_k: None)
    commit_definition = next(d for d in registered if d.name == "create_github_commit")
    composite.add_tools([commit_definition], commits)
    current = Turn([*definitions, commit_definition], composite, session, api)

    checks = f"[check.quick]\nargv = {json.dumps(['python', '-c', READS])}\n"
    files = [("a.py", b"old\n"), (".xtm-one/checks.toml", checks.encode())]
    await session.put_tree(files, under="co")
    record = build_record(
        provider="github", repository="o/r", ref="b", commit="a" * 40, path="co", sub_paths=(), files=files
    )
    await write_record(session, record, operation="put")
    return current


def _round(check: Call, other: Call, check_first: bool) -> list[Call]:
    return [check, other] if check_first else [other, check]


@both_orders
@pytest.mark.parametrize("check", [CHECK, FREE])
async def test_a_check_repeated_beside_an_edit_runs_on_the_edited_files(
    turn: Turn, check: Call, check_first: bool
) -> None:
    await turn.before(check)
    [answer] = await turn.loop([check], _round(check, EDIT, check_first))
    assert answer.not_run is None and "read edited" in answer.content, answer.content
    assert turn.runs == 2


@both_orders
@pytest.mark.parametrize("check", [CHECK, FREE])
@pytest.mark.parametrize("other", [REFUSED, READ])
async def test_a_round_that_changes_no_file_is_answered_with_the_saved_result(
    turn: Turn, check: Call, other: Call, check_first: bool
) -> None:
    """A refused edit left the files as they were: a free command, which may have effects, never runs twice."""
    await turn.before(check)
    [answer] = await turn.loop([check], _round(check, other, check_first))
    assert answer.not_run == "in_flight_landed" and "read old" in answer.content, answer.content
    assert not answer.is_error
    assert turn.runs == 1


async def test_a_check_repeated_alone_is_answered_with_the_saved_result(turn: Turn) -> None:
    await turn.before(CHECK)
    [answer] = await turn.loop([CHECK], [CHECK])
    assert answer.not_run == "in_flight_landed" and "read old" in answer.content
    assert turn.runs == 1


@both_orders
@pytest.mark.parametrize("edited_after_the_run", [True, False])
async def test_an_interrupted_edit_that_landed_is_compared_too(
    turn: Turn, edited_after_the_run: bool, check_first: bool
) -> None:
    """The edit is answered without running, so the round writes nothing: the files as they are decide."""
    for call in [CHECK, EDIT] if edited_after_the_run else [EDIT, CHECK]:
        await turn.before(call)
    [answer] = await turn.loop([EDIT, CHECK], _round(CHECK, EDIT, check_first))
    assert "read edited" in answer.content
    assert answer.not_run == (None if edited_after_the_run else "in_flight_landed")
    assert turn.runs == (2 if edited_after_the_run else 1)


@both_orders
async def test_a_check_repeated_beside_a_commit_reads_the_moved_record(turn: Turn, check_first: bool) -> None:
    await turn.before(CHECK)
    [answer] = await turn.loop([CHECK], _round(CHECK, COMMIT, check_first))
    assert answer.not_run is None and "record 1" in answer.content, answer.content
    assert turn.runs == 2


async def test_a_write_past_the_bound_of_the_wait_never_vouches_for_the_saved_result(
    turn: Turn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files match, but the commit has not ended: a check runs, a free command is held back once."""
    monkeypatch.setattr(tools_module, "SETTLE_TIMEOUT_SECONDS", 0.05)
    turn.commit_seconds = 1.0
    await turn.before(CHECK)
    await turn.before(FREE)
    done: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        if event.get("status") == "tool_done" and event.get("tool") == "sandbox_run_command":
            done.append(event)

    [check, free] = await turn.loop([CHECK, FREE], [CHECK, FREE, COMMIT], on_event=on_event)
    assert check.not_run is None and "read old" in check.content, check.content
    assert free.not_run == "in_flight_repeat" and "Not run" in free.content
    # Held back at dispatch, it is reported as the refusal it is, as when the guard answers it before the round.
    assert free.is_error and not check.is_error
    assert {"Not run" in e["tool_output_full"]: e["success"] for e in done} == {True: False, False: True}
    assert turn.runs == 3


@both_orders
async def test_the_guard_reads_the_declaration_never_the_tools_name(check_first: bool) -> None:
    """Any tool declared ``recheck_after_write`` is probed beside its round; one that is not, before it."""
    for rechecks in (True, False):
        state: dict[str, Any] = {"value": "old", "writing": 0}
        ran: list[str] = []

        async def probe(_arguments: Any, state: dict[str, Any] = state) -> str | bool:
            await asyncio.sleep(0.01)
            while state["writing"]:
                await asyncio.sleep(0.01)
            return "seen old" if state["value"] == "old" else False

        class _Executor:
            async def execute_tool(
                self, call: ToolCall, state: dict[str, Any] = state, ran: list[str] = ran
            ) -> ToolResult:
                ran.append(call.name)
                if call.name == "change_it":
                    state["writing"] += 1
                    await asyncio.sleep(0.05)
                    state["value"], state["writing"] = "new", 0
                return ToolResult(tool_call_id=call.id, content=str(state["value"]))

        tools = [
            ToolDefinition(name="change_it", description="w"),
            ToolDefinition(name="verify_it", description="c", landed_probe=probe, recheck_after_write=rechecks),
        ]
        verify: Call = ("verify_it", {})
        change: Call = ("change_it", {})
        messages = _resumed(verify)
        await run_agent_loop(
            llm=_Rounds(_round(verify, change, check_first)),
            messages=messages,
            tools=tools,
            executor=_Executor(),
            max_iterations=4,
        )
        answer = next(m for m in messages if m.role == "tool" and m.name == "verify_it")
        assert answer.not_run == (None if rechecks else "in_flight_landed")
        assert ("verify_it" in ran) is rechecks


def _gate(*names: str) -> Any:
    def gate(call: ToolCall) -> None:
        if call.name in names:
            raise HumanInputRequestedError(question="?", tool_call_id=call.id, conversation=[])

    return gate


@pytest.mark.parametrize("gated", [("sandbox_edit_file",), ("sandbox_edit_file", "sandbox_run_command")])
@pytest.mark.parametrize(("other", "runs"), [(EDIT, 2), (REFUSED, 1)])
async def test_an_approved_round_compares_the_files_after_its_edit(
    turn: Turn, gated: tuple[str, ...], other: Call, runs: int
) -> None:
    """The person approves within the turn: the approved edit runs first, and a free command never repeats unseen."""
    await turn.before(FREE)
    turn.executor.set_approval_gate(_gate(*gated))
    asked: list[str] = []

    async def approve(proposals: list[dict[str, Any]]) -> dict[str, Any]:
        asked.extend(p["tool_name"] for p in proposals)
        return {p["tool_call_id"]: {"decision": "approve"} for p in proposals}

    [answer] = await turn.loop([FREE], [other, FREE], request_approval=approve)
    assert sorted(asked) == sorted(gated)
    assert ("read edited" if other is EDIT else "read old") in answer.content, answer.content
    assert turn.runs == runs


async def test_a_repeat_the_person_rejected_is_still_guarded_when_it_comes_again(turn: Turn) -> None:
    """Rejected, it was neither run nor answered: the free command sent once more never runs a second time unseen."""
    await turn.before(FREE)
    turn.executor.set_approval_gate(_gate("sandbox_run_command"))

    async def reject(proposals: list[dict[str, Any]]) -> dict[str, Any]:
        return {p["tool_call_id"]: {"decision": "reject"} for p in proposals}

    [rejected, again] = await turn.loop([FREE], [READ, FREE], [FREE], request_approval=reject)
    assert "was not executed" in rejected.content
    assert again.not_run == "in_flight_landed" and "read old" in again.content, again.content
    assert turn.runs == 1


async def test_a_round_that_stops_for_an_approval_answers_the_check_before_it(turn: Turn) -> None:
    """What the person approves later runs outside the loop, where no guard is: the free command is answered now."""
    await turn.before(FREE)
    turn.executor.set_approval_gate(_gate("sandbox_edit_file", "sandbox_run_command"))
    with pytest.raises(HumanInputRequestedError) as stopped:
        await turn.loop([FREE], [EDIT, FREE])
    assert [p["tool_name"] for p in stopped.value.proposals or []] == ["sandbox_edit_file"]
    answer = stopped.value.conversation[-1]
    assert answer.name == "sandbox_run_command" and answer.not_run == "in_flight_landed"
    assert answer.content.endswith("once one of them changed what this call reads, make it again.")
    assert turn.runs == 1


def test_a_probe_that_waits_for_its_round_has_the_time_to() -> None:
    assert RECHECK_PROBE_TIMEOUT > session_module.SETTLE_TIMEOUT_SECONDS
