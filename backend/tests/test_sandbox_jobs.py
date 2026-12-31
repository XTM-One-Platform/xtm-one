"""Sandbox commands as durable jobs: a worker killed mid-command, the turn resumed on another worker (#11484).

The fake container and the ``api`` fixture are those of ``test_sandbox_run_command.py``: the command runs as a
real detached process, so a "worker" that stops waiting leaves it running exactly as a rollout does. A resumed
worker is a new :class:`WorkspaceSession` on the same store and scope, with nothing in memory.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import pytest

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.services.sandbox_workspace import commands, jobs
from app.services.sandbox_workspace.manifest import Limits
from app.services.sandbox_workspace.session import WorkspaceSession
from app.services.sandbox_workspace.store import MemoryWorkspaceStore, WorkspaceScope
from app.services.turn_checkpoint import ResumedWork, in_flight_calls, resume_note
from app.tools.agent_loop import run_agent_loop
from app.tools.base import ToolCall, ToolDefinition, ToolResult
from tests import test_sandbox_run_command as run_command_tests
from tests.test_turn_resume_in_flight_repeat import _round

_resolve = run_command_tests._resolve
#: The fake OpenSandbox API of the run-command tests: a real detached process per command.
api = run_command_tests.api

_LIMITS = Limits(quota_bytes=8 * 1024 * 1024, max_files=200)


def _worker(scope: WorkspaceScope, store: MemoryWorkspaceStore) -> WorkspaceSession:
    """One worker's session on the run's workspace: a resumed worker opens a new one on the same store."""
    return WorkspaceSession(scope, store=store, limits=_LIMITS)


def _scope() -> WorkspaceScope:
    return WorkspaceScope(user_id=uuid.UUID(int=7), conversation_id=uuid.uuid4())


async def _call(workspace: WorkspaceSession, arguments: dict, sandbox_api, **kwargs) -> commands.CommandOutcome:
    """What ``sandbox_run_command`` does for a check call: resolve, then run under the call's job."""
    command = await _resolve(workspace, check=arguments["check"], env=arguments.get("env"))
    with jobs.bound(arguments):
        return await commands.run_with_fallback(command, workspace=workspace, sandbox_api=sandbox_api, **kwargs)


def test_the_job_key_is_the_defining_arguments_only():
    base = {"checkout": "co", "check": "unit", "args": ["tests/a.py"]}
    key = jobs.job_key(base)
    assert key and len(key) == 32
    # How to wait is not part of the job; what runs is.
    assert jobs.job_key({**base, "background": True}) == key
    assert jobs.job_key({**base, "args": ["tests/b.py"]}) != key
    assert jobs.job_key({**base, "affected": True}) != key
    assert jobs.job_key({**base, "args": None, "cwd": ""}) == jobs.job_key(
        {"checkout": "co", "check": "unit", "args": []}
    )
    # What the command runs with is part of it (#7390), in any order; a call without env keeps its key.
    sized = jobs.job_key({**base, "env": {"SIZE": "1", "MODE": "x"}})
    assert sized not in (None, key) and sized == jobs.job_key({**base, "env": {"MODE": "x", "SIZE": 1}})
    assert jobs.job_key({**base, "env": {"SIZE": "2", "MODE": "x"}}) != sized
    assert jobs.job_key({**base, "env": {}}) == jobs.job_key({**base, "env": None}) == key
    # A call whose env is refused starts nothing.
    assert jobs.job_key({**base, "env": {"not a name": "1"}}) is None
    # A poll, a lab run or a listing starts no job of its own.
    assert jobs.job_key({**base, "run_id": "abc"}) is None
    assert jobs.job_key({**base, "service_id": "lab"}) is None
    assert jobs.job_key({"checkout": "co"}) is None
    assert jobs.job_key(None) is None


