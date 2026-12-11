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

"""A repository's edit hooks (#4650): declaration, Claude Code discovery, matching and protocol."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.sandbox_workspace import commands, edit_hooks, hooks

ROOT = "/tmp/workspace"  # noqa: S108 - the container path the hooks see, never a host file
FLOW_SETTINGS = json.dumps(
    {
        "extraKnownMarketplaces": {"filigran": {"source": {"source": "github", "repo": "XTM-Flow/filigran-flow"}}},
        "enabledPlugins": {"flow@filigran": True},
    }
)
FLOW_MARKETPLACE = json.dumps(
    {
        "name": "filigran",
        "plugins": [{"name": "flow", "source": "./plugin"}, {"name": "far", "source": {"source": "url"}}],
    }
)
FLOW_HOOKS = json.dumps(
    {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [
                        {
                            "type": "command",
                            "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/guard_approval.py"',
                            "timeout": 10,
                        }
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "Write|Edit|MultiEdit",
                    "hooks": [
                        {
                            "type": "command",
                            "command": 'bash "${CLAUDE_PLUGIN_ROOT}/hooks/lint_artifact.sh"',
                            "timeout": 60,
                        }
                    ],
                }
            ],
        }
    }
)


def test_declared_hooks_are_read_with_their_bounds() -> None:
    specs, claude = hooks.load_declared(
        """
[hooks]
claude = false

