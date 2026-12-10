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

"""Where an id the model passes came from, read when a call answers not found (#4559).

The most common cause of a 404 on an agent's own read is an id the model
composed itself (a real id's first characters and an invented rest), not the
module's answer. :func:`unseen_id_hint` compares the UUIDs (STIX ids included)
of a call's arguments with every text the run was given: its instructions,
the person's messages and the earlier tool results. An id found in none of
them is named in a hint put at the head of the error, with the seen ids that
share its first 8 characters.

The hint carries :data:`ID_NOT_SEEN_MARKER`; the friction ledger refuses to
dispose of a tool error carrying it as ``accepted`` or ``platform_acceptable``
(``services/frictions.py``), so the agent's own error stays in friction review.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Any

from app.integrations.http import is_not_found_error

#: The words that mark a not-found answer on an id the run never saw.
ID_NOT_SEEN_MARKER = "id not seen in this run"

#: The roles whose text counts as a source: what the run was given, never what the model wrote.
_SOURCE_ROLES = frozenset({"system", "user", "tool"})

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

#: Bounds: ids named per hint, near matches named per id.
_MAX_IDS = 3
_MAX_NEAR = 3


def _argument_ids(value: Any, depth: int = 0) -> Iterator[str]:
    """Every UUID in an argument value, nested lists and objects included."""
    if depth > 6:
        return
    if isinstance(value, str):
        for match in _UUID.finditer(value):
            yield match.group(0).lower()
    elif isinstance(value, dict):
        for item in value.values():
            yield from _argument_ids(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _argument_ids(item, depth + 1)


def _source_text(messages: Iterable[Any]) -> str:
    return "\n".join(
        str(getattr(m, "content", "") or "") for m in messages if getattr(m, "role", None) in _SOURCE_ROLES
    ).lower()


def unseen_id_hint(arguments: dict[str, Any] | None, messages: Iterable[Any]) -> str | None:
    """The hint for a not-found call whose ids appear in no source of the run, else ``None``."""
    ids = list(dict.fromkeys(_argument_ids(arguments or {})))
    if not ids:
        return None
    sources = _source_text(messages)
    unseen = [i for i in ids if i not in sources][:_MAX_IDS]
    if not unseen:
        return None
    seen_ids = list(dict.fromkeys(m.group(0).lower() for m in _UUID.finditer(sources)))
    parts = []
    for unseen_id in unseen:
        near = [s for s in seen_ids if s[:8] == unseen_id[:8] and s != unseen_id][:_MAX_NEAR]
        line = f"`{unseen_id}`"
        if near:
            line += " (seen with the same first 8 characters: " + ", ".join(f"`{n}`" for n in near) + ")"
        parts.append(line)
    return (
        f"[{ID_NOT_SEEN_MARKER}] The id {'; '.join(parts)} appears in no instruction, message or "
        "earlier tool result of this run, so this not-found answers an id that was not copied "
        "from a source, not the module. Read the id again verbatim from its source before "
        "reporting the entity as missing or unreadable."
    )


def with_unseen_id_hint(content: str, is_error: bool, arguments: dict[str, Any] | None, messages: Iterable[Any]) -> str:
    """*content* with the hint at its head when it is a not-found error on an unseen id.

    The hint goes first so the friction's bounded evidence keeps it; an error
    the loop reads by its ``Error`` prefix keeps that prefix.
    """
    errored = is_error or content.startswith("Error")
    if not errored or not is_not_found_error(content):
        return content
    hint = unseen_id_hint(arguments, messages)
    if hint is None:
        return content
    prefix = "Error: " if not is_error else ""
    return f"{prefix}{hint}\n\n{content}"
