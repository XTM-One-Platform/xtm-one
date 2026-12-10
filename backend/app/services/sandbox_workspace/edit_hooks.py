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

"""The edit hooks of a checkout run around a sandbox edit tool's write (#4650).

:func:`run_edit_hooks` finds the checkout each written path belongs to, reads its
hooks (:mod:`hooks`: declared ``[hook.NAME]`` and Claude Code hooks), and runs each
matching one through the command runner on the checkout's container, the Claude
Code hook input on its stdin. A pre-edit run happens before the write: a refusal
means nothing is written. A post-edit run happens after it: its findings come back
in the tool's answer. A hook that fails never blocks the edit (fail open).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import posixpath
from collections.abc import Callable
from typing import Any

from app.services.sandbox_workspace import commands, detect, hooks
from app.services.sandbox_workspace.checks import CHECKS_FILE
from app.services.sandbox_workspace.eviction import checkout_roots
from app.services.sandbox_workspace.paths import display
from app.services.sandbox_workspace.remote import REMOTE_WORKSPACE

logger = logging.getLogger(__name__)

PRE_EDIT = hooks.PRE_EDIT
POST_EDIT = hooks.POST_EDIT

#: Files of one call whose hooks run; past it the answer names the files left unchecked.
MAX_HOOKED_FILES = 20
#: Bytes of the hook input carried in the environment (a single variable is bounded by the kernel at 128 KiB):
#: past it the file's text is left out of ``tool_input``, the hook reads the file itself.
MAX_INPUT_BYTES = 96 * 1024
INPUT_VARIABLE = "XTM_HOOK_INPUT"
#: The hook's command with its input on stdin: the runner gives commands no stdin of their own.
_STDIN_SHELL = f'printf "%s" "${INPUT_VARIABLE}" | "$@"'
#: The text fields of a tool input dropped when the input outgrows :data:`MAX_INPUT_BYTES`.
_TEXT_FIELDS = ("content", "old_string", "new_string")
#: Image keys a hook whose program is a shell or a script (``bash x.sh``) runs on, preferred first: the full
#: Debian-based images carry bash and coreutils; the minimal default image carries a busybox ``sh`` only.
SHELL_IMAGES = ("toolchain-python", "toolchain-node", "python-dev", "nodejs-dev", "nodejs")


@dataclasses.dataclass
class HookReport:
    """What the hooks of one event said about the files of one call."""

    #: ``(path, hook, reason)`` of each refusal (pre-edit only): nothing is written when any.
    refusals: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    #: ``(path, hook, findings)`` of each post-edit hook that reported.
    findings: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    #: ``(path, hook, why)`` of each hook that could not decide (the edit went on).
    failures: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    #: Hooks run.
    ran: int = 0
    #: Files past :data:`MAX_HOOKED_FILES`, left unchecked.
    unchecked: list[str] = dataclasses.field(default_factory=list)

    def refusal_text(self) -> str:
        lines = [f"- {display(path)}, hook {hook}: {reason}" for path, hook, reason in self.refusals]
        return "a pre-edit hook of the repository refused the edit. Nothing was written.\n" + "\n".join(lines)

    def note(self) -> str:
        """The lines the tool's answer carries; ``""`` when no hook ran or said anything."""
        lines: list[str] = []
        for path, hook, text in self.findings:
            lines.append(f"Post-edit hook {hook} on {display(path)} reported:\n{text}")
        for path, hook, why in self.failures:
            lines.append(f"Hook {hook} on {display(path)} did not decide ({why}); the edit went on.")
        if self.unchecked:
            shown = ", ".join(display(p) for p in self.unchecked[:5])
            more = f" and {len(self.unchecked) - 5} more" if len(self.unchecked) > 5 else ""
            lines.append(
                f"Hooks not run on {len(self.unchecked)} file(s) past the first {MAX_HOOKED_FILES}: {shown}{more}."
            )
        return ("\n\n" + "\n".join(lines)) if lines else ""