async def test_a_worker_killed_mid_command_resumes_on_the_same_job_with_one_execution(api, monkeypatch):
    """Cut while the check runs, the repeat reattaches to its run; a repeat after its end reads the saved result."""
    scope, store = _scope(), MemoryWorkspaceStore()
    first_worker = _worker(scope, store)
    script = "import time; time.sleep(1); open('built.txt', 'w').write('x'); print('job-done')"
    await first_worker.put_tree(
        [("co/.xtm-one/checks.toml", f'[check.slow]\nargv = ["python", "-c", {json.dumps(script)}]\n'.encode())]
    )
    arguments = {"checkout": "co", "check": "slow", "args": None, "argv": None, "cwd": "", "affected": False}

    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    cut = await _call(first_worker, arguments, api)
    # The worker is stopped here: the call's answer (and its run_id) never reaches the turn.
    assert cut.running and cut.run_id
    (container,) = api.containers.values()
    assert len(container.launched) == 1

    # The resumed turn, on another worker: the job is recorded, the run still held, so the repeat runs (reattaches).
    resumed = _worker(scope, store)
    job = jobs.job_of(await resumed.latest_kernel_state(), jobs.job_key(arguments))
    assert job is not None and job["run_id"] == cut.run_id and job["check"] == "slow"
    assert await jobs.landed(resumed, arguments) is False

    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    repeat = await _call(resumed, arguments, api)
    assert repeat.exit_code == 0 and repeat.run_id == cut.run_id and "job-done" in repeat.text, repeat.text
    assert len(container.launched) == 1, "the check ran once"
    assert "co/built.txt" in await resumed.entries(refresh=True)

    # Cut again after the end (the answer lost a second time): the next repeat is answered from the saved result.
    again = _worker(scope, store)
    landed = await jobs.landed(again, arguments)
    assert (
        isinstance(landed, str) and f"run {cut.run_id}" in landed and "exit code 0" in landed and "job-done" in landed
    )
    assert len(container.launched) == 1


async def test_a_run_that_ended_while_no_worker_waited_is_collected_once_by_the_repeat(api, monkeypatch):
    """The process exits while the turn is cut: the repeat collects that run, never a second execution."""
    scope, store = _scope(), MemoryWorkspaceStore()
    first_worker = _worker(scope, store)
    script = "import time; time.sleep(0.4); print('ended-alone')"
    await first_worker.put_tree(
        [("co/.xtm-one/checks.toml", f'[check.slow]\nargv = ["python", "-c", {json.dumps(script)}]\n'.encode())]
    )
    arguments = {"checkout": "co", "check": "slow"}
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.1)
    cut = await _call(first_worker, arguments, api)
    assert cut.running and cut.run_id
    await asyncio.sleep(1.2)  # the command ends with nobody waiting

    resumed = _worker(scope, store)
    # Ended but not collected: still held, so the repeat runs and collects it.
    assert await jobs.landed(resumed, arguments) is False
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    repeat = await _call(resumed, arguments, api)
    assert repeat.exit_code == 0 and repeat.run_id == cut.run_id and "ended-alone" in repeat.text, repeat.text
    (container,) = api.containers.values()
    assert len(container.launched) == 1


_SIZED = "import os; print('size=' + os.environ.get('SIZE', 'none'))"


async def test_a_repeat_after_a_resume_gets_the_saved_result_of_its_own_env(api, monkeypatch):
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    await workspace.put_tree([_checks(_SIZED)])
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    calls = {
        "size=small": {**QUICK, "env": {"SIZE": "small"}},
        "size=large": {**QUICK, "env": {"SIZE": "large"}},
        "size=none": QUICK,
    }
    for shown, arguments in calls.items():
        assert shown in (await _call(workspace, arguments, api)).text
    resumed = _worker(scope, store)
    for shown, arguments in calls.items():
        landed = await jobs.landed(resumed, arguments)
        assert isinstance(landed, str) and shown in landed, landed
        assert not any(other in landed for other in calls if other != shown)
    assert await jobs.landed(resumed, {**QUICK, "env": {"SIZE": "huge"}}) is False, "never run with that env"
    assert "small" not in json.dumps((await resumed.latest_kernel_state())[jobs.JOBS])
    assert _launched(api) == 3


async def _recorded_before_env_was_keyed(workspace: WorkspaceSession, arguments: dict) -> None:
    """Store the job of *arguments* as the build before did: under the key without env, with no mark."""
    without = {key: value for key, value in arguments.items() if key != "env"}

    def change(state: dict) -> dict:
        kept = dict(state[jobs.JOBS])
        job = dict(kept.pop(jobs.job_key(arguments)))
        job.pop(jobs.ENV_KEYED)
        kept[jobs.job_key(without)] = job
        return {**state, jobs.JOBS: kept}

    await workspace.update_kernel_state(change)


