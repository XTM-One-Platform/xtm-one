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

"""The workspace files a background task gets from the run that spawned it (#6354).

A task runs in a child run of its own, so its sandbox workspace is keyed on
that run and starts empty: a file the spawning turn wrote is not there. The
spawn names them (``spawn_background_task`` ``workspace_paths``); before the
task's turn, the worker copies them from the spawning scope into the task's
workspace at the same paths. The spawning workspace is only read: the task
writes into its own copy.

The copy never overwrites a file the task's workspace already holds, so a
resumed attempt runs it again without undoing what the first attempt wrote,
and its note says the same thing every time.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.core.utils import format_exception_message
from app.services.sandbox_workspace.paths import WorkspacePathError, display, is_under, normalize
from app.services.sandbox_workspace.session import WorkspaceSession, WorkspaceUnavailableError
from app.services.sandbox_workspace.store import WorkspaceScope

logger = logging.getLogger(__name__)

#: The metadata key of a task: the spawning scope and the paths it names.
WORKSPACE_INHERIT_KEY = "workspace_inherit"
#: Paths a spawn may name.
MAX_PATHS = 50
#: Files and bytes one copy brings at most; the task's own quota still applies.
MAX_FILES = 2000
MAX_BYTES = 200 * 1024 * 1024
#: Paths listed by name in the note.
NOTE_PATHS = 20


@dataclass
class CopyReport:
    """What a copy brought: the files of each named path, and what it left out and why."""

    files: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    error: str = ""

    def note(self) -> str:
        """The paragraph added to the task's prompt; empty when nothing was asked."""
        if self.error:
            return f"Workspace files of the spawning run: not copied ({self.error})."
        lines: list[str] = []
        present = sorted({*self.files, *self.kept})
        if present:
            shown = ", ".join(display(p) for p in present[:NOTE_PATHS])
            more = f" and {len(present) - NOTE_PATHS} more" if len(present) > NOTE_PATHS else ""
            lines.append(
                f"Workspace files of the spawning run, copied into your workspace at the same paths "
                f"({len(present)} file(s)): {shown}{more}. Your writes stay in your copy."
            )
        if self.missing:
            lines.append(
                "Not found in the spawning run's workspace: " + ", ".join(display(p) for p in self.missing) + "."
            )
        if self.skipped:
            lines.append(
                f"Left out past the copy limit ({MAX_FILES} files, {MAX_BYTES // (1024 * 1024)} MB): "
                f"{len(self.skipped)} file(s), the first {display(self.skipped[0])}."
            )
        return "\n".join(lines)


def parse_paths(raw: object) -> tuple[list[str], str]:
    """The workspace paths a spawn names, normalized, or the refusal text."""
    if raw in (None, "", []):
        return [], ""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        return [], "workspace_paths must be a list of workspace paths (files or directories)."
    if len(raw) > MAX_PATHS:
        return [], f"workspace_paths names at most {MAX_PATHS} paths: name their directory instead."
    paths: list[str] = []
    for item in raw:
        try:
            path = normalize(item, allow_root=True)
        except WorkspacePathError as exc:
            return [], f"workspace_paths: {exc}"
        if path not in paths:
            paths.append(path)
    return paths, ""


def inherit_metadata(paths: list[str], *, conversation_id: object, assignment_run_id: object) -> dict[str, Any] | None:
    """The task metadata entry for *paths*, read from the spawning scope; ``None`` when no path is named."""
    if not paths:
        return None
    scope = WorkspaceScope.build(user_id=None, conversation_id=conversation_id, assignment_run_id=assignment_run_id)
    if scope is None:
        return {"paths": paths, "conversation_id": None, "assignment_run_id": None}
    return {
        "paths": paths,
        "conversation_id": str(scope.conversation_id) if scope.conversation_id else None,
        "assignment_run_id": str(scope.assignment_run_id) if scope.assignment_run_id else None,
    }


def _source_scope(entry: dict[str, Any], user_id: object) -> WorkspaceScope | None:
    from app.core.utils import safe_uuid

    conversation = safe_uuid(entry.get("conversation_id")) if entry.get("conversation_id") else None
    run = safe_uuid(entry.get("assignment_run_id")) if entry.get("assignment_run_id") else None
    if conversation is None and run is None:
        return None
    user = safe_uuid(str(user_id)) if user_id else None
    if conversation is not None:
        return WorkspaceScope(user_id=user, conversation_id=conversation)
    return WorkspaceScope(user_id=user, assignment_run_id=run)


async def copy_paths(source: WorkspaceSession, target: WorkspaceSession, paths: list[str]) -> CopyReport:
    """Copy the files under *paths* from *source* into *target*, never over a file *target* holds."""
    report = CopyReport()
    try:
        held = await source.entries(refresh=True)
    except WorkspaceUnavailableError as exc:
        report.error = str(exc)
        return report
    try:
        present = await target.entries(refresh=True)
    except WorkspaceUnavailableError as exc:
        report.error = str(exc)
        return report
    wanted: list[str] = []
    for prefix in paths:
        under = sorted(p for p in held if is_under(p, prefix))
        if not under:
            report.missing.append(prefix)
            continue
        wanted.extend(p for p in under if p not in wanted)
    to_copy: list[tuple[str, bytes]] = []
    total = 0
    for path in wanted:
        if path in present:
            report.kept.append(path)
            continue
        entry = held[path]
        if len(to_copy) >= MAX_FILES or total + entry.size > MAX_BYTES:
            report.skipped.append(path)
            continue
        _, data = await source.read_entry(entry)
        to_copy.append((path, data))
        total += len(data)
        report.files.append(path)
    if to_copy:
        await target.put_tree(to_copy, operation="inherit")
    return report


async def copy_for_task(metadata: dict[str, Any] | None, *, user_id: object, assignment_run_id: object) -> str:
    """Copy what the spawn named into the task's run workspace; returns the note for its prompt.

    Never raises: a copy that fails says so in the note, and the task runs.
    """
    entry = (metadata or {}).get(WORKSPACE_INHERIT_KEY)
    if not isinstance(entry, dict) or not entry.get("paths"):
        return ""
    paths = [p for p in entry["paths"] if isinstance(p, str)]
    report = CopyReport()
    source_scope = _source_scope(entry, user_id)
    from app.core.utils import safe_uuid

    run = safe_uuid(str(assignment_run_id)) if assignment_run_id else None
    user = safe_uuid(str(user_id)) if user_id else None
    if source_scope is None:
        report.error = "the spawning turn had no workspace"
        return report.note()
    if run is None:
        report.error = "this task has no run to keep a workspace for"
        return report.note()
    # Built as the task's tools build it: a conversation the run inherits wins (#3126).
    target_scope = WorkspaceScope.build(user_id=user, assignment_run_id=run)
    if target_scope is None or source_scope == target_scope:
        return ""
    try:
        report = await copy_paths(WorkspaceSession(source_scope), WorkspaceSession(target_scope), paths)
    except Exception as exc:
        logger.warning(
            "Background task run %s: the workspace files of its spawning turn were not copied: %s",
            assignment_run_id,
            format_exception_message(exc),
        )
        report = CopyReport(error=format_exception_message(exc)[:300])
    return report.note()


__all__ = [
    "MAX_BYTES",
    "MAX_FILES",
    "MAX_PATHS",
    "WORKSPACE_INHERIT_KEY",
    "CopyReport",
    "copy_for_task",
    "copy_paths",
    "inherit_metadata",
    "parse_paths",
]