def _root_of(path: str, roots: list[str]) -> str | None:
    """The checkout directory holding *path* (the deepest), ``None`` outside every checkout."""
    best: str | None = None
    for root in roots:
        if (root == "" or path.startswith(root + "/")) and (best is None or len(root) > len(best)):
            best = root
    return best


def _in(root: str, rel: str) -> str:
    if not rel:
        return root
    return posixpath.join(root, rel) if root else rel


async def _text(session: Any, entries: dict[str, Any], path: str) -> str | None:
    if path not in entries:
        return None
    try:
        _entry, raw = await session.get_bytes(path)
    except Exception:
        return None
    return bytes(raw).decode("utf-8", errors="replace")


async def checkout_hooks(session: Any, root: str, entries: dict[str, Any]) -> tuple[list[hooks.HookSpec], str]:
    """The hooks of the checkout at *root*, and the reason they could not be read (``""`` when they were)."""
    declared: list[hooks.HookSpec] = []
    claude = True
    checks_text = await _text(session, entries, _in(root, CHECKS_FILE))
    if checks_text is not None:
        try:
            declared, claude = hooks.load_declared(checks_text, source=CHECKS_FILE)
        except hooks.HookError as exc:
            return [], f"{display(_in(root, CHECKS_FILE))}: {exc}"
    if not claude:
        return declared, ""
    settings = await _text(session, entries, _in(root, hooks.CLAUDE_SETTINGS))
    if settings is None:
        return declared, ""
    marketplace = await _text(session, entries, _in(root, hooks.CLAUDE_MARKETPLACE))
    plugin_hooks: dict[str, str] = {}
    for plugin_root in hooks.plugin_roots(settings, marketplace):
        text = await _text(session, entries, _in(root, _in(plugin_root, hooks.PLUGIN_HOOKS)))
        if text is not None:
            plugin_hooks[plugin_root] = text
    container_root = _in(REMOTE_WORKSPACE, root)
    return declared + hooks.claude_hooks(settings, plugin_hooks, container_root=container_root), ""


def hook_input_text(data: dict[str, Any]) -> str:
    """*data* as JSON, its file text left out when it would outgrow :data:`MAX_INPUT_BYTES`."""
    text = json.dumps(data)
    if len(text.encode("utf-8")) <= MAX_INPUT_BYTES:
        return text
    tool_input = {k: v for k, v in data.get("tool_input", {}).items() if k not in _TEXT_FIELDS}
    return json.dumps({**data, "tool_input": tool_input})


def hook_image(spec: hooks.HookSpec, known_images: set[str] | frozenset[str]) -> str:
    """The image key hook *spec* runs on: its own ``image``, else one carrying the program its command names.

    A Claude Code hook names no image: ``python3 guard.py`` runs on the first configured image of the python
    stack (:data:`detect.STACK_IMAGES`), ``bash lint.sh`` on the first configured of :data:`SHELL_IMAGES`.
    With none of them configured it falls back to :data:`commands.DEFAULT_IMAGE_KEY`.
    """
    if spec.image:
        return spec.image
    stack = hooks.hook_stack(spec)
    keys = SHELL_IMAGES if stack == hooks.SHELL_STACK else detect.STACK_IMAGES.get(stack, ())
    return next((key for key in keys if key in known_images), commands.DEFAULT_IMAGE_KEY)


def hook_command(
    spec: hooks.HookSpec,
    root: str,
    input_text: str,
    *,
    max_timeout: int,
    known_images: set[str] | frozenset[str] = frozenset(),
) -> commands.ResolvedCommand:
    """The command running hook *spec* of the checkout at *root*, *input_text* on its stdin."""
    return commands.ResolvedCommand(
        check=f"hook:{spec.name}",
        argv=("sh", "-c", _STDIN_SHELL, "xtm-hook", *spec.argv),
        cwd=_in(root, spec.cwd),
        timeout=min(spec.timeout, max_timeout),
        image=hook_image(spec, known_images),
        env=tuple(sorted({**dict(spec.env), INPUT_VARIABLE: input_text}.items())),
        cwd_root=root,
    )