async def test_a_saved_job_whose_env_was_not_recorded_is_not_given_to_a_call_with_env(api, monkeypatch):
    """Recorded before a deployment: a check runs again, a free command is held back once, a call without env collects it."""
    for arguments, verdict in ((QUICK, False), (FREE, None)):
        workspace = await _ended(api, monkeypatch, arguments=arguments)
        with_env = {**arguments, "env": {"SIZE": "small"}}
        assert await jobs.landed(workspace, with_env) is False, "no such job: the repeat runs"
        await _recorded_before_env_was_keyed(workspace, arguments)
        assert await jobs.landed(workspace, with_env) is verdict
        assert isinstance(await jobs.landed(workspace, arguments), str)


async def test_a_held_job_recorded_before_env_was_keyed_is_collected_by_its_repeat(api, monkeypatch):
    workspace = _worker(_scope(), MemoryWorkspaceStore())
    await workspace.put_tree([_checks(f"import time; time.sleep(1); {_SIZED}")])
    arguments = {**QUICK, "env": {"SIZE": "small"}}
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    cut = await _call(workspace, arguments, api)
    assert cut.running
    await _recorded_before_env_was_keyed(workspace, arguments)
    assert await jobs.landed(workspace, arguments) is False
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    repeat = await _call(workspace, arguments, api)
    assert repeat.run_id == cut.run_id and "size=small" in repeat.text, repeat.text
    assert _launched(api) == 1


async def test_the_result_is_saved_before_the_held_run_is_cleared(api, monkeypatch):
    """A worker lost between the clear and the save left no record and no result: the save now comes first."""
    workspace = _worker(_scope(), MemoryWorkspaceStore())
    await workspace.put_tree([("co/.xtm-one/checks.toml", b'[check.quick]\nargv = ["python", "-c", "print(1)"]\n')])
    order: list[str] = []
    save, remember = commands._save_run, commands._remember_run

    async def saving(*a, **k):
        order.append("save")
        return await save(*a, **k)

    async def remembering(ws, image, run):
        order.append("clear" if run is None else "hold")
        return await remember(ws, image, run)

    monkeypatch.setattr(commands, "_save_run", saving)
    monkeypatch.setattr(commands, "_remember_run", remembering)
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    done = await _call(workspace, {"checkout": "co", "check": "quick"}, api)
    assert done.exit_code == 0, done.text
    assert order == ["hold", "save", "clear"], order


async def test_a_saved_result_older_than_an_edit_of_the_checkout_lets_the_repeat_run(api, monkeypatch):
    """A resumed attempt edited the tree after the run ended: the repeat runs on the new tree, never the stale result (#11764)."""
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    await workspace.put_tree([("co/.xtm-one/checks.toml", b'[check.quick]\nargv = ["python", "-c", "print(1)"]\n')])
    arguments = {"checkout": "co", "check": "quick"}
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    done = await _call(workspace, arguments, api)
    assert done.exit_code == 0, done.text

    resumed = _worker(scope, store)
    assert isinstance(await jobs.landed(resumed, arguments), str), "unchanged tree: the saved result answers"
    # A file outside the checkout changes nothing.
    await resumed.put_bytes("other/notes.txt", b"x", mtime=time.time() + 60)
    assert isinstance(await jobs.landed(resumed, arguments), str)
    # An edit of the checkout after the run ended: the repeat runs.
    await resumed.put_bytes("co/app.py", b"print(2)\n", mtime=time.time() + 60)
    assert await jobs.landed(_worker(scope, store), arguments) is False


QUICK = {"checkout": "co", "check": "quick"}
FREE = {"checkout": "co", "argv": ["python", "-c", "print(1)"]}
#: A check that rewrites a file of the checkout and adds one, as a formatter or a generator does.
_REWRITES = "open('a.py', 'w').write('formatted'); open('made.txt', 'w').write('x'); print('rewrote')"


def _checks(script: str, name: str = "quick") -> tuple[str, bytes]:
    return "co/.xtm-one/checks.toml", f'[check.{name}]\nargv = ["python", "-c", {json.dumps(script)}]\n'.encode()


def _launched(api) -> int:
    return sum(len(container.launched) for container in api.containers.values())


