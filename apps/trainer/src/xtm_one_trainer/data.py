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

"""Training data: the JSONL files the platform builds from a dataset version.

SFT rows are conversational, ``{"messages": [{"role", "content"}, ...]}``,
the last message the assistant's answer. DPO rows are
``{"prompt": [...messages], "chosen": [assistant], "rejected": [assistant]}``.
Both are the shapes TRL reads directly; the tokenizer's own chat template
turns them into tokens, so no per-model template table is needed.

An SFT row may also be a **trajectory**: a whole agent run in the OpenAI chat
shape, with the tools the agent had (``tools``), the assistant's tool calls
(``tool_calls``) and each tool's result (role ``tool``, ``tool_call_id``):

    {"messages": [{"role": "system", "content": "..."},
                  {"role": "user", "content": "..."},
                  {"role": "assistant", "content": "", "tool_calls": [
                      {"id": "c1", "type": "function",
                       "function": {"name": "lookup", "arguments": {"q": "x"}}}]},
                  {"role": "tool", "tool_call_id": "c1", "content": "..."},
                  {"role": "assistant", "content": "the answer"}],
     "tools": [{"type": "function",
                "function": {"name": "lookup", "description": "...", "parameters": {...}}}]}

``arguments`` is a JSON object, or the JSON text of one as the OpenAI wire
form sends it. Every call is answered by its tool result before the next turn,
and the last message is the assistant's: its answer, or, for a run a tool's
result ended (the tool's output was the run's answer), the turn that calls
that tool, with no result after it. ``trajectories.py`` turns such a row into
tokens and trains on the assistant turns only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROLES = ("system", "user", "assistant")
#: A trajectory row also holds tool results.
TRAJECTORY_ROLES = (*ROLES, "tool")
ROWS_KINDS = ("single_turn", "trajectory")


class DataError(ValueError):
    """A training file the trainer refuses, naming the line."""


def _check_messages(value: Any, where: str, *, last_role: str | None = None) -> None:
    if not isinstance(value, list) or not value:
        raise DataError(f"{where}: a non-empty list of messages is required")
    for i, message in enumerate(value):
        if not isinstance(message, dict):
            raise DataError(f"{where}[{i}]: a message object is required")
        if message.get("role") not in ROLES:
            raise DataError(f"{where}[{i}]: role must be one of {', '.join(ROLES)}")
        if not isinstance(message.get("content"), str):
            raise DataError(f"{where}[{i}]: content must be a string")
    if last_role and value[-1]["role"] != last_role:
        raise DataError(f"{where}: the last message must be the {last_role}'s")


def is_trajectory(row: Any) -> bool:
    """Whether an SFT row carries tool definitions, a tool call or a tool result."""
    if not isinstance(row, dict):
        return False
    if row.get("tools"):
        return True
    messages = row.get("messages")
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(message, dict) and (message.get("role") == "tool" or message.get("tool_calls"))
        for message in messages
    )


def call_arguments(value: Any) -> dict[str, Any] | None:
    """A tool call's arguments as an object, from the object or its JSON text; ``None`` when neither."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value) if value.strip() else {}
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _check_tools(value: Any, where: str) -> set[str]:
    """The names of a row's tool definitions, each checked."""
    if value is None:
        return set()
    if not isinstance(value, list):
        raise DataError(f"{where}: a list of tool definitions is required")
    names: set[str] = set()
    for i, tool in enumerate(value):
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict) or tool.get("type", "function") != "function":
            raise DataError(f"{where}[{i}]: a function tool ({{'type': 'function', 'function': ...}}) is required")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise DataError(f"{where}[{i}]: the function needs a name")
        if name in names:
            raise DataError(f"{where}[{i}]: the tool {name!r} is defined twice")
        if function.get("parameters") is not None and not isinstance(function["parameters"], dict):
            raise DataError(f"{where}[{i}]: parameters must be a JSON schema object")
        names.add(name)
    return names


