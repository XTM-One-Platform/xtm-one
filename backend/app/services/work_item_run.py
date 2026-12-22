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

"""The run the platform starts for one work item: its tools, its write grant, its report (#6475).

A person answers a decision, or sends Re-check or Do it, and nothing of the
owner agent takes the item: the platform starts a run of that agent for the
item (``work_item_answer_consumers``, ``work_item.ask_work_item``). The agent
may hold no work-item tool. Such a run is given, for that ONE item only:

* the tools to claim, read and complete it and to add a note on it
  (:func:`item_scoped_tools`), whatever built-in groups the agent carries. The
  agent's own configuration is not widened, and its deny list still wins:
  :func:`run_tools_refusal` says so before a run is started.
* the write grant that goes with them (``CompanyManagedWriter.run_item_id``):
  the run acts as the person who answered, who may not hold the item's
  workspace, so holding the tools alone was not enough.

What the run answers is kept on the item it completed (:func:`settle_item_run`):
no conversation or orchestrator reads it otherwise.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message, safe_uuid
from app.tools.base import CallableToolExecutor, FileContext, ToolCall, ToolDefinition, ToolResult

logger = logging.getLogger(__name__)

#: The task metadata origins of a run started for one work item.
ANSWER_ORIGIN = "work_item_answer"
ASK_ORIGIN = "work_item_ask"
ITEM_RUN_ORIGINS = frozenset({ANSWER_ORIGIN, ASK_ORIGIN})
#: What the run must be able to call: without one of them it is not started.
REQUIRED_TOOLS = ("claim_work_item", "get_work_item", "complete_work_item")
#: What it is given: the three above, and a note on the item (the ask prompt asks for one).
ITEM_TOOLS = (*REQUIRED_TOOLS, "update_work_item")
#: The arguments a scoped tool takes; ``None`` keeps the tool's own.
_KEPT_ARGUMENTS: dict[str, tuple[str, ...] | None] = {
    "claim_work_item": None,
    "get_work_item": None,
    "complete_work_item": ("work_item_id", "result", "status"),
    "update_work_item": ("work_item_id", "note"),
}
#: Their source: outside every built-in group, so a group's allow list does not drop them.
ITEM_TOOL_SOURCE = "work_item_run"
#: Characters of the run's answer kept on the item.
MAX_REPORT_CHARS = 12_000
REPORT_HEADING = "Report of the run:"

_applied_item: ContextVar[str | None] = ContextVar("work_item_run_item", default=None)


def item_of_run(metadata: Any) -> str | None:
    """The work item a task was started for, from its own metadata; ``None`` for any other task."""
    if not isinstance(metadata, Mapping) or metadata.get("origin") not in ITEM_RUN_ORIGINS:
        return None
    wid = safe_uuid(str(metadata.get("work_item_id") or ""))
    return str(wid) if wid is not None else None


def item_run_metadata(metadata: Any) -> dict[str, Any]:
    """The keys a continuation of an item's run carries on, ``{}`` for any other task."""
    wid = item_of_run(metadata)
    return {"origin": metadata["origin"], "work_item_id": wid} if wid is not None else {}


@contextmanager
def running_for_item(metadata: Any) -> Iterator[None]:
    """Within the block, :func:`current_run_item` names the item the task was started for."""
    token = _applied_item.set(item_of_run(metadata))
    try:
        yield
    finally:
        _applied_item.reset(token)


def current_run_item() -> str | None:
    """The work item the current run was started for, else ``None``."""
    return _applied_item.get()


def run_tools_refusal(agent: Any, item: Any) -> str | None:
    """Why *agent* cannot be given the tools of a run for *item*, else ``None``: a reason code.

    ``owner_tools_denied``: its deny list blocks one of :data:`REQUIRED_TOOLS`.
    ``owner_read_only``: a personal agent never writes a company-managed item.
    """
    from app.services.work_item_answer_consumers import OWNER_READ_ONLY, OWNER_TOOLS_DENIED

    denied = {str(name) for name in getattr(agent, "tool_deny_list", None) or []}
    if denied.intersection(REQUIRED_TOOLS):
        return OWNER_TOOLS_DENIED
    if getattr(item, "is_company_managed", False) and not getattr(agent, "is_company_managed", False):
        return OWNER_READ_ONLY
    return None


def _names_item(value: Any, item_id: str) -> bool:
    given = str(value or "").strip().lower()
    return len(given) >= 8 and item_id.startswith(given)