async def _ended(api, monkeypatch, script: str = "print(1)", arguments: dict = QUICK) -> WorkspaceSession:
    """A resumed worker's session after a check of an unchanged checkout ended: its saved result answers a repeat."""
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    old = time.time() - 3600
    await workspace.put_tree([_checks(script)])
    await workspace.put_bytes("co/a.py", b"a\n", mtime=old)
    await workspace.put_bytes("co/b.py", b"b\n", mtime=old)
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    if arguments.get("argv"):
        command = await _resolve(workspace, argv=arguments["argv"], allow_argv=True)
        with jobs.bound(arguments):
            done = await commands.run_with_fallback(command, workspace=workspace, sandbox_api=api)
    else:
        done = await _call(workspace, arguments, api)
    assert done.exit_code == 0, done.text
    resumed = _worker(scope, store)
    assert isinstance(await jobs.landed(resumed, arguments), str), "unchanged files: the saved result answers"
    return resumed


async def test_a_deleted_or_moved_file_lets_the_repeat_run(api, monkeypatch):
    """Neither leaves a newer date behind: the content of the checkout is compared, not its dates (#6767)."""
    workspace = await _ended(api, monkeypatch)
    entry, data = await workspace.get_bytes("co/a.py")
    await workspace.remove(["co/a.py"])
    assert await jobs.landed(workspace, QUICK) is False, "deleted"
    await workspace.put_bytes("co/moved.py", data, mtime=entry.mtime)
    assert await jobs.landed(workspace, QUICK) is False, "moved with its date"
    # The files are those of the run again, whatever their dates: its result answers.
    await workspace.remove(["co/moved.py"])
    await workspace.put_bytes("co/a.py", data, mtime=time.time() + 60)
    assert isinstance(await jobs.landed(workspace, QUICK), str)


async def test_an_edit_made_while_the_check_ran_lets_the_repeat_run(api, monkeypatch):
    """The run is collected by a poll after the edit: its end is newer than the edit, its tree is not."""
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    await workspace.put_tree([_checks("import time; time.sleep(1.5); print('done')")])
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    cut = await _call(workspace, QUICK, api)
    assert cut.running
    resumed = _worker(scope, store)
    await resumed.put_bytes("co/a.py", b"edited\n", mtime=time.time())
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    polled = await commands.poll_run(cut.run_id, workspace=resumed, sandbox_api=api)
    assert polled.exit_code == 0, polled.text
    assert await jobs.landed(resumed, QUICK) is False


async def test_a_check_that_rewrites_files_is_not_run_twice_after_a_resume(api, monkeypatch):
    """Its own outputs are part of the tree its result is for; an edit after them is not."""
    workspace = await _ended(api, monkeypatch, _REWRITES)
    assert (await workspace.get_bytes("co/a.py"))[1] == b"formatted"
    assert _launched(api) == 1
    await workspace.put_bytes("co/made.txt", b"edited", mtime=0.0)
    assert await jobs.landed(workspace, QUICK) is False


async def test_a_worker_lost_after_saving_the_files_of_a_check_still_gets_one_execution(api, monkeypatch):
    """The files were saved, the result was not: the held run's own outputs are not an edit, the repeat collects it."""
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    await workspace.put_tree([_checks(_REWRITES), ("co/a.py", b"a\n")])
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)

    async def worker_lost(*_a, **_k):
        raise asyncio.CancelledError

    with monkeypatch.context() as cut:
        cut.setattr(commands, "_save_run", worker_lost)
        with pytest.raises(asyncio.CancelledError):
            await _call(workspace, QUICK, api)
    resumed = _worker(scope, store)
    assert (await resumed.get_bytes("co/a.py"))[1] == b"formatted"
    repeat = await _call(resumed, QUICK, api)
    assert repeat.exit_code == 0 and "rewrote" in repeat.text, repeat.text
    assert _launched(api) == 1


async def test_a_file_deleted_while_the_run_is_held_starts_the_check_again(api, monkeypatch):
    scope, store = _scope(), MemoryWorkspaceStore()
    workspace = _worker(scope, store)
    script = "import os, time; time.sleep(1); print('a is there' if os.path.exists('a.py') else 'a is gone')"
    await workspace.put_tree([_checks(script), ("co/a.py", b"a\n")])
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    cut = await _call(workspace, QUICK, api)
    assert cut.running
    resumed = _worker(scope, store)
    await resumed.remove(["co/a.py"])
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 30.0)
    repeat = await _call(resumed, QUICK, api)
    assert repeat.run_id != cut.run_id and "a is gone" in repeat.text, repeat.text
    assert _launched(api) == 2


