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

"""A repository's own edit hooks: what runs before and after a sandbox edit tool writes a file (#4650).

A checkout declares them in ``.xtm-one/checks.toml`` (``[hook.<name>]``: ``event``
``pre_edit`` or ``post_edit``, ``argv``, ``cwd``, ``image``, ``timeout``, ``globs``,
``matcher``, ``env``), and the Claude Code hooks it carries are read as a source too:
the ``hooks`` of ``.claude/settings.json`` and the ``hooks/hooks.json`` of every plugin
its ``.claude-plugin/marketplace.json`` names with a local source and the settings
enable. ``[hooks] claude = false`` turns that detection off.

The protocol is Claude Code's: the hook reads its input as JSON on stdin; on a
pre-edit, exit 2 or ``permissionDecision: deny`` (or ``decision: block``) refuses
the edit with its reason; on a post-edit, exit 2 or ``decision: block`` hands back
its findings. Any other failure never blocks (fail open): the edit goes on and the
answer names it. Pure functions: no sandbox, no store.
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shlex
import tomllib
from dataclasses import dataclass
from typing import Any

PRE_EDIT = "pre_edit"
POST_EDIT = "post_edit"
EVENTS = (PRE_EDIT, POST_EDIT)
#: Claude Code's hook events and the sandbox event each one is.
CLAUDE_EVENTS = {"PreToolUse": PRE_EDIT, "PostToolUse": POST_EDIT}
#: The Claude Code tool name a matcher sees for each sandbox edit tool.
CLAUDE_TOOL_NAMES = {
    "sandbox_write_file": "Write",
    "sandbox_edit_file": "Edit",
    "sandbox_replace_in_files": "Edit",
    "sandbox_apply_patch": "Edit",
}
CLAUDE_SETTINGS = ".claude/settings.json"
CLAUDE_MARKETPLACE = ".claude-plugin/marketplace.json"
PLUGIN_HOOKS = "hooks/hooks.json"
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
MAX_HOOKS = 16
MAX_ARGS = 64
MAX_ARG_CHARS = 2048
MAX_GLOBS = 16
MAX_ENV = 32
#: Characters of a hook's reason or findings kept in the tool's answer.
MAX_MESSAGE_CHARS = 4000
#: Claude Code's exit code for a blocking hook.
BLOCKING_EXIT = 2
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
#: The program a hook's command starts with and the stack whose image carries it; any other program
#: (``bash``, ``sh``, a script path) is :data:`SHELL_STACK`: it needs a full shell image, not the minimal one.
PROGRAM_STACKS = {
    "python": "python",
    "python3": "python",
    "uv": "python",
    "uvx": "python",
    "pip": "python",
    "pytest": "python",
    "node": "node",
    "npx": "node",
    "npm": "node",
    "yarn": "node",
    "pnpm": "node",
    "java": "jvm",
    "mvn": "jvm",
    "gradle": "jvm",
    "cargo": "rust",
    "dbt": "dbt",
}
SHELL_STACK = "shell"
_PYTHON_VERSIONED = re.compile(r"^python3\.\d+$")
#: Words a command may start with before its program (``env``, ``exec``, ``VAR=value``).
_WRAPPERS = frozenset({"env", "exec", "command", "nice", "time"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


class HookError(ValueError):
    """A hook declaration cannot be used; the message says why."""


@dataclass(frozen=True)
class HookSpec:
    name: str
    event: str
    argv: tuple[str, ...]
    #: Working directory relative to the checkout root, ``""`` for the root.
    cwd: str = ""
    image: str = ""
    timeout: int = DEFAULT_TIMEOUT
    #: Repository paths (fnmatch) the hook applies to; empty: every file.
    globs: tuple[str, ...] = ()
    #: A regular expression on the Claude Code tool name (``Write``, ``Edit``); ``""``: every edit tool.
    matcher: str = ""
    env: tuple[tuple[str, str], ...] = ()
    #: Where it was read: the checks file or the Claude Code file.
    source: str = ""


@dataclass(frozen=True)
class Verdict:
    """What one hook run means for the edit."""

    #: A pre-edit refused the edit: nothing is written, :attr:`message` is the reason.
    refused: bool = False
    #: A post-edit's findings, handed back in the tool's answer.
    findings: str = ""
    #: The hook could not decide (container, timeout, another exit code): the edit goes on, this names why.
    failed: str = ""
    #: The reason of a refusal.
    message: str = ""


def _strings(value: object, what: str, *, limit: int, chars: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HookError(f"{what} must be a list of strings.")
    if len(value) > limit or any(len(v) > chars for v in value):
        raise HookError(f"{what} is at most {limit} items of {chars} characters.")
    return tuple(value)


def _env(value: object, what: str) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict) or len(value) > MAX_ENV:
        raise HookError(f"{what} env must be a table of at most {MAX_ENV} variables.")
    pairs: list[tuple[str, str]] = []
    for key, val in value.items():
        if not _ENV_NAME.match(str(key)) or not isinstance(val, str):
            raise HookError(f"{what} env {key!r} must be an upper-case name with a string value.")
        pairs.append((str(key), val))
    return tuple(sorted(pairs))


def _timeout(value: object, what: str) -> int:
    if value is None:
        return DEFAULT_TIMEOUT
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise HookError(f"{what} timeout must be a positive number of seconds.")
    return min(value, MAX_TIMEOUT)


def _cwd(value: object, what: str) -> str:
    if value is None or value == "":
        return ""
    text = str(value).strip("/")
    clean = posixpath.normpath(text)
    if clean.startswith("..") or clean.startswith("/"):
        raise HookError(f"{what} cwd must be a directory inside the checkout.")
    return "" if clean == "." else clean


def _matcher(value: object, what: str) -> str:
    if value is None or value in ("", "*"):
        return ""
    text = str(value)
    try:
        re.compile(text)
    except re.error as exc:
        raise HookError(f"{what} matcher is not a regular expression ({exc}).") from exc
    return text


def load_declared(text: str, *, source: str = ".xtm-one/checks.toml") -> tuple[list[HookSpec], bool]:
    """The ``[hook.NAME]`` tables of a checks file and whether its Claude Code hooks are read (``[hooks] claude``)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise HookError(f"{source} does not parse: {exc}") from exc
    settings = data.get("hooks") or {}
    if not isinstance(settings, dict):
        raise HookError("[hooks] must be a table.")
    claude = settings.get("claude", True)
    if not isinstance(claude, bool):
        raise HookError("[hooks] claude must be true or false.")
    table = data.get("hook") or {}
    if not isinstance(table, dict):
        raise HookError("hook must be a set of [hook.NAME] tables.")
    if len(table) > MAX_HOOKS:
        raise HookError(f"at most {MAX_HOOKS} [hook.NAME] tables.")
    specs: list[HookSpec] = []
    for name, body in table.items():
        what = f"[hook.{name}]"
        if not isinstance(body, dict):
            raise HookError(f"{what} must be a table.")
        event = body.get("event")
        if event not in EVENTS:
            raise HookError(f"{what} event must be one of {', '.join(EVENTS)}.")
        argv = _strings(body.get("argv"), f"{what} argv", limit=MAX_ARGS, chars=MAX_ARG_CHARS)
        if not argv:
            raise HookError(f"{what} needs argv, a non-empty list of strings.")
        globs = _strings(body.get("globs", []), f"{what} globs", limit=MAX_GLOBS, chars=256)
        image = body.get("image", "")
        if not isinstance(image, str):
            raise HookError(f"{what} image must be an image key.")
        specs.append(
            HookSpec(
                name=str(name),
                event=str(event),
                argv=argv,
                cwd=_cwd(body.get("cwd"), what),
                image=image,
                timeout=_timeout(body.get("timeout"), what),
                globs=globs,
                matcher=_matcher(body.get("matcher"), what),
                env=_env(body.get("env"), what),
                source=source,
            )
        )
    return specs, claude