def _scoped_definition(definition: ToolDefinition) -> ToolDefinition:
    kept = _KEPT_ARGUMENTS[definition.name]
    schema = definition.input_schema
    if kept is not None:
        schema = {**schema, "properties": {k: v for k, v in schema["properties"].items() if k in kept}}
    description = definition.description
    if definition.name == "update_work_item":
        schema = {**schema, "required": ["work_item_id", "note"]}
        description = "Add a note on the work item this run was started for."
    return replace(definition, input_schema=schema, description=description, source=ITEM_TOOL_SOURCE)


def item_scoped_tools(
    definitions: Sequence[ToolDefinition],
    executor: CallableToolExecutor,
    item_id: str,
    *,
    held: Collection[str] = (),
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """:data:`ITEM_TOOLS` of the work-item suite, each refusing every item but *item_id*.

    *held* names the ones the agent already offers by itself: left as they are.
    """
    scoped = CallableToolExecutor()
    offered = [d for d in definitions if d.name in ITEM_TOOLS and d.name not in held]
    for definition in offered:
        scoped.register(definition.name, _scoped_handler(executor, definition.name, item_id))
    return [_scoped_definition(d) for d in offered], scoped


def _scoped_handler(executor: CallableToolExecutor, name: str, item_id: str) -> Any:
    kept = _KEPT_ARGUMENTS[name]

    async def _call(file_context: FileContext | None = None, **arguments: Any) -> ToolResult:
        if not _names_item(arguments.get("work_item_id"), item_id):
            return ToolResult(
                tool_call_id="",
                content=(
                    f"Error: this run was started for work item `{item_id}` and may use {name} on that item "
                    "only. Nothing was read or written."
                ),
                is_error=True,
            )
        passed = {k: v for k, v in arguments.items() if kept is None or k in kept}
        if file_context is not None:
            executor.file_context = file_context
        return await executor.execute_tool(ToolCall(id="", name=name, arguments={**passed, "work_item_id": item_id}))

    return _call


def _report_lines(value: Any, indent: str = "") -> list[str]:
    """A structured answer as indented lines, its empty values left out."""
    pairs: list[tuple[str, Any]]
    if isinstance(value, Mapping):
        pairs = [(str(k).replace("_", " "), v) for k, v in value.items()]
    else:
        pairs = [("", v) for v in value]
    lines: list[str] = []
    for label, entry in pairs:
        if entry is None or entry == "" or entry == [] or entry == {}:
            continue
        head = f"{indent}- {label}" if label else f"{indent}-"
        if isinstance(entry, Mapping | list):
            lines.append(f"{head}:" if label else head)
            lines.extend(_report_lines(entry, indent + "  "))
        else:
            text = {True: "yes", False: "no"}.get(entry, entry) if isinstance(entry, bool) else entry
            lines.append(f"{head}: {text}" if label else f"{head} {text}")
    return lines


def report_text(answer: str | None) -> str:
    """The run's answer as a person reads it: prose as it is, a JSON answer as lines, bounded."""
    text = (answer or "").strip()
    if text.startswith(("{", "[")):
        # Not JSON after all: kept as written.
        with suppress(ValueError):
            text = "\n".join(_report_lines(json.loads(text)))
    if len(text) > MAX_REPORT_CHARS:
        text = text[:MAX_REPORT_CHARS].rstrip() + f"\n(cut: {len(text) - MAX_REPORT_CHARS} more characters in the run)"
    return text


async def settle_item_run(metadata: Any, *, run_ids: Sequence[str | None], answer: str | None) -> None:
    """Close the loop of a run started for a work item, once it ended. Never raises.

    The item it completed keeps the run's answer in its result, an unsent
    notice included. An answer it did not complete is stopped when no further
    run may start for it (:func:`work_item_answer_consumers.stop_reason`).
    """
    wid = item_of_run(metadata)
    if wid is None:
        return
    from app.core.database import async_session
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services import work_item_answer_consumers as consumers

    try:
        async with async_session() as db:
            item = await db.get(WorkItem, uuid.UUID(wid), with_for_update=True)
            if item is None:
                return
            if item.status in WORK_ITEM_TERMINAL_STATUSES:
                holder = item.claimed_by_run_id
                report = report_text(answer)
                if (holder is not None and str(holder) not in {str(r) for r in run_ids if r}) or not report:
                    return
                if report in (item.result or ""):
                    return
                item.result = f"{item.result}\n\n{REPORT_HEADING}\n{report}" if item.result else report
                await db.commit()
                return
            if metadata.get("origin") != ANSWER_ORIGIN or item.status == "blocked":
                return
            await consumers.stop_if_spent(db, item, datetime.now(UTC))
    except Exception as exc:
        logger.warning("Work item %s: its run could not be settled: %s", wid, format_exception_message(exc))