def _check_tool_calls(value: Any, where: str, tools: set[str]) -> list[str]:
    """The ids of an assistant turn's tool calls, each checked.

    An id names a call within its turn only: a later turn may use it again, as
    some providers do, and its results still pair with the turn before them.
    """
    if not isinstance(value, list) or not value:
        raise DataError(f"{where}: a non-empty list of tool calls is required")
    ids: list[str] = []
    for i, call in enumerate(value):
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or call.get("type", "function") != "function":
            raise DataError(f"{where}[{i}]: a function call ({{'id', 'type': 'function', 'function'}}) is required")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id:
            raise DataError(f"{where}[{i}]: the call needs an id")
        if call_id in ids:
            raise DataError(f"{where}[{i}]: the call id {call_id!r} is used twice in the turn")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise DataError(f"{where}[{i}]: the function needs a name")
        if name not in tools:
            raise DataError(f"{where}[{i}]: the tool {name!r} is not among the row's tools")
        if call_arguments(function.get("arguments")) is None:
            raise DataError(f"{where}[{i}]: arguments must be a JSON object, or the JSON text of one")
        ids.append(call_id)
    return ids


def check_trajectory(row: dict[str, Any], where: str) -> None:
    """A trajectory row: every tool call answered once, before the next turn.

    The calls of the last turn are the exception: a run a tool's result ended
    stops on the turn that calls it.
    """
    tools = _check_tools(row.get("tools"), f"{where}.tools")
    messages = row.get("messages")
    where = f"{where}.messages"
    if not isinstance(messages, list) or not messages:
        raise DataError(f"{where}: a non-empty list of messages is required")
    pending: list[str] = []
    for i, message in enumerate(messages):
        at = f"{where}[{i}]"
        if not isinstance(message, dict):
            raise DataError(f"{at}: a message object is required")
        role = message.get("role")
        if role not in TRAJECTORY_ROLES:
            raise DataError(f"{at}: role must be one of {', '.join(TRAJECTORY_ROLES)}")
        content = message.get("content")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise DataError(f"{at}: tool_call_id must answer a call of the assistant turn before it, once")
            pending.remove(call_id)
            if not isinstance(content, str):
                raise DataError(f"{at}: content must be a string")
            continue
        if pending:
            raise DataError(f"{at}: the tool call {pending[0]!r} has no result before this message")
        if role == "assistant" and message.get("tool_calls"):
            if content is not None and not isinstance(content, str):
                raise DataError(f"{at}: content must be a string or null")
            pending = _check_tool_calls(message["tool_calls"], f"{at}.tool_calls", tools)
        elif not isinstance(content, str):
            raise DataError(f"{at}: content must be a string")
    if messages[-1]["role"] != "assistant":
        raise DataError(f"{where}: the last message must be the assistant's: its answer, or the tool calls the run ends on")


def check_row(row: Any, method: str, where: str) -> None:
    if not isinstance(row, dict):
        raise DataError(f"{where}: a JSON object is required")
    if method == "sft":
        if is_trajectory(row):
            check_trajectory(row, where)
        else:
            _check_messages(row.get("messages"), f"{where}.messages", last_role="assistant")
    elif method == "dpo":
        _check_messages(row.get("prompt"), f"{where}.prompt", last_role="user")
        _check_messages(row.get("chosen"), f"{where}.chosen", last_role="assistant")
        _check_messages(row.get("rejected"), f"{where}.rejected", last_role="assistant")
    else:
        raise DataError(f"unknown method {method!r}")


def rows_kind(rows: list[dict[str, Any]], method: str) -> str:
    """``trajectory`` when an SFT file holds one such row: the whole file then trains that way."""
    return "trajectory" if method == "sft" and any(is_trajectory(row) for row in rows) else "single_turn"


def read_numbered_rows(path: str | Path, method: str) -> list[tuple[int, dict[str, Any]]]:
    """Every row of a JSONL file with its line number, each checked; a blank line is skipped."""
    rows: list[tuple[int, dict[str, Any]]] = []
    try:
        handle = Path(path).open(encoding="utf-8")
    except OSError as exc:
        raise DataError(f"cannot read {path}: {exc}") from exc
    with handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise DataError(f"{path}:{number}: invalid JSON ({exc})") from exc
            check_row(row, method, f"{path}:{number}")
            rows.append((number, row))
    if not rows:
        raise DataError(f"{path}: no rows")
    return rows


def read_rows(path: str | Path, method: str) -> list[dict[str, Any]]:
    """Every row of a JSONL file, each checked; a blank line is skipped."""
    return [row for _number, row in read_numbered_rows(path, method)]
