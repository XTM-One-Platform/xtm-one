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

"""What an integration adds to the chat: ``/`` commands and ``@`` references.

An integration declares them beside its tools, in the same words whether it is
a custom bundle (``metadata.json``) or a native provider (its
``PROVIDER_CATALOG`` entry)::

    "command_prefix": "flow",
    "chat_commands": [
        {"name": "me", "description": "What waits for me",
         "argument_hint": "[person]",
         "instructions": "List what waits for $ARGUMENTS ...",
         "tools": ["get_filigran_flow_tasks"]}
    ],
    "chat_references": [
        {"kind": "document", "label": "Flow documents",
         "search": {"tool": "list_filigran_flow_documents", "query_argument": "q",
                    "arguments": {"limit": 20}, "items": "items",
                    "id": "id", "title": "title", "subtitle": "type"},
         "resolve": {"tool": "get_filigran_flow_document_text", "id_argument": "document_id"}}
    ]

A command is typed ``/<prefix>:<name> <arguments>``; it is sent as a message,
and the turn reads its instructions in a brief and gets the integration's
tools. A reference is picked from the ``@`` menu (the search tool fills it);
the turn reads the item through the resolve tool. Every tool named must be
one the integration declares. The parsers here never raise on a stored
declaration: a row that does not validate is left out (:func:`declaration_errors`
is what refuses a bundle at import).

Design: ``dev-docs/chat-slash-commands.md`` (Integration commands and references).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

COMMAND_PREFIX_KEY = "command_prefix"
COMMANDS_KEY = "chat_commands"
REFERENCES_KEY = "chat_references"

#: Where a command's arguments go in its instructions.
ARGUMENTS_PLACEHOLDER = "$ARGUMENTS"

_PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_ARGUMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PATH_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$")

MAX_COMMANDS = 30
MAX_REFERENCES = 5
MAX_DESCRIPTION_CHARS = 200
MAX_HINT_CHARS = 60
MAX_LABEL_CHARS = 60
MAX_INSTRUCTIONS_CHARS = 4000
MAX_COMMAND_TOOLS = 20


@dataclass(frozen=True)
class CommandSpec:
    """A ``/`` command as declared: its name without the prefix."""

    name: str
    description: str
    instructions: str
    argument_hint: str = ""
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReferenceSpec:
    """An ``@`` reference kind: how its items are searched and read."""

    kind: str
    label: str
    search_tool: str
    resolve_tool: str
    id_argument: str
    query_argument: str | None = None
    search_arguments: dict[str, Any] = field(default_factory=dict)
    items_path: str | None = None
    id_key: str = "id"
    title_key: str = "title"
    subtitle_key: str | None = None


@dataclass(frozen=True)
class ChatDeclarations:
    prefix: str
    commands: tuple[CommandSpec, ...] = ()
    references: tuple[ReferenceSpec, ...] = ()

    def command(self, name: str) -> CommandSpec | None:
        return next((c for c in self.commands if c.name == name), None)

    def reference(self, kind: str) -> ReferenceSpec | None:
        return next((r for r in self.references if r.kind == kind), None)


def default_prefix(provider: str) -> str:
    """The prefix of an integration that declares none: its provider slug."""
    slug = provider.split(":", 1)[-1].lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", slug).strip("-")[:24].strip("-")
    return slug if _PREFIX_RE.match(slug or "") else "integration"


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return None
    return value.strip()


def _command_errors(row: Any, index: int, tool_names: set[str] | None) -> list[str]:
    where = f"{COMMANDS_KEY}[{index}]"
    if not isinstance(row, dict):
        return [f"{where} must be an object."]
    errors: list[str] = []
    name = row.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        errors.append(f"{where}.name must be lowercase letters, digits and dashes (at most 32).")
    if _text(row.get("description"), MAX_DESCRIPTION_CHARS) is None:
        errors.append(f"{where}.description is required (at most {MAX_DESCRIPTION_CHARS} characters).")
    if _text(row.get("instructions"), MAX_INSTRUCTIONS_CHARS) is None:
        errors.append(f"{where}.instructions is required (at most {MAX_INSTRUCTIONS_CHARS} characters).")
    hint = row.get("argument_hint")
    if hint is not None and (not isinstance(hint, str) or len(hint) > MAX_HINT_CHARS):
        errors.append(f"{where}.argument_hint must be a string of at most {MAX_HINT_CHARS} characters.")
    tools = row.get("tools", [])
    if not isinstance(tools, list) or len(tools) > MAX_COMMAND_TOOLS or not all(isinstance(t, str) for t in tools):
        errors.append(f"{where}.tools must be a list of at most {MAX_COMMAND_TOOLS} tool names.")
    elif tool_names is not None:
        errors.extend(f"{where}.tools names '{t}', a tool the integration does not declare." for t in tools if t not in tool_names)
    return errors


def _reference_errors(row: Any, index: int, tool_names: set[str] | None) -> list[str]:
    where = f"{REFERENCES_KEY}[{index}]"
    if not isinstance(row, dict):
        return [f"{where} must be an object."]
    errors: list[str] = []
    if not isinstance(row.get("kind"), str) or not _KIND_RE.match(row["kind"]):
        errors.append(f"{where}.kind must be lowercase letters, digits, '-' and '_' (at most 32).")
    if _text(row.get("label"), MAX_LABEL_CHARS) is None:
        errors.append(f"{where}.label is required (at most {MAX_LABEL_CHARS} characters).")
    search, resolve = row.get("search"), row.get("resolve")
    if not isinstance(search, dict):
        errors.append(f"{where}.search must be an object.")
    else:
        if not isinstance(search.get("tool"), str):
            errors.append(f"{where}.search.tool is required.")
        elif tool_names is not None and search["tool"] not in tool_names:
            errors.append(f"{where}.search.tool names '{search['tool']}', a tool the integration does not declare.")
        query = search.get("query_argument")
        if query is not None and (not isinstance(query, str) or not _ARGUMENT_RE.match(query)):
            errors.append(f"{where}.search.query_argument must be an argument name.")
        if not isinstance(search.get("arguments", {}), dict):
            errors.append(f"{where}.search.arguments must be an object.")
        for key in ("items", "id", "title", "subtitle"):
            value = search.get(key)
            if value is not None and (not isinstance(value, str) or not _PATH_RE.match(value)):
                errors.append(f"{where}.search.{key} must be a dotted key path.")
    if not isinstance(resolve, dict):
        errors.append(f"{where}.resolve must be an object.")
    else:
        if not isinstance(resolve.get("tool"), str):
            errors.append(f"{where}.resolve.tool is required.")
        elif tool_names is not None and resolve["tool"] not in tool_names:
            errors.append(f"{where}.resolve.tool names '{resolve['tool']}', a tool the integration does not declare.")
        if not isinstance(resolve.get("id_argument"), str) or not _ARGUMENT_RE.match(resolve["id_argument"]):
            errors.append(f"{where}.resolve.id_argument must be an argument name.")
    return errors


def declaration_errors(raw: Any, tool_names: Iterable[str] | None = None) -> list[str]:
    """What is wrong with the chat declarations of *raw* (a bundle's metadata or a
    catalog entry), every tool named checked against *tool_names* when given."""
    if not isinstance(raw, dict):
        return []
    names = set(tool_names) if tool_names is not None else None
    errors: list[str] = []
    prefix = raw.get(COMMAND_PREFIX_KEY)
    if prefix is not None and (not isinstance(prefix, str) or not _PREFIX_RE.match(prefix)):
        errors.append(f"{COMMAND_PREFIX_KEY} must be lowercase letters, digits and dashes (at most 24).")
    commands = raw.get(COMMANDS_KEY)
    if commands is not None:
        if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
            errors.append(f"{COMMANDS_KEY} must be a list of at most {MAX_COMMANDS} commands.")
        else:
            for index, row in enumerate(commands):
                errors.extend(_command_errors(row, index, names))
            declared = [row.get("name") for row in commands if isinstance(row, dict)]
            errors.extend(f"{COMMANDS_KEY} declares '{n}' twice." for n in sorted({n for n in declared if declared.count(n) > 1}))
    references = raw.get(REFERENCES_KEY)
    if references is not None:
        if not isinstance(references, list) or len(references) > MAX_REFERENCES:
            errors.append(f"{REFERENCES_KEY} must be a list of at most {MAX_REFERENCES} reference kinds.")
        else:
            for index, row in enumerate(references):
                errors.extend(_reference_errors(row, index, names))
            kinds = [row.get("kind") for row in references if isinstance(row, dict)]
            errors.extend(f"{REFERENCES_KEY} declares '{k}' twice." for k in sorted({k for k in kinds if kinds.count(k) > 1}))
    return errors


def parse_declarations(raw: Any, provider: str, tool_names: Iterable[str] | None = None) -> ChatDeclarations | None:
    """The valid chat declarations of *raw*, or ``None`` when it declares none."""
    if not isinstance(raw, dict):
        return None
    names = set(tool_names) if tool_names is not None else None
    commands: list[CommandSpec] = []
    seen: set[str] = set()
    raw_commands = raw.get(COMMANDS_KEY)
    for index, row in enumerate(raw_commands[:MAX_COMMANDS] if isinstance(raw_commands, list) else []):
        if _command_errors(row, index, names) or row["name"] in seen:
            continue
        seen.add(row["name"])
        commands.append(
            CommandSpec(
                name=row["name"],
                description=row["description"].strip(),
                instructions=row["instructions"].strip(),
                argument_hint=(row.get("argument_hint") or "").strip(),
                tools=tuple(row.get("tools") or ()),
            )
        )
    references: list[ReferenceSpec] = []
    kinds: set[str] = set()
    raw_references = raw.get(REFERENCES_KEY)
    for index, row in enumerate(raw_references[:MAX_REFERENCES] if isinstance(raw_references, list) else []):
        if _reference_errors(row, index, names) or row["kind"] in kinds:
            continue
        kinds.add(row["kind"])
        search, resolve = row["search"], row["resolve"]
        references.append(
            ReferenceSpec(
                kind=row["kind"],
                label=row["label"].strip(),
                search_tool=search["tool"],
                resolve_tool=resolve["tool"],
                id_argument=resolve["id_argument"],
                query_argument=search.get("query_argument"),
                search_arguments=dict(search.get("arguments") or {}),
                items_path=search.get("items"),
                id_key=search.get("id") or "id",
                title_key=search.get("title") or "title",
                subtitle_key=search.get("subtitle"),
            )
        )
    if not commands and not references:
        return None
    prefix = raw.get(COMMAND_PREFIX_KEY)
    return ChatDeclarations(
        prefix=prefix if isinstance(prefix, str) and _PREFIX_RE.match(prefix) else default_prefix(provider),
        commands=tuple(commands),
        references=tuple(references),
    )


def expand_instructions(instructions: str, arguments: str) -> str:
    """*instructions* with the typed *arguments* in place of ``$ARGUMENTS``, or after them."""
    if ARGUMENTS_PLACEHOLDER in instructions:
        return instructions.replace(ARGUMENTS_PLACEHOLDER, arguments or "(none given)")
    return f"{instructions}\n\nArguments: {arguments}" if arguments else instructions