def _json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _claude_entries(hooks: object, *, source: str, plugin_root: str, project_dir: str) -> list[HookSpec]:
    """The command hooks of one Claude Code ``hooks`` object (settings or a plugin's hooks.json)."""
    if not isinstance(hooks, dict):
        return []
    specs: list[HookSpec] = []
    for claude_event, event in CLAUDE_EVENTS.items():
        groups = hooks.get(claude_event)
        if not isinstance(groups, list):
            continue
        for g_index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            try:
                matcher = _matcher(group.get("matcher"), source)
            except HookError:
                continue
            for h_index, hook in enumerate(group.get("hooks") or []):
                if not isinstance(hook, dict) or hook.get("type", "command") != "command":
                    continue
                command = hook.get("command")
                if not isinstance(command, str) or not command.strip() or len(command) > MAX_ARG_CHARS:
                    continue
                timeout = hook.get("timeout")
                env = [("CLAUDE_PROJECT_DIR", project_dir)]
                if plugin_root:
                    env.append(("CLAUDE_PLUGIN_ROOT", plugin_root))
                specs.append(
                    HookSpec(
                        name=f"{claude_event}[{g_index}].hooks[{h_index}]",
                        event=event,
                        argv=("sh", "-c", command),
                        timeout=min(timeout, MAX_TIMEOUT)
                        if isinstance(timeout, int) and timeout > 0
                        else DEFAULT_TIMEOUT,
                        matcher=matcher,
                        env=tuple(sorted(env)),
                        source=source,
                    )
                )
    return specs


def plugin_roots(settings_text: str | None, marketplace_text: str | None) -> list[str]:
    """The checkout-relative roots of the local plugins the marketplace names and the settings enable."""
    market = _json(marketplace_text or "")
    name = market.get("name")
    enabled = _json(settings_text or "").get("enabledPlugins")
    if not isinstance(enabled, dict):
        return []
    roots: list[str] = []
    for plugin in market.get("plugins") or []:
        if not isinstance(plugin, dict):
            continue
        source = plugin.get("source")
        if not isinstance(source, str) or not source.startswith("./"):
            continue  # a remote source (github, url) is not in the checkout
        if enabled.get(f"{plugin.get('name')}@{name}") is not True:
            continue
        clean = posixpath.normpath(source)
        if clean.startswith("..") or clean.startswith("/"):
            continue
        roots.append("" if clean == "." else clean)
    return roots