async def _drop_saved_tree(workspace: WorkspaceSession, arguments: dict) -> None:
    """Rewrite the run's record as one saved before trees were recorded."""
    job = jobs.job_of(await workspace.latest_kernel_state(), jobs.job_key(arguments))
    path = f".xtm/runs/{job['run_id']}/run.json"
    meta = json.loads((await workspace.get_bytes(path))[1])
    meta.pop("tree")
    await workspace.put_bytes(path, json.dumps(meta).encode(), mtime=time.time())


async def test_a_result_whose_files_cannot_be_compared_is_never_given_as_this_trees(api, monkeypatch):
    """A check runs again; a free command may have effects, so its repeat is held back once, not run unseen."""
    for arguments, verdict in ((QUICK, False), (FREE, None)):
        workspace = await _ended(api, monkeypatch, arguments=arguments)
        entries = workspace.entries

        async def unreadable(**_kwargs):
            raise RuntimeError("storage")

        with monkeypatch.context() as broken:
            broken.setattr(workspace, "entries", unreadable)
            assert await jobs.landed(workspace, arguments) is verdict
        assert workspace.entries == entries
        await _drop_saved_tree(workspace, arguments)
        assert await jobs.landed(workspace, arguments) is verdict


async def test_a_held_run_whose_files_cannot_be_compared(api, monkeypatch):
    """Held by its container with no tree recorded: a check starts anew, a free command is waited for and says so."""
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    script = "import time; time.sleep(1); print('done')"
    for free in (False, True):
        workspace = _worker(_scope(), MemoryWorkspaceStore())
        await workspace.put_tree([_checks(script)])
        asked = {"argv": ["python", "-c", script], "allow_argv": True} if free else {"check": "quick"}
        command = await _resolve(workspace, **asked)
        before = _launched(api)
        cut = await commands.run_command(command, workspace=workspace, sandbox_api=api)
        assert cut.running, cut.text

        def drop(state: dict) -> dict:
            for held in state["commands"].values():
                held["run"].pop("tree")
            return state

        await workspace.update_kernel_state(drop)
        with monkeypatch.context() as longer:
            longer.setattr(commands, "wait_budget", lambda *_a: 30.0)
            repeat = await commands.run_command(command, workspace=workspace, sandbox_api=api)
        runners = "\n".join(container.runners() for container in api.containers.values())
        assert repeat.exit_code == 0, f"{repeat.text}\n{runners}"
        assert (repeat.run_id == cut.run_id) is free
        assert _launched(api) - before == (1 if free else 2)
        assert ("could not be compared" in repeat.text) is free


def test_the_digest_covers_the_checkout_alone():
    def tree(**changed: str) -> dict:
        files = {"co/.xtm-checkout": "r", "co/a.py": "1", "co/sub/.xtm-checkout": "r", "co/sub/b.py": "1", "x.py": "1"}
        files |= {".xtm/runs/r/run.json": "1"}
        return {path: SimpleNamespace(sha256=sha) for path, sha in {**files, **changed}.items()}

    digest = jobs.tree_digest(tree(), "co")
    assert jobs.tree_digest(tree(**{"co/a.py": "2"}), "co") != digest
    # Another checkout, nested or not, and the run records are not the checkout's files.
    for other in ("co/sub/b.py", "x.py", ".xtm/runs/r/run.json"):
        assert jobs.tree_digest(tree(**{other: "2"}), "co") == digest, other
    whole = jobs.tree_digest(tree(), "")
    assert jobs.tree_digest(tree(**{"x.py": "2"}), "") != whole
    assert jobs.tree_digest(tree(**{".xtm/runs/r/run.json": "2"}), "") == whole


