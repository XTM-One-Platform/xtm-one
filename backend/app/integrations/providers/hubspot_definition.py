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
from difflib import SequenceMatcher
from typing import Any

import httpx

from app.core.redaction import redact_secrets
from app.integrations.file_delivery import PersistFileFn, read_pipe_file
from app.integrations.http import required_scopes
from app.llm.base import FileRef
from app.tools.base import FileContext, ToolDefinition, ToolResult

logger = logging.getLogger(__name__)

BASE_URL = "https://api.hubapi.com"
_DEFINITION_MAX_BYTES = 5 * 1024 * 1024
#: The longest value a difference shows whole.
_SHOWN_MAX = 300
#: Of a long text that changed: the unchanged lines around a change, and the most lines shown.
_CONTEXT_LINES = 2
_CHANGED_LINES_MAX = 120
_LINE_MAX = 600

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


def text_at(root: Any, path: Any) -> tuple[Any, Any, str]:
    """The text at *path*, after what holds it and its key there."""
    *parents, last = segments(path)
    holder = _descend(root, parents, path, create=False)
    value = _descend(holder, [last], path, create=False)
    if not isinstance(value, str):
        raise DefinitionChangeError(f"'{path}' is not a text")
    return holder, int(last) if isinstance(holder, list) else last, value


def exact_texts(op: Mapping[str, Any]) -> tuple[str, str]:
    """The ``find`` and ``replace`` of an operation that replaces an exact text."""
    find, new = op.get("find"), op.get("replace")
    if not isinstance(find, str) or not find or not isinstance(new, str):
        raise DefinitionChangeError("pass find, the exact text to replace, and replace")
    return find, new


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


def shown_value(value: Any, size: int = _SHOWN_MAX) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = f"'{text}'" if isinstance(value, str) else text
    return clipped(text, size)


def clipped(text: str, size: int) -> str:
    return text if len(text) <= size else f"{text[:size]}... ({len(text)} characters)"


def around(old: str, new: str) -> tuple[str, str]:
    """The part of two texts that differs, with a few words around it."""
    if max(len(old), len(new)) <= 200:
        return old, new
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    end = 0
    while end < min(len(old), len(new)) - start and old[-1 - end] == new[-1 - end]:
        end += 1
    left, right = max(0, start - 40), max(0, end - 40)
    cut = [f"{'...' if left else ''}{t[left : len(t) - right]}{'...' if right else ''}" for t in (old, new)]
    return cut[0], cut[1]


def changed_lines(old: str, new: str) -> str:
    """What differs between two long texts: the lines that changed, with a little context."""
    before, after = old.split("\n"), new.split("\n")
    lines: list[str] = []
    for group in SequenceMatcher(None, before, after).get_grouped_opcodes(_CONTEXT_LINES):
        lines.append(f"  line {group[0][1] + 1}:")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [f"      {clipped(line, _SHOWN_MAX)}" for line in before[i1:i2]]
                continue
            was, now = before[i1:i2], after[j1:j2]
            if len(was) == len(now):
                pairs = [around(a, b) for a, b in zip(was, now, strict=True)]
                was, now = [a for a, _ in pairs], [b for _, b in pairs]
            lines += [f"    - {clipped(line, _LINE_MAX)}" for line in was]
            lines += [f"    + {clipped(line, _LINE_MAX)}" for line in now]
    if len(lines) > _CHANGED_LINES_MAX:
        lines[_CHANGED_LINES_MAX:] = [f"  ... ({len(lines) - _CHANGED_LINES_MAX} more lines)"]
    return "\n".join([f"text changed ({len(old)} -> {len(new)} characters)", *lines])


def diff(
    before: Any,
    after: Any,
    path: str,
    out: list[str],
    unordered: frozenset[str] = frozenset(),
    whole: int = _SHOWN_MAX,
) -> None:
    """Append to *out* one entry per place where *before* and *after* differ.

    The order of a list held by one of the *unordered* keys means nothing. *whole* is
    the longest value shown whole when a key is added or removed.
    """
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in dict.fromkeys([*before, *after]):
            here = f"{path}/{key}" if path else str(key)
            if key not in after:
                out.append(f"- {here}: {shown_value(before[key], whole)} removed")
            elif key not in before:
                out.append(f"- {here}: {shown_value(after[key], whole)} added")
            else:
                diff(before[key], after[key], here, out, unordered, whole)
    elif isinstance(before, list) and isinstance(after, list) and path.rpartition("/")[2] in unordered:
        for word, items in (
            ("removed", [i for i in before if i not in after]),
            ("added", [i for i in after if i not in before]),
        ):
            if items:
                out.append(f"- {path}: {shown_value(items)} {word}")
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for n, (old, new) in enumerate(zip(before, after, strict=True)):
            diff(old, new, f"{path}/{n}", out, unordered, whole)
    elif isinstance(before, str) and isinstance(after, str) and before and after and _long(before, after):
        out.append(f"- {path}: {changed_lines(before, after)}")
    else:
        out.append(f"- {path}: {shown_value(before)} -> {shown_value(after)}")


