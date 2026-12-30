# SPDX-License-Identifier: Apache-2.0

"""What the HubSpot tools that edit a stored definition share (workflows, forms, marketing emails).

A definition is read, changed by small operations on paths, compared, kept as a
file and written back. Everything the caller does not name stays as it was read.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import httpx

from app.core.redaction import redact_secrets
from app.integrations.file_delivery import PersistFileFn, read_pipe_file
from app.llm.base import FileRef
from app.tools.base import FileContext, ToolDefinition, ToolResult

logger = logging.getLogger(__name__)

BASE_URL = "https://api.hubapi.com"
_DEFINITION_MAX_BYTES = 5 * 1024 * 1024

#: The rate-limited request of ``hubspot.build_tools`` (``safe_request``'s contract).
Request = Callable[..., Awaitable[tuple[httpx.Response | None, str | None]]]


class DefinitionChangeError(ValueError):
    """A change that cannot be applied; its text is for the caller."""


# ── Paths ───────────────────────────────────────────────────────────────────


def segments(path: Any) -> list[str]:
    parts = [p.replace("~1", "/").replace("~0", "~") for p in str(path or "").strip().strip("/").split("/")]
    if not parts or not all(parts):
        raise DefinitionChangeError(f"'{path}' is not a path: write the keys separated by '/', e.g. fields/delta")
    return parts


def _index(part: str, size: int, path: Any) -> int:
    if not part.isdigit() or int(part) >= size:
        raise DefinitionChangeError(f"'{path}': '{part}' is not a position of a list of {size} (positions start at 0)")
    return int(part)


def _descend(root: Any, parts: Sequence[str], path: Any, *, create: bool) -> Any:
    node = root
    for part in parts:
        if isinstance(node, list):
            node = node[_index(part, len(node), path)]
        elif isinstance(node, dict):
            if part not in node:
                if not create:
                    raise DefinitionChangeError(f"'{path}': there is no '{part}'")
                node[part] = {}
            node = node[part]
        else:
            raise DefinitionChangeError(f"'{path}': '{part}' is inside a plain value")
    return node


def set_path(root: Any, path: Any, value: Any) -> None:
    """Set *path* (keys separated by ``/``, ``-`` to append to a list) to *value*."""
    *parents, last = segments(path)
    holder = _descend(root, parents, path, create=True)
    if isinstance(holder, list):
        if last == "-":
            holder.append(copy.deepcopy(value))
        else:
            holder[_index(last, len(holder), path)] = copy.deepcopy(value)
    elif isinstance(holder, dict):
        holder[last] = copy.deepcopy(value)
    else:
        raise DefinitionChangeError(f"'{path}': '{last}' is inside a plain value")


def unset_path(root: Any, path: Any) -> None:
    *parents, last = segments(path)
    holder = _descend(root, parents, path, create=False)
    if isinstance(holder, list):
        del holder[_index(last, len(holder), path)]
    elif isinstance(holder, dict) and last in holder:
        del holder[last]
    else:
        raise DefinitionChangeError(f"'{path}': there is no '{last}'")


def apply_changes(root: dict[str, Any], op: Mapping[str, Any], protected: Mapping[str, str]) -> None:
    """Apply the ``set`` and ``unset`` of *op*; *protected* says why a first key is not set this way."""
    to_set, to_unset = op.get("set") or {}, op.get("unset") or []
    if not isinstance(to_set, dict) or not isinstance(to_unset, list) or not (to_set or to_unset):
        raise DefinitionChangeError("pass set (an object of path to value) and/or unset (a list of paths)")
    for path in [*to_set, *to_unset]:
        reason = protected.get(segments(path)[0])
        if reason:
            raise DefinitionChangeError(f"'{path}' is not changed this way: {reason}")
    for path, value in to_set.items():
        set_path(root, path, value)
    for path in to_unset:
        unset_path(root, path)


def run_operations(
    definition: Mapping[str, Any],
    operations: Any,
    known: Mapping[str, Callable[[dict[str, Any], Mapping[str, Any]], None]],
) -> dict[str, Any]:
    """A copy of *definition* with *operations* applied in order; *definition* is untouched."""
    if not isinstance(operations, list) or not operations:
        raise DefinitionChangeError("operations must be a list with at least one operation")
    changed: dict[str, Any] = copy.deepcopy(dict(definition))
    for number, op in enumerate(operations, start=1):
        name = str(op.get("op") or "") if isinstance(op, Mapping) else ""
        run = known.get(name)
        if run is None:
            raise DefinitionChangeError(f"operation {number}: op must be one of {', '.join(known)}")
        try:
            run(changed, op)
        except DefinitionChangeError as exc:
            raise DefinitionChangeError(f"operation {number} ({name}): {exc}") from None
    return changed


# ── Differences ─────────────────────────────────────────────────────────────


def shown_value(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = f"'{text}'" if isinstance(value, str) else text
    return text if len(text) <= 300 else f"{text[:300]}... ({len(text)} characters)"


def diff(before: Any, after: Any, path: str, out: list[str]) -> None:
    """Append to *out* one line per place where *before* and *after* differ."""
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in dict.fromkeys([*before, *after]):
            here = f"{path}/{key}" if path else str(key)
            if key not in after:
                out.append(f"- {here}: {shown_value(before[key])} removed")
            elif key not in before:
                out.append(f"- {here}: {shown_value(after[key])} added")
            else:
                diff(before[key], after[key], here, out)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for n, (old, new) in enumerate(zip(before, after, strict=True)):
            diff(old, new, f"{path}/{n}", out)
    else:
        out.append(f"- {path}: {shown_value(before)} -> {shown_value(after)}")


# ── Answers and arguments ───────────────────────────────────────────────────


def refuse(text: str) -> ToolResult:
    return ToolResult(tool_call_id="", content=text, is_error=True)


def refuse_kept(text: str, kept: str, ref: FileRef) -> ToolResult:
    """A write that failed or whose outcome is unknown, with the definition kept before it."""
    return ToolResult(tool_call_id="", content=f"{text}\n{kept}", is_error=True, files=[ref])


def body_of(resp: httpx.Response | None) -> dict[str, Any]:
    if resp is None:
        return {}
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def rows_of(data: Mapping[str, Any], key: str = "results") -> list[dict[str, Any]]:
    return [r for r in data.get(key) or [] if isinstance(r, dict)]


def error_details(resp: httpx.Response | None) -> str:
    """HubSpot's own words on a refusal, whole: its message, then each error with the field it names."""
    body = body_of(resp)
    parts = [str(body.get("message") or "")]
    for error in rows_of(body, "errors"):
        context = error.get("context")
        where = [str(error["in"])] if error.get("in") else []
        if isinstance(context, Mapping):
            where += [f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in context.items()]
        parts.append(str(error.get("message") or "") + (f" ({'; '.join(where)})" if where else ""))
    context = body.get("context")
    if isinstance(context, Mapping):
        parts += [f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in context.items()]
    return redact_secrets(" | ".join(p for p in dict.fromkeys(parts) if p))


