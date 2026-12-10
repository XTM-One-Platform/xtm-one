# SPDX-License-Identifier: Apache-2.0

"""A clear name for every OpenAEV copy XTM One makes (#4584).

OpenAEV's duplicate endpoints (scenario, simulation, inject, atomic test,
payload, phishing template, threat arsenal action) name the copy after its
original with a trailing ``(duplicate)``. Operators then meet several objects
with the same name and no way to tell why each exists. Every tool that
duplicates renames the copy right after the duplicate with
:func:`copy_name`: ``<original> - <purpose> <short ref> <YYYY-MM-DD>``, the
``(duplicate)`` suffix stripped, unique among the siblings the caller read.
The purpose says why the copy was made (``sample``, ``validation``,
``retest``, ``edit``, ``copy`` by default); the short ref is the first eight
characters of the copy's own id, so two copies made the same day never share
a name.

Pure helpers only: each tool writes the name with its own full-body update.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime
from typing import Any

#: The suffix OpenAEV's duplicate endpoints append (any case; a copy of a copy stacks it).
DUPLICATE_SUFFIX_RE = re.compile(r"\s*\(duplicate\)\s*$", re.IGNORECASE)
#: The purpose of a copy whose caller named none.
DEFAULT_PURPOSE = "copy"
#: What a purpose may hold: words, digits, spaces, dots and dashes.
_PURPOSE_STRIP = re.compile(r"[^\w .-]+")
#: Longest purpose kept in a name.
MAX_PURPOSE = 40
#: The sentence the duplicate actions of the OpenAEV tools carry in their description.
NAMING_RULE = " A copy is renamed '<name> - <copy_purpose> <id8> <date>', never '(duplicate)'."
#: The parameter every duplicating tool takes for the purpose.
PURPOSE_PARAM: dict[str, Any] = {"type": "string", "description": "duplicate: why (retest, edit...)."}

#: ``() -> (stored copy, error)``: the tool's own read of the copy.
CopyReader = Callable[[], Awaitable[tuple[Any, str | None]]]
#: ``(stored copy, name) -> error or None``: the tool's own full-body write of the copy's name.
NameWriter = Callable[[dict[str, Any], str], Awaitable[str | None]]
#: ``base name -> sibling names``: the names a new name must not take (a search by the base).
SiblingReader = Callable[[str], Awaitable[Iterable[object]]]


def has_duplicate_suffix(name: object) -> bool:
    """Whether *name* still ends in OpenAEV's ``(duplicate)``."""
    return isinstance(name, str) and bool(DUPLICATE_SUFFIX_RE.search(name))


def strip_duplicate_suffix(name: object) -> str:
    """*name* without every trailing ``(duplicate)``, trimmed."""
    if not isinstance(name, str):
        return ""
    out = name
    while DUPLICATE_SUFFIX_RE.search(out):
        out = DUPLICATE_SUFFIX_RE.sub("", out)
    return out.strip()


def clean_purpose(purpose: object) -> str:
    """The purpose as written in a name: lower case, plain characters, :data:`DEFAULT_PURPOSE` when empty."""
    text = " ".join(_PURPOSE_STRIP.sub(" ", str(purpose or "")).split()).lower()[:MAX_PURPOSE].strip()
    return text or DEFAULT_PURPOSE


def short_ref(ref: object) -> str:
    """The first eight characters of an id, its dashes dropped."""
    return str(ref or "").strip().replace("-", "")[:8]


def unique_name(base: str, taken: Iterable[object]) -> str:
    """*base* when no sibling holds it (any case), else the first free ``base (N)``, N from 2."""
    lowered = {str(t).strip().lower() for t in taken if isinstance(t, str)}
    if base.strip().lower() not in lowered:
        return base
    n = 2
    while f"{base} ({n})".lower() in lowered:
        n += 1
    return f"{base} ({n})"


def copy_name(
    original: object,
    purpose: object = DEFAULT_PURPOSE,
    ref: object = "",
    *,
    today: date | None = None,
    taken: Iterable[object] = (),
) -> str:
    """``<original> - <purpose> <short ref> <YYYY-MM-DD>``, ``(duplicate)`` stripped, unique among *taken*."""
    base = strip_duplicate_suffix(original) or "Copy"
    parts = [clean_purpose(purpose)]
    ref_text = short_ref(ref)
    if ref_text:
        parts.append(ref_text)
    parts.append((today or datetime.now(UTC).date()).isoformat())
    return unique_name(f"{base} - {' '.join(parts)}", taken)


def names_of(payload: Any, field: str) -> set[str]:
    """The *field* values of a list or page answer (a search, a list), empty when unread."""
    rows = payload.get("content") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return set()
    return {str(r[field]) for r in rows if isinstance(r, dict) and isinstance(r.get(field), str) and r[field]}


def json_of(resp: Any) -> Any:
    """The JSON body of an OpenAEV answer, ``None`` when it holds none."""
    if resp is None:
        return None
    try:
        return resp.json()
    except (ValueError, json.JSONDecodeError, AttributeError):
        return None


async def rename_copy(
    read: CopyReader,
    write: NameWriter,
    name_field: str,
    *,
    purpose: object,
    ref: object,
    siblings: SiblingReader | None = None,
    today: date | None = None,
) -> tuple[str, str | None]:
    """Read the copy, write :func:`copy_name` over its *name_field*; ``(name, error)``, the error ``None`` once written.

    *siblings* answers the names already taken for the base name (a search); an unread search
    takes nothing, the short ref keeping the name distinct. Never raises: a failed rename leaves
    the copy as OpenAEV named it and the error says why.
    """
    try:
        current, err = await read()
    except Exception as exc:  # a rename never fails the duplicate itself
        return "", f"{type(exc).__name__}: {exc}"
    if err or not isinstance(current, dict) or not current:
        return "", err or "the copy could not be read"
    taken: Iterable[object] = ()
    if siblings is not None:
        try:
            taken = list(await siblings(strip_duplicate_suffix(current.get(name_field))))
        except Exception:
            taken = ()
    name = copy_name(current.get(name_field), purpose, ref, today=today, taken=taken)
    try:
        err = await write(current, name)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    return name, err


def copy_answer(kind: str, copy_id: object, name: str, err: str | None) -> str:
    """The duplicate's answer: the copy's id and the name it now carries, or why the rename failed."""
    if not err and name:
        return f"Duplicated {kind} - new id: {copy_id}, named '{name}'."
    target = f" to '{name}'" if name else ""
    return (
        f"Duplicated {kind} - new id: {copy_id}. The rename{target} failed ({err}): it still carries "
        "OpenAEV's '(duplicate)' name; rename it before anyone reads it."
    )


__all__ = [
    "DEFAULT_PURPOSE",
    "DUPLICATE_SUFFIX_RE",
    "NAMING_RULE",
    "PURPOSE_PARAM",
    "CopyReader",
    "NameWriter",
    "SiblingReader",
    "clean_purpose",
    "copy_answer",
    "copy_name",
    "has_duplicate_suffix",
    "json_of",
    "names_of",
    "rename_copy",
    "short_ref",
    "strip_duplicate_suffix",
    "unique_name",
]