def _long(*texts: str) -> bool:
    return any(len(text) > _SHOWN_MAX for text in texts)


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


#: Per item id, the workflows that name it, and an error (``HubSpotWorkflows.used_by``).
UsedBy = Callable[[httpx.AsyncClient, Sequence[str]], Awaitable[tuple[dict[str, list[str]], str]]]


async def workflow_lines(used_by: UsedBy | None, client: httpx.AsyncClient, item_id: str) -> list[str]:
    """The workflows that use a form or an email, in words."""
    if used_by is None:
        return ["Workflows that use it: not looked up, workflows are outside this agent's object types."]
    found, err = await used_by(client, [item_id])
    lines = found.get(item_id) or []
    note = f" Not all workflows were read ({' '.join(err.split())[:300]})." if err else ""
    if not lines:
        return [f"Workflows that use it: none found.{note}"]
    return [f"Workflows that use it:{note}", *(f"- {line}" for line in lines)]


class StoredObjects:
    """The requests of the tools of one kind of stored object (``form``, ``marketing email``)."""

    what = ""
    path = ""
    scopes = ""

    def __init__(
        self,
        request: Request,
        *,
        headers: Mapping[str, str],
        used_by: UsedBy | None,
        persist_file_fn: PersistFileFn | None,
    ) -> None:
        self._request = request
        self._headers = dict(headers)
        self._used_by = used_by
        self._persist = persist_file_fn

    async def _call(
        self, client: httpx.AsyncClient, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        """A request whose failed response is handed back, for :meth:`_explain`."""
        kwargs.setdefault("expected_statuses", set())
        return await self._request(
            client, method, f"{BASE_URL}{self.path}{path}", "HubSpot", action, headers=self._headers, **kwargs
        )

    def _explain(self, resp: httpx.Response | None, err: str, item_id: str = "") -> str:
        """*err* with HubSpot's whole answer, telling an unknown object and a missing scope apart."""
        words = error_details(resp)
        status = resp.status_code if resp is not None else 0
        if status == 404 and item_id:
            return (
                f"Error: HubSpot has no {self.what} {item_id} in this account: it was deleted, or the id is from "
                f"another account. HubSpot: {words or 'not found'}"
            )
        if status == 403 and resp is not None and not required_scopes(resp):
            err = f"{err} The private app scope is {self.scopes}."
        return err if not words or words in err else f"{err} HubSpot: {words}"

    async def _get(self, client: httpx.AsyncClient, item_id: str, tail: str = "") -> tuple[dict[str, Any], str]:
        resp, err = await self._call(client, "get", f"/{item_id}{tail}", f"read {self.what} {item_id}")
        if err:
            return {}, self._explain(resp, err, item_id)
        data = body_of(resp)
        if not data.get("id"):
            return {}, f"Error: HubSpot answered {self.what} {item_id} without a definition."
        return data, ""

    async def _uses(self, client: httpx.AsyncClient, item_id: str) -> list[str]:
        return await workflow_lines(self._used_by, client, item_id)

    def _moved(self, item: Mapping[str, Any], expected: Any) -> str:
        """The refusal when *item* is no longer as it was at *expected* (its ``updatedAt``), else ``""``."""
        wanted = str(expected or "").strip()
        if not wanted or wanted == str(item.get("updatedAt") or ""):
            return ""
        return (
            f"Error: {self.what} {item.get('id')} changed in HubSpot: it was updated at {item.get('updatedAt')}, not "
            f"{wanted}. Nothing was written. Read it again, then make the change on what it is now."
        )

    @staticmethod
    def _unknown(resp: httpx.Response | None) -> bool:
        """Whether a failed write may still have been applied."""
        return resp is None or resp.status_code >= 500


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
