# SPDX-License-Identifier: Apache-2.0

"""Tools a ``load_tools`` call reveals, sent to Claude without resetting its prompt cache.

Anthropic caches tools, then system, then messages: a tool added to ``tools[]``
mid-run loses the whole cached prefix. A tool sent with ``defer_loading`` stays out
of that prefix, and a ``tool_reference`` in the ``load_tools`` result expands it
there instead (Anthropic's custom tool search).

Which tools are deferred is read from the messages alone: a revealed tool whose
``load_tools`` result is still in the conversation is deferred, any other tool is
sent as before. So a result lost to compaction never loses its tools.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from app.llm.model_limits import _normalize_family_key

if TYPE_CHECKING:
    from app.llm.base import ChatMessage
    from app.tools.base import ToolDefinition

logger = logging.getLogger(__name__)

_REFERENCE = "tool_reference"

# Claude models before 4.5: no tool search.
_OLDER_CLAUDE = re.compile(r"claude-(?:instant|[23](?:$|\D)|(?:opus|sonnet)-4(?:$|-[01](?:$|\D)|-20\d\d))")

# How long a (route, model) that refused the shape is sent today's shape instead.
_REFUSAL_TTL_SECONDS = 3600.0
_refused_until: dict[tuple[str, str], float] = {}

#: Result names per ``load_tools`` message, by ``id(message)``.
References = Mapping[int, Sequence[str]]


def takes_tool_references(model: str | None) -> bool:
    """Whether *model* is a Claude model with tool search (4.5 and later)."""
    if not model:
        return False
    key = _normalize_family_key(model)
    return key.startswith("claude-") and _OLDER_CLAUDE.match(key) is None


def route_takes_references(route: str, model: str | None) -> bool:
    """Whether *model* takes references on *route*, which has not refused them lately."""
    return takes_tool_references(model) and _refused_until.get((route, model or ""), 0.0) <= time.monotonic()


def plan_references(
    messages: Iterable[ChatMessage], tools: Sequence[ToolDefinition] | None, route: str, model: str
) -> References:
    """The tools each ``load_tools`` result of *messages* references, each tool at
    its first result only. Empty when *model* or *route* does not take references."""
    if not tools or not route_takes_references(route, model):
        return {}
    unplaced = {tool.name for tool in tools}
    plan: dict[int, list[str]] = {}
    for message in messages:
        reveal = message.tool_reveal if message.role == "tool" else None
        # The API refuses a reference to a tool the request does not carry.
        names = [name for name in dict.fromkeys((reveal or {}).get("tools") or ()) if name in unplaced]
        if names:
            plan[id(message)] = names
            unplaced.difference_update(names)
    # At least one tool must not be deferred.
    return plan if unplaced else {}


def deferred_names(references: References) -> frozenset[str]:
    return frozenset(name for names in references.values() for name in names)


def reference_parts(names: Iterable[str]) -> list[dict[str, Any]]:
    """The content of a tool result revealing *names*: no text may sit beside it."""
    return [{"type": _REFERENCE, "tool_name": name} for name in names]


def note_of(message: ChatMessage) -> str:
    """What the model must still read of a result sent as references, or ``""``."""
    return (message.content or "") if (message.tool_reveal or {}).get("notes") else ""


def reference_openai_results(
    oai_messages: list[dict[str, Any]], ordered: Sequence[ChatMessage], references: References
) -> list[dict[str, Any]]:
    """*oai_messages* with the planned results as reference parts; their notes follow
    the run of results as a user message. *ordered* is the transcript the messages were
    built from: its tool results pair with the ``tool`` entries by position, since a
    call id is only unique within its turn."""
    if not references:
        return oai_messages
    results = iter([m for m in ordered if m.role == "tool"])
    out: list[dict[str, Any]] = []
    notes: list[str] = []
    for entry in oai_messages:
        if entry.get("role") != "tool":
            if notes:
                out.append({"role": "user", "content": "\n\n".join(notes)})
                notes = []
            out.append(entry)
            continue
        message = next(results, None)
        if message is not None and (names := references.get(id(message))):
            entry = {**entry, "content": reference_parts(names)}
            if note := note_of(message):
                notes.append(note)
        out.append(entry)
    if notes:
        out.append({"role": "user", "content": "\n\n".join(notes)})
    return out


def referenced_names(oai_messages: Iterable[dict[str, Any]]) -> set[str]:
    """The tools a ``tool`` result of *oai_messages* references."""
    return {
        part["tool_name"]
        for entry in oai_messages
        if entry.get("role") == "tool" and _is_references(entry.get("content"))
        for part in entry["content"]
    }


def defer_referenced_tools(tools: list[dict[str, Any]], oai_messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI function *tools*, those a result of *oai_messages* references deferred."""
    names = referenced_names(oai_messages)
    if not names:
        return tools
    return [{**t, "defer_loading": True} if t.get("function", {}).get("name") in names else t for t in tools]


def mark_last_loaded_tool(tools: list[dict[str, Any]], cache_control: dict[str, Any]) -> None:
    """Put the tools breakpoint on the last tool of the cached prefix, in place."""
    for i in range(len(tools) - 1, -1, -1):
        if not tools[i].get("defer_loading"):
            tools[i] = {**tools[i], "cache_control": cache_control}
            return


def says_references_refused(message: str) -> bool:
    """Whether an API error *message* names a tool reference or a deferred tool."""
    text = message.lower()
    return any(word in text for word in (_REFERENCE, "tool reference", "defer_loading"))


def without_references(params: Mapping[str, Any]) -> dict[str, Any] | None:
    """*params* (Anthropic or OpenAI format) with every tool loaded up front and each
    reference as text, or ``None`` when it carries none."""
    changed = False

    def plain(content: Any) -> Any:
        nonlocal changed
        if _is_references(content):
            changed = True
            names = ", ".join(part["tool_name"] for part in content)
            return f"Loaded tool(s): {names}. You can now call the loaded tools directly."
        if isinstance(content, list):
            return [
                {**block, "content": plain(block.get("content"))}
                if isinstance(block, dict) and block.get("type") == "tool_result"
                else block
                for block in content
            ]
        return content

    messages = [{**m, "content": plain(m["content"])} if "content" in m else m for m in params.get("messages") or []]
    if not changed:
        return None
    tools = [{k: v for k, v in tool.items() if k != "defer_loading"} for tool in params.get("tools") or []]
    return {**params, "messages": messages, "tools": tools}


def remember_refusal(route: str, model: str, reason: str) -> None:
    """Send *model* on *route* today's shape for a while."""
    _refused_until[(route, model)] = time.monotonic() + _REFUSAL_TTL_SECONDS
    logger.warning("Tool references refused (%s, model=%s), sent again without them: %s", route, model, reason[:300])


def _is_references(content: Any) -> bool:
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(part, dict) and part.get("type") == _REFERENCE for part in content)
    )