async def _stream(session: Any, run_dir: str, name: str) -> str:
    try:
        _entry, raw = await session.get_bytes(f"{run_dir}/{name}")
    except Exception:
        return ""
    return bytes(raw).decode("utf-8", errors="replace")


async def _run_one(
    session: Any,
    spec: hooks.HookSpec,
    command: commands.ResolvedCommand,
    *,
    event: str,
    known_images: set[str] | frozenset[str],
    user_id: Any,
    db: Any,
    run: Callable[..., Any],
) -> hooks.Verdict:
    if command.image not in known_images:
        return hooks.Verdict(failed=f"its image {command.image!r} is not configured on this platform")
    try:
        outcome = await run(command, workspace=session, user_id=user_id, db=db)
    except Exception as exc:
        logger.info("edit hook %s failed to run: %s", spec.name, exc)
        return hooks.Verdict(failed=f"it could not run ({type(exc).__name__})")
    if outcome.refused or outcome.busy or outcome.starting:
        return hooks.Verdict(failed=outcome.text.splitlines()[0] if outcome.text else "it did not start")
    if outcome.running:
        return hooks.Verdict(failed="it was still running at the end of the call's budget")
    if outcome.lost:
        return hooks.Verdict(failed="its container was lost")
    stdout = await _stream(session, outcome.run_dir, "stdout.txt")
    stderr = await _stream(session, outcome.run_dir, "stderr.txt")
    return hooks.verdict(event, exit_code=outcome.exit_code, stdout=stdout, stderr=stderr, timed_out=outcome.timed_out)


async def run_edit_hooks(
    session: Any,
    *,
    event: str,
    tool: str,
    changes: list[tuple[str, dict[str, Any]]],
    known_images: set[str] | frozenset[str],
    max_timeout: int,
    user_id: Any = None,
    db: Any = None,
    run: Callable[..., Any] | None = None,
) -> HookReport:
    """Run the *event* hooks of each changed path's checkout; *changes* is ``(workspace path, tool_input)``.

    The ``tool_input`` carries the tool's own fields in Claude Code's names (``content``, ``old_string``,
    ``new_string``); ``file_path`` is added as the container path. A path outside every checkout, or a
    checkout without hooks, runs nothing and costs one manifest read.
    """
    runner = run or commands.run_command
    report = HookReport()
    if not changes:
        return report
    entries = await session.entries(refresh=True)
    roots = checkout_roots(entries)
    if not roots:
        return report
    cache: dict[str, list[hooks.HookSpec]] = {}
    hooked = 0
    for path, tool_input in changes:
        root = _root_of(path, roots)
        if root is None:
            continue
        if root not in cache:
            specs, error = await checkout_hooks(session, root, entries)
            if error:
                report.failures.append((path, "(declaration)", error))
            cache[root] = specs
        rel = path[len(root) + 1 :] if root else path
        chosen = hooks.matching(cache[root], event=event, tool=tool, path=rel)
        if not chosen:
            continue
        if hooked >= MAX_HOOKED_FILES:
            report.unchecked.append(path)
            continue
        hooked += 1
        container_path = _in(REMOTE_WORKSPACE, path)
        data = hooks.hook_input(
            event=event,
            tool=tool,
            file_path=container_path,
            tool_input=tool_input,
            cwd=_in(REMOTE_WORKSPACE, root),
        )
        input_text = hook_input_text(data)
        for spec in chosen:
            command = hook_command(spec, root, input_text, max_timeout=max_timeout, known_images=known_images)
            got = await _run_one(
                session,
                spec,
                command,
                event=event,
                known_images=known_images,
                user_id=user_id,
                db=db,
                run=runner,
            )
            report.ran += 1
            label = f"{spec.name} ({spec.source})"
            if got.refused:
                report.refusals.append((path, label, got.message))
            elif got.findings:
                report.findings.append((path, label, got.findings))
            elif got.failed:
                report.failures.append((path, label, got.failed))
        if report.refusals:
            break
    return report