def given(value: Any, kind: type, argument: str) -> Any:
    """*value* as a *kind* (a JSON text is read), ``None`` when absent; raises naming *argument*."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise DefinitionChangeError(f"{argument} is not valid JSON") from None
    if not isinstance(value, kind):
        raise DefinitionChangeError(f"{argument} must be {'a list' if kind is list else 'an object'}")
    return value


async def definition_from_file(file_context: FileContext | None, file_id: str, what: str) -> str:
    """The text of the kept definition *file_id*; *what* names the object (``workflow``, ``form``)."""
    piped = await read_pipe_file(file_context, file_id, max_bytes=_DEFINITION_MAX_BYTES, target=f"HubSpot {what}s")
    if isinstance(piped, str):
        raise DefinitionChangeError(piped.removeprefix("Error: ").rstrip("."))
    try:
        return piped[0].decode()
    except UnicodeDecodeError:
        raise DefinitionChangeError(f"the file is not a {what} definition in JSON") from None


async def keep_definition(
    persist: PersistFileFn | None, definition: Mapping[str, Any], name: str
) -> tuple[FileRef | None, str, str]:
    """Keep *definition* as the file *name*: the file, the sentence that names it, and an error."""
    data = json.dumps(definition, ensure_ascii=False, indent=2).encode()
    stored = None
    if persist is not None:
        try:
            stored = await persist(name, data, "application/json")
        except Exception as exc:
            logger.warning("HubSpot definition not kept: %s", type(exc).__name__)
            return None, "", "Error: the current definition could not be kept as a file, so nothing was written."
    ref = stored or FileRef.from_bytes(data=data, filename=name, content_type="application/json")
    alone = "" if stored else " (for this run only: this session stores no file)"
    return ref, f"The definition before the change is kept as {name}, file_id {ref.file_id}{alone}.", ""


# ── Tool definitions ────────────────────────────────────────────────────────


def tool(
    source: str,
    name: str,
    effects: Any,
    description: str,
    properties: Mapping[str, Any],
    required: Sequence[str] = (),
    **options: Any,
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        effects=effects,
        description=description,
        input_schema={"type": "object", "properties": dict(properties), "required": list(required)},
        source=source,
        priority=1,
        **options,
    )
