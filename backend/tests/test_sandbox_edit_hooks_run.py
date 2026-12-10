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

"""The edit hooks run around a sandbox edit (#4650): which checkout, which hooks, what the edit gets back."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.sandbox_workspace import commands, edit_hooks, hooks
from app.services.sandbox_workspace.checkout import RECORD_NAME

IMAGES = frozenset({"python", "nodejs"})


class _Session:
    """The two reads :func:`edit_hooks.run_edit_hooks` makes, over an in-memory tree."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = dict(files)

    async def entries(self, *, refresh: bool = False) -> dict[str, Any]:
        return {path: object() for path in self.files}

    async def get_bytes(self, path: str) -> tuple[Any, bytes]:
        if path not in self.files:
            raise FileNotFoundError(path)
        return object(), self.files[path].encode("utf-8")


class _Runner:
    """A command runner that answers each hook from a table keyed by the hook's last argv item."""

    def __init__(self, session: _Session, answers: dict[str, tuple[int | None, str, str]]) -> None:
        self.session = session
        self.answers = answers
        self.commands: list[commands.ResolvedCommand] = []

    async def __call__(self, command: commands.ResolvedCommand, **_kwargs: Any) -> commands.CommandOutcome:
        self.commands.append(command)
        code, out, err = self.answers[command.argv[-1]]
        run_dir = f".xtm/runs/{len(self.commands)}"
        self.session.files[f"{run_dir}/stdout.txt"] = out
        self.session.files[f"{run_dir}/stderr.txt"] = err
        return commands.CommandOutcome(text="", exit_code=code, run_dir=run_dir)


CHECKS = """
[hook.guard]
event = "pre_edit"
argv = ["python3", "guard.py"]
globs = ["docs/*.md"]

[hook.lint]
event = "post_edit"
argv = ["lint"]
"""


def _tree(**extra: str) -> dict[str, str]:
    return {f"flow/{RECORD_NAME}": "{}", "flow/.xtm-one/checks.toml": CHECKS, "flow/docs/a.md": "x", **extra}


async def _run(
    session: _Session, runner: _Runner, event: str, path: str, tool: str = "sandbox_write_file"
) -> edit_hooks.HookReport:
    return await edit_hooks.run_edit_hooks(
        session,
        event=event,
        tool=tool,
        changes=[(path, {"content": "new"})],
        known_images=IMAGES,
        max_timeout=600,
        run=runner,
    )


@pytest.mark.asyncio
async def test_a_pre_edit_refusal_carries_its_reason() -> None:
    session = _Session(_tree())
    deny = json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "human only"}})
    runner = _Runner(session, {"guard.py": (0, deny, "")})
    report = await _run(session, runner, hooks.PRE_EDIT, "flow/docs/a.md")
    assert [r[2] for r in report.refusals] == ["human only"]
    assert "Nothing was written" in report.refusal_text()
    (command,) = runner.commands
    assert command.cwd == "flow"
    assert command.check == "hook:guard"
    sent = json.loads(dict(command.env)[edit_hooks.INPUT_VARIABLE])
    assert sent["tool_name"] == "Write"
    assert sent["tool_input"]["file_path"] == "/tmp/workspace/flow/docs/a.md"  # noqa: S108 - the container path
    assert sent["tool_input"]["content"] == "new"


@pytest.mark.asyncio
async def test_post_edit_findings_come_back_in_the_note() -> None:
    session = _Session(_tree())
    runner = _Runner(session, {"lint": (2, "", "E127 realign the index")})
    report = await _run(session, runner, hooks.POST_EDIT, "flow/docs/a.md")
    assert not report.refusals
    assert "E127 realign the index" in report.note()


@pytest.mark.asyncio
async def test_a_path_outside_the_globs_or_any_checkout_runs_nothing() -> None:
    session = _Session(_tree(**{"scratch.md": "x"}))
    runner = _Runner(session, {})
    assert (await _run(session, runner, hooks.PRE_EDIT, "flow/src/x.py")).ran == 0
    assert (await _run(session, runner, hooks.PRE_EDIT, "scratch.md")).ran == 0
    assert runner.commands == []


@pytest.mark.asyncio
async def test_a_failing_hook_lets_the_edit_go_on_and_says_so() -> None:
    session = _Session(_tree())
    runner = _Runner(session, {"guard.py": (1, "", "Traceback")})
    report = await _run(session, runner, hooks.PRE_EDIT, "flow/docs/a.md")
    assert not report.refusals
    assert "did not decide" in report.note()


@pytest.mark.asyncio
async def test_an_unconfigured_image_never_blocks() -> None:
    checks = '[hook.g]\nevent = "pre_edit"\nargv = ["g"]\nimage = "java"'
    session = _Session({f"r/{RECORD_NAME}": "{}", "r/.xtm-one/checks.toml": checks, "r/a.md": "x"})
    runner = _Runner(session, {})
    report = await _run(session, runner, hooks.PRE_EDIT, "r/a.md")
    assert not report.refusals and runner.commands == []
    assert "not configured" in report.note()


@pytest.mark.asyncio
async def test_the_flow_plugin_hooks_run_from_the_claude_files() -> None:
    plugin_hooks = json.dumps(
        {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "python3 guard_approval.py"}]}
                ]
            }
        }
    )
    files = {
        f"flow/{RECORD_NAME}": "{}",
        "flow/.claude/settings.json": json.dumps({"enabledPlugins": {"flow@filigran": True}}),
        "flow/.claude-plugin/marketplace.json": json.dumps(
            {"name": "filigran", "plugins": [{"name": "flow", "source": "./plugin"}]}
        ),
        "flow/plugin/hooks/hooks.json": plugin_hooks,
        "flow/docs/a.md": "x",
    }
    session = _Session(files)
    runner = _Runner(session, {"python3 guard_approval.py": (2, "", "approval is a human decision")})
    report = await _run(session, runner, hooks.PRE_EDIT, "flow/docs/a.md", tool="sandbox_edit_file")
    assert [r[2] for r in report.refusals] == ["approval is a human decision"]
    env = dict(runner.commands[0].env)
    assert env["CLAUDE_PLUGIN_ROOT"] == "/tmp/workspace/flow/plugin"  # noqa: S108 - the container path


@pytest.mark.asyncio
async def test_claude_detection_can_be_turned_off() -> None:
    files = {
        f"flow/{RECORD_NAME}": "{}",
        "flow/.xtm-one/checks.toml": "[hooks]\nclaude = false\n",
        "flow/.claude/settings.json": json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"command": "deny"}]}]}}),
        "flow/a.md": "x",
    }
    session = _Session(files)
    runner = _Runner(session, {})
    assert (await _run(session, runner, hooks.PRE_EDIT, "flow/a.md")).ran == 0


def test_a_large_input_leaves_the_file_text_out() -> None:
    data = {"tool_input": {"file_path": "/x", "content": "y" * (edit_hooks.MAX_INPUT_BYTES + 1)}}
    assert json.loads(edit_hooks.hook_input_text(data))["tool_input"] == {"file_path": "/x"}