@pytest.mark.parametrize("edits", [False, True])
async def test_the_loop_runs_a_check_again_when_the_turn_changed_the_files_after_the_resume(api, monkeypatch, edits):
    """Through the loop with the real probe: unchanged files are answered from the saved result, edited ones run."""
    workspace = await _ended(api, monkeypatch)
    ran: list[str] = []
    steps = [("edit", {}), ("run_check", QUICK)] if edits else [("run_check", QUICK)]

    class _Executor:
        async def execute_tool(self, call):
            ran.append(call.name)
            if call.name == "edit":
                await workspace.put_bytes("co/a.py", b"edited\n", mtime=time.time())
            return ToolResult(tool_call_id=call.id, content="ok")

    class _Model(BaseLLMProvider):
        """Takes *steps* (the edit first, then the interrupted check again), then ends."""

        provider_name = "scripted"
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls > len(steps):
                return ChatResponse(content="done", model="m")
            name, arguments = steps[self.calls - 1]
            call = ToolCall(id=f"c{self.calls}", name=name, arguments=dict(arguments))
            return ChatResponse(content="", model="m", tool_calls=[call])

        async def embed(self, texts, **kwargs):
            raise NotImplementedError

        async def list_models(self):
            return ["m"]

    async def probe(arguments):
        return await jobs.landed(workspace, arguments)

    tools = [
        ToolDefinition(name="edit", description="e"),
        ToolDefinition(name="run_check", description="c", landed_probe=probe, recheck_after_write=True),
    ]
    note = resume_note(ResumedWork(found=True, in_flight=in_flight_calls(_round("b", "run_check", None, **QUICK))))
    assert note is not None
    messages = [ChatMessage(role="system", content="s"), ChatMessage(role="user", content="go"), note]
    await run_agent_loop(llm=_Model(), messages=messages, tools=tools, executor=_Executor(), max_iterations=6)
    assert "holds for the files as they were at this resume" in note.content
    assert "do not create it again" not in note.content
    answer = next(m for m in messages if m.role == "tool" and m.name == "run_check")
    assert ran == (["edit", "run_check"] if edits else [])
    assert answer.not_run == (None if edits else "in_flight_landed")


async def test_no_job_or_a_lost_run_lets_the_repeat_run(api, monkeypatch):
    workspace = _worker(_scope(), MemoryWorkspaceStore())
    arguments = {"checkout": "co", "check": "slow"}
    assert await jobs.landed(workspace, arguments) is False
    assert await jobs.landed(workspace, {**arguments, "run_id": "x", "stop": True}) is None
    await workspace.put_tree(
        [("co/.xtm-one/checks.toml", b'[check.slow]\nargv = ["python", "-c", "import time; time.sleep(5)"]\n')]
    )
    monkeypatch.setattr(commands, "wait_budget", lambda *_a: 0.2)
    cut = await _call(workspace, arguments, api)
    assert cut.running
    for container in list(api.containers.values()):
        await container.kill()  # the container went with a restart: nothing saved
    await commands._remember_run(workspace, "python", None)
    assert await jobs.landed(workspace, arguments) is False


async def test_an_install_cut_by_a_worker_restart_is_answered_from_the_container_after_the_resume(api):
    """The installed tree is the container's: a resumed worker's install of unchanged lockfiles is a cache hit."""
    scope, store = _scope(), MemoryWorkspaceStore()
    first_worker = _worker(scope, store)
    script = "import pathlib; p = pathlib.Path('count'); p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))"
    toml = f'[check.install]\nargv = ["python", "-c", {json.dumps(script)}]\n'.encode()
    await first_worker.put_tree([("co/.xtm-one/checks.toml", toml), ("co/requirements.txt", b"a==1\n")])
    first = await _call(first_worker, {"checkout": "co", "check": "install"}, api)
    assert first.exit_code == 0 and "cached" not in first.text, first.text

    resumed = _worker(scope, store)
    second = await _call(resumed, {"checkout": "co", "check": "install"}, api)
    assert second.exit_code == 0 and "cached: the same lockfiles were installed by run " in second.text, second.text
    (container,) = api.containers.values()
    assert len(container.launched) == 1


def test_the_job_ledger_is_bounded():
    state: dict = {}

    class _Workspace:
        async def update_kernel_state(self, change):
            nonlocal state
            state = change(state) or state

    async def fill():
        for i in range(jobs.MAX_JOBS + 5):
            with jobs.bound({"checkout": "co", "check": f"c{i}"}):
                await jobs.record(_Workspace(), f"r{i}", f"c{i}")

    asyncio.run(fill())
    assert len(state[jobs.JOBS]) == jobs.MAX_JOBS