[hook.guard]
event = "pre_edit"
argv = ["python3", "tools/guard.py"]
globs = ["docs/*.md"]
timeout = 9999
env = { MODE = "strict" }
"""
    )
    assert claude is False
    (guard,) = specs
    assert guard.event == hooks.PRE_EDIT
    assert guard.argv == ("python3", "tools/guard.py")
    assert guard.timeout == hooks.MAX_TIMEOUT
    assert guard.env == (("MODE", "strict"),)


@pytest.mark.parametrize(
    "body",
    [
        '[hook.x]\nevent = "on_save"\nargv = ["a"]',
        '[hook.x]\nevent = "pre_edit"\nargv = []',
        '[hook.x]\nevent = "pre_edit"\nargv = ["a"]\ncwd = "../out"',
        '[hook.x]\nevent = "pre_edit"\nargv = ["a"]\nmatcher = "("',
        '[hooks]\nclaude = "yes"',
    ],
)
def test_a_wrong_declaration_is_refused_with_its_reason(body: str) -> None:
    with pytest.raises(hooks.HookError):
        hooks.load_declared(body)


def test_claude_detection_is_on_by_default() -> None:
    assert hooks.load_declared("") == ([], True)


def test_only_enabled_local_plugins_are_read() -> None:
    assert hooks.plugin_roots(FLOW_SETTINGS, FLOW_MARKETPLACE) == ["plugin"]
    disabled = json.dumps({"enabledPlugins": {"flow@filigran": False}})
    assert hooks.plugin_roots(disabled, FLOW_MARKETPLACE) == []
    assert hooks.plugin_roots(None, FLOW_MARKETPLACE) == []


def test_the_flow_plugin_hooks_map_to_pre_and_post_edit() -> None:
    specs = hooks.claude_hooks(FLOW_SETTINGS, {"plugin": FLOW_HOOKS}, container_root=f"{ROOT}/flow")
    pre = hooks.matching(specs, event=hooks.PRE_EDIT, tool="sandbox_edit_file", path="docs/prd/x.md")
    post = hooks.matching(specs, event=hooks.POST_EDIT, tool="sandbox_write_file", path="docs/prd/x.md")
    assert [s.argv[-1] for s in pre] == ['python3 "${CLAUDE_PLUGIN_ROOT}/hooks/guard_approval.py"']
    assert [s.argv[-1] for s in post] == ['bash "${CLAUDE_PLUGIN_ROOT}/hooks/lint_artifact.sh"']
    assert dict(pre[0].env)["CLAUDE_PLUGIN_ROOT"] == f"{ROOT}/flow/plugin"
    assert dict(pre[0].env)["CLAUDE_PROJECT_DIR"] == f"{ROOT}/flow"
    assert pre[0].timeout == 10
    assert pre[0].source == "plugin/hooks/hooks.json"


def test_a_matcher_and_globs_select_the_hooks() -> None:
    specs, _ = hooks.load_declared('[hook.w]\nevent = "post_edit"\nargv = ["a"]\nmatcher = "Write"\nglobs = ["*.md"]')
    assert hooks.matching(specs, event=hooks.POST_EDIT, tool="sandbox_write_file", path="a.md")
    assert not hooks.matching(specs, event=hooks.POST_EDIT, tool="sandbox_edit_file", path="a.md")
    assert not hooks.matching(specs, event=hooks.POST_EDIT, tool="sandbox_write_file", path="a.py")


def test_the_hook_input_has_claude_code_shape() -> None:
    data = hooks.hook_input(
        event=hooks.PRE_EDIT,
        tool="sandbox_write_file",
        file_path=f"{ROOT}/a.md",
        tool_input={"content": "x"},
        cwd=ROOT,
    )
    assert data == {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": f"{ROOT}/a.md", "content": "x"},
        "cwd": ROOT,
    }


def test_a_deny_refuses_a_pre_edit_with_its_reason() -> None:
    out = json.dumps(
        {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "approval is human"}}
    )
    got = hooks.verdict(hooks.PRE_EDIT, exit_code=0, stdout=out, stderr="")
    assert got.refused and got.message == "approval is human"


def test_exit_2_refuses_a_pre_edit_and_hands_back_post_edit_findings() -> None:
    assert hooks.verdict(hooks.PRE_EDIT, exit_code=2, stdout="", stderr="no").refused
    post = hooks.verdict(hooks.POST_EDIT, exit_code=2, stdout="", stderr="E127 realign")
    assert not post.refused and post.findings == "E127 realign"


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"exit_code": 1, "stdout": "", "stderr": "boom"}, "exited 1"),
        ({"exit_code": None, "stdout": "", "stderr": "", "timed_out": True}, "timeout"),
        ({"exit_code": None, "stdout": "", "stderr": "", "error": "container gone"}, "container gone"),
    ],
)
def test_a_failing_hook_never_blocks(kwargs: dict[str, Any], why: str) -> None:
    got = hooks.verdict(hooks.PRE_EDIT, **kwargs)
    assert not got.refused and why in got.failed


def _claude(command: str) -> hooks.HookSpec:
    return hooks.HookSpec(name="h", event=hooks.POST_EDIT, argv=("sh", "-c", command))


@pytest.mark.parametrize(
    ("command", "program", "stack"),
    [
        ('bash "${CLAUDE_PLUGIN_ROOT}/hooks/lint_artifact.sh"', "bash", hooks.SHELL_STACK),
        ('python3 "${CLAUDE_PLUGIN_ROOT}/hooks/guard_approval.py"', "python3", "python"),
        ("/usr/bin/env python3.12 x.py", "python3.12", "python"),
        ("FOO=1 exec node lint.mjs", "node", "node"),
        ("uv run tools/lint.py", "uv", "python"),
        ("./scripts/check.sh", "check.sh", hooks.SHELL_STACK),
        ('"unbalanced', '"unbalanced', hooks.SHELL_STACK),
    ],
)
def test_the_program_of_a_hook_command_picks_its_stack(command: str, program: str, stack: str) -> None:
    spec = _claude(command)
    assert hooks.hook_program(spec) == program
    assert hooks.hook_stack(spec) == stack


def test_a_declared_argv_names_its_program() -> None:
    spec = hooks.HookSpec(name="d", event=hooks.PRE_EDIT, argv=("node", "guard.mjs"))
    assert hooks.hook_stack(spec) == "node"


TOOLCHAIN_IMAGES = frozenset({"python", "toolchain-python", "toolchain-node"})


def test_a_bash_hook_runs_on_an_image_carrying_bash() -> None:
    spec = _claude('bash "${CLAUDE_PLUGIN_ROOT}/hooks/lint_artifact.sh"')
    assert edit_hooks.hook_image(spec, TOOLCHAIN_IMAGES) == "toolchain-python"
    assert edit_hooks.hook_image(spec, frozenset({"python", "nodejs-dev"})) == "nodejs-dev"


def test_a_python_or_node_hook_runs_on_its_stack_image() -> None:
    assert edit_hooks.hook_image(_claude("python3 guard.py"), TOOLCHAIN_IMAGES) == "toolchain-python"
    assert edit_hooks.hook_image(_claude("node lint.mjs"), TOOLCHAIN_IMAGES) == "toolchain-node"


def test_a_declared_image_wins_and_no_match_falls_back_to_the_default() -> None:
    declared = hooks.HookSpec(name="d", event=hooks.PRE_EDIT, argv=("bash", "x.sh"), image="custom")
    assert edit_hooks.hook_image(declared, TOOLCHAIN_IMAGES) == "custom"
    assert edit_hooks.hook_image(_claude("bash x.sh"), frozenset({"python"})) == commands.DEFAULT_IMAGE_KEY


def test_the_hook_command_carries_the_chosen_image() -> None:
    spec = _claude("bash lint.sh")
    command = edit_hooks.hook_command(spec, "flow", "{}", max_timeout=60, known_images=TOOLCHAIN_IMAGES)
    assert command.image == "toolchain-python"
    assert command.argv[-3:] == ("sh", "-c", "bash lint.sh")


def test_a_silent_success_lets_the_edit_through() -> None:
    assert hooks.verdict(hooks.PRE_EDIT, exit_code=0, stdout="", stderr="") == hooks.Verdict()
    assert hooks.verdict(hooks.POST_EDIT, exit_code=0, stdout="", stderr="") == hooks.Verdict()