def claude_hooks(settings_text: str | None, plugin_hooks: dict[str, str], *, container_root: str) -> list[HookSpec]:
    """The Claude Code hooks of a checkout: its settings' own, then each enabled local plugin's.

    *plugin_hooks* maps a plugin root (as :func:`plugin_roots` names it) to the text of its
    ``hooks/hooks.json``; *container_root* is the checkout's directory in the container.
    """
    specs = _claude_entries(
        _json(settings_text or "").get("hooks"),
        source=CLAUDE_SETTINGS,
        plugin_root="",
        project_dir=container_root,
    )
    for root, text in sorted(plugin_hooks.items()):
        specs += _claude_entries(
            _json(text).get("hooks"),
            source=posixpath.join(root, PLUGIN_HOOKS) if root else PLUGIN_HOOKS,
            plugin_root=posixpath.join(container_root, root) if root else container_root,
            project_dir=container_root,
        )
    return specs[:MAX_HOOKS]


def hook_program(spec: HookSpec) -> str:
    """The program *spec* runs: the first word of a Claude Code command (``sh -c CMD``), else ``argv[0]``.

    Leading ``env`` / ``exec`` wrappers and ``VAR=value`` assignments are skipped; the base name is kept
    (``/usr/bin/env bash x.sh`` is ``bash``). ``""`` when the command has no word.
    """
    words: list[str]
    if len(spec.argv) == 3 and spec.argv[:2] == ("sh", "-c"):
        try:
            words = shlex.split(spec.argv[2])
        except ValueError:
            words = spec.argv[2].split()
    else:
        words = list(spec.argv)
    for word in words:
        if _ASSIGNMENT.match(word):
            continue
        name = posixpath.basename(word)
        if name in _WRAPPERS or name.startswith("-"):
            continue
        return name
    return ""


def hook_stack(spec: HookSpec) -> str:
    """The stack whose image carries the program *spec* runs (:data:`PROGRAM_STACKS`), else :data:`SHELL_STACK`."""
    program = hook_program(spec)
    if _PYTHON_VERSIONED.match(program):
        return "python"
    return PROGRAM_STACKS.get(program, SHELL_STACK)


def matching(specs: list[HookSpec], *, event: str, tool: str, path: str) -> list[HookSpec]:
    """The hooks of *event* that apply to sandbox tool *tool* writing repository path *path*."""
    claude_name = CLAUDE_TOOL_NAMES.get(tool, "")
    chosen: list[HookSpec] = []
    for spec in specs:
        if spec.event != event:
            continue
        if spec.matcher and not (claude_name and re.fullmatch(spec.matcher, claude_name)):
            continue
        if spec.globs and not any(fnmatch.fnmatch(path, glob) for glob in spec.globs):
            continue
        chosen.append(spec)
    return chosen


def hook_input(*, event: str, tool: str, file_path: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any]:
    """The JSON a hook reads on stdin, in Claude Code's shape (``file_path`` absolute in the container)."""
    return {
        "hook_event_name": "PreToolUse" if event == PRE_EDIT else "PostToolUse",
        "tool_name": CLAUDE_TOOL_NAMES.get(tool, "Edit"),
        "tool_input": {"file_path": file_path, **tool_input},
        "cwd": cwd,
    }


def _bounded(text: str) -> str:
    text = text.strip()
    return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 1] + "…"


def verdict(
    event: str, *, exit_code: int | None, stdout: str, stderr: str, timed_out: bool = False, error: str = ""
) -> Verdict:
    """What a hook's run means, under Claude Code's protocol; never blocks on a failure of the hook itself."""
    if error:
        return Verdict(failed=_bounded(error))
    if timed_out:
        return Verdict(failed="it exceeded its timeout")
    out = _json(stdout)
    raw_specific = out.get("hookSpecificOutput")
    specific: dict[str, Any] = raw_specific if isinstance(raw_specific, dict) else {}
    if exit_code == BLOCKING_EXIT:
        reason = _bounded(stderr) or _bounded(stdout) or "the hook exited 2 with no message"
        return Verdict(refused=True, message=reason) if event == PRE_EDIT else Verdict(findings=reason)
    if exit_code == 0:
        if event == PRE_EDIT:
            if specific.get("permissionDecision") == "deny":
                return Verdict(
                    refused=True,
                    message=_bounded(str(specific.get("permissionDecisionReason") or "")) or "refused by the hook",
                )
            if out.get("decision") == "block":
                return Verdict(refused=True, message=_bounded(str(out.get("reason") or "")) or "refused by the hook")
            return Verdict()
        if out.get("decision") == "block":
            return Verdict(findings=_bounded(str(out.get("reason") or "")) or "the hook reported a block")
        return Verdict()
    return Verdict(failed=f"it exited {exit_code}" + (f": {_bounded(stderr)}" if stderr.strip() else ""))