async def test_an_install_run_first_is_not_recorded_as_the_job_of_the_check():
    state: dict = {}

    class _Workspace:
        async def update_kernel_state(self, change):
            nonlocal state
            state = change(state) or state

    with jobs.bound({"checkout": "co", "check": "unit"}):
        await jobs.record(_Workspace(), "install-run", "install")
        assert jobs.JOBS not in state
        await jobs.record(_Workspace(), "unit-run", "unit")
    assert jobs.job_of(state, jobs.job_key({"checkout": "co", "check": "unit"}))["run_id"] == "unit-run"
    # Outside a bound call nothing is recorded.
    await jobs.record(_Workspace(), "other", "unit")
    assert len(state[jobs.JOBS]) == 1


def test_saving_a_run_drops_the_oldest_run_directories_beyond_the_kept_count():
    """Saved results never fill the file limit: the oldest run directories go, prepush records stay."""
    entries = {}
    for i in range(5):
        for name in ("run.json", "stdout.txt", "stderr.txt"):
            entries[f".xtm/runs/r{i}/{name}"] = SimpleNamespace(mtime=float(i))
    entries[".xtm/runs/prepush/co.json"] = SimpleNamespace(mtime=0.0)
    entries["co/app.py"] = SimpleNamespace(mtime=0.0)

    stale = commands._stale_run_files(entries, ".xtm/runs/new", keep=3)
    # The new run plus the 2 newest kept (r4, r3); r0..r2 dropped whole.
    assert sorted({p.split("/")[2] for p in stale}) == ["r0", "r1", "r2"]
    assert len(stale) == 9
    assert ".xtm/runs/prepush/co.json" not in stale and "co/app.py" not in stale
    # Under the kept count nothing goes; the run being saved is never counted twice.
    assert commands._stale_run_files(entries, ".xtm/runs/r4", keep=10) == []


async def test_the_tool_binds_the_env_of_its_call_to_the_job(monkeypatch):
    """The key the tool records under is the one the probe of a repeat reads: the call's own arguments, env included."""
    from app.services.builtin_tools.sandbox_workspace import commands as tool_commands
    from tests.test_sandbox_workspace_tools import _call as call_tool
    from tests.test_sandbox_workspace_tools import _composite

    monkeypatch.setattr("app.services.builtin_tools.sandbox_workspace.commands_offered", lambda: True)
    store = MemoryWorkspaceStore()
    monkeypatch.setattr("app.services.sandbox_workspace.session.default_store", lambda: store)
    seen: list[tuple[str, str] | None] = []

    async def run(*_a, **_k):
        seen.append(jobs.current())
        return commands.CommandOutcome(text="quick: exit 0", exit_code=0)

    monkeypatch.setattr(tool_commands, "run_with_fallback", run)
    composite, executor = _composite(uuid.uuid4(), uuid.uuid4())
    path, checks = _checks(_SIZED)
    await executor.session.put_bytes(path, checks)
    calls = [{**QUICK, "env": {"SIZE": "small"}}, {**QUICK, "env": {"SIZE": "large"}}, QUICK]
    for arguments in calls:
        answer = await call_tool(composite, "sandbox_run_command", **arguments)
        assert not answer.is_error, answer.content
    assert [held[0] for held in seen if held] == [jobs.job_key(arguments) for arguments in calls]
    assert len(set(seen)) == 3


async def test_a_saved_run_leaves_at_most_the_kept_count_of_run_directories(monkeypatch):
    workspace = _worker(_scope(), MemoryWorkspaceStore())
    monkeypatch.setattr(commands, "MAX_KEPT_RUNS", 3)
    command = commands.ResolvedCommand(check="unit", argv=("true",), cwd="co", image="img", timeout=60)
    for i in range(5):
        saved = await commands._save_run(
            workspace,
            f".xtm/runs/r{i}",
            command=command,
            stdout="ok",
            stderr="",
            exit_code=0,
            timed_out=False,
            seconds=1.0,
            failure="",
            container="c",
        )
        assert saved
    runs = {p.split("/")[2] for p in await workspace.entries(refresh=True) if p.startswith(".xtm/runs/")}
    assert len(runs) == 3 and "r4" in runs, runs
