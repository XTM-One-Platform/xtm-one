"""One OpenCTI background task for a bulk change (xtm-one #4531).

``create_opencti_background_task`` wraps OpenCTI's own mass operation, the one
the UI launches from a list toolbar: ``queryTaskAdd`` for every object a
FilterGroup matches (a QUERY task) or ``listTaskAdd`` for a list of ids (a LIST
task), scope ``KNOWLEDGE``, with one or more actions (add, remove or replace a
marking, a label, an author, an assignee, a status or an attribute; delete;
share or unshare with organizations). OpenCTI's task manager then applies them
in the background, so a change to 1,500 objects is one call instead of 1,500.

* Markings are resolved by internal id, STIX id or definition name
  (``markings.resolve_markings``) and labels by id, STIX id or value (the lookup
  ``add_opencti_label`` uses); an unknown one refuses the call before any task
  is created.
* An ``ADD`` of an ordered marking (TLP, PAP) raises: the task also removes
  the lower markings of that type, so an object never holds two levels
  (#4958). That paired removal narrows who sees the data and needs no
  approval.
* A destructive action (``DELETE``, or ``REMOVE`` / ``REPLACE`` of markings)
  takes the approval path of ``merge_opencti_entities``: an interactive run
  previews the objects matched and runs on ``confirm``; an autonomous run needs
  the human approval of THIS task (its action code) and is refused without
  human-in-the-loop.
* The tool is a knowledge mutation: it is draft-gated like the per-object
  writes (``_common._DRAFT_REQUIRED_TOOLS``), and OpenCTI records the draft on
  the task (``draft_context``) so the task applies its changes in that draft.
* The answer is OpenCTI's own read-back of the task (id, expected count);
  ``list_opencti_background_tasks`` then reports its progress and errors.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Final

from app.tools.base import (HITL_APPROVAL_KEYWORD, CallableToolExecutor,
                            ToolDefinition)

from ._common import _client, _graphql
from .knowledge import (_LABEL_BY_NAME_QUERY, _LABEL_BY_VALUE_QUERY,
                        _LABEL_ID_RE, _label_identity, _match_label)
from .markings import (ORDERED_MARKING_TYPES, fetch_markings, ordered_raise,
                       resolve_markings)
from .workflow import describe_resolution, resolve_status_names

logger = logging.getLogger(__name__)

_SOURCE = "integration:opencti"
TOOL_NAME: Final = "create_opencti_background_task"

#: The action types the tool sends; OpenCTI has more (merge, promote, rescan...).
ACTION_TYPES: Final = ("ADD", "REMOVE", "REPLACE", "DELETE", "SHARE", "UNSHARE")
#: The ids one LIST task takes; a larger set is a QUERY task on a filter.
MAX_IDS: Final = 5000

#: Field names an agent may write -> (OpenCTI task field, context type). Any
#: other field is an attribute (``confidence``, ``x_opencti_score``, ...).
_RELATION_FIELDS: Final[dict[str, str]] = {
    "object-marking": "object-marking",
    "objectmarking": "object-marking",
    "marking": "object-marking",
    "markings": "object-marking",
    "object-label": "object-label",
    "objectlabel": "object-label",
    "label": "object-label",
    "labels": "object-label",
    "created-by": "created-by",
    "createdby": "created-by",
    "author": "created-by",
    "object-assignee": "object-assignee",
    "objectassignee": "object-assignee",
    "assignee": "object-assignee",
    "object-participant": "object-participant",
    "objectparticipant": "object-participant",
    "participant": "object-participant",
}
_ATTRIBUTE_ALIASES: Final[dict[str, str]] = {"status": "x_opencti_workflow_id", "workflow": "x_opencti_workflow_id"}

_TASK_FIELDS = "id type completed task_expected_number task_processed_number created_at"
_QUERY_TASK_MUTATION: Final = (
    "mutation CreateQueryTask($input: QueryTaskAddInput!) { queryTaskAdd(input: $input) { " + _TASK_FIELDS + " } }"
)
_LIST_TASK_MUTATION: Final = (
    "mutation CreateListTask($input: ListTaskAddInput!) { listTaskAdd(input: $input) { " + _TASK_FIELDS + " } }"
)
_COUNT_QUERY: Final = (
    "query BackgroundTaskCount($filters: FilterGroup, $search: String) {"
    " stixCoreObjectsNumber(filters: $filters, search: $search) { count } }"
)

Gql = Callable[[str, dict[str, Any] | None], Awaitable[tuple[dict[str, Any], str | None]]]
ApprovalFn = Callable[[str], Awaitable[bool]]


def action_code(target: dict[str, Any], actions: list[dict[str, Any]]) -> str:
    """Short stable code of one exact task: its target and its actions.

    A human's approval authorises THAT task: an approval to delete what one
    filter matches cannot be replayed for another filter or another action.
    """
    payload = json.dumps({"target": target, "actions": actions}, sort_keys=True, default=str)
    return "T-" + hashlib.sha256(payload.encode()).hexdigest()[:8].upper()


def _strings(value: Any) -> list[str]:
    """A list of non-empty strings from a list or a single string."""
    items = [value] if isinstance(value, str) else list(value or []) if isinstance(value, list | tuple) else []
    return [str(v).strip() for v in items if str(v).strip()]


def _field(raw: Any) -> tuple[str, str]:
    """The OpenCTI task field and its context type for the field an agent named."""
    name = str(raw or "").strip()
    key = name.lower().replace("_", "").replace(" ", "")
    if key in _RELATION_FIELDS:
        return _RELATION_FIELDS[key], "RELATION"
    return _ATTRIBUTE_ALIASES.get(name.lower(), name), "ATTRIBUTE"


def is_destructive(action: dict[str, Any]) -> bool:
    """A deletion, or the removal of markings (which widens who sees the data)."""
    kind = action.get("type")
    field = (action.get("context") or {}).get("field")
    return kind == "DELETE" or (kind in ("REMOVE", "REPLACE") and field == "object-marking")


async def _resolve_labels(gql: Gql, refs: list[str]) -> tuple[list[str], str | None]:
    """The label ids *refs* name (id, STIX id or value); an error names the unknown ones."""
    ids: list[str] = []
    missing: list[str] = []
    for ref in refs:
        data, err = await gql(_LABEL_BY_NAME_QUERY, {"id": ref})
        if err:
            return [], f"Error: could not read the label {ref!r}: {err} Nothing was created."
        label = (data or {}).get("label")
        found: dict[str, Any] | None = None
        if (
            isinstance(label, dict)
            and label.get("id")
            and (
                label.get("id") == ref
                or _LABEL_ID_RE.match(ref)
                or _label_identity(str(label.get("value") or "")) == _label_identity(ref)
            )
        ):
            found = label
        else:
            value_filter = {"mode": "and", "filters": [{"key": "value", "values": [ref]}], "filterGroups": []}
            data, err = await gql(_LABEL_BY_VALUE_QUERY, {"filters": value_filter})
            if err:
                return [], f"Error: could not read the label {ref!r}: {err} Nothing was created."
            edges = [(e or {}).get("node") or {} for e in ((data or {}).get("labels") or {}).get("edges") or []]
            found = _match_label(edges, ref)
        if found is None:
            missing.append(ref)
        elif found["id"] not in ids:
            ids.append(found["id"])
    if missing:
        return [], (
            "Error: no label matches "
            + ", ".join(repr(m) for m in missing)
            + ". Give a label id or its exact value (list_opencti_labels lists them; create_opencti_label "
            "creates one). Nothing was created."
        )
    return ids, None


async def build_actions(
    gql: Gql, raw_actions: Any, raises: set[int] | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """The ``BackgroundTaskActionInput`` list for *raw_actions*, values resolved.

    Every marking and label is resolved before anything is written: an unknown
    one refuses the whole call. An ``ADD`` of an ordered marking (TLP, PAP) is
    followed by the ``REMOVE`` of the lower markings of its type (#4958); the
    index of each such removal goes into *raises*.
    """
    if isinstance(raw_actions, dict):
        raw_actions = [raw_actions]
    if not isinstance(raw_actions, list) or not raw_actions:
        return [], "Error: `actions` is required: a list of {type, field, values}. Nothing was created."
    actions: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_actions, start=1):
        if not isinstance(raw, dict):
            return [], f"Error: action {index} must be an object {{type, field, values}}. Nothing was created."
        kind = str(raw.get("type") or "").strip().upper()
        if kind not in ACTION_TYPES:
            return [], (
                f"Error: action {index} type {raw.get('type')!r} is not one of {', '.join(ACTION_TYPES)}. "
                "Nothing was created."
            )
        values = _strings(raw.get("values"))
        if kind == "DELETE":
            actions.append({"type": kind})
            continue
        if kind in ("SHARE", "UNSHARE"):
            if not values:
                return [], f"Error: action {index} ({kind}) needs `values`: organization ids. Nothing was created."
            actions.append({"type": kind, "context": {"values": values}})
            continue
        if not str(raw.get("field") or "").strip():
            return [], f"Error: action {index} ({kind}) needs a `field`. Nothing was created."
        field, field_type = _field(raw.get("field"))
        if not values and not (kind == "REPLACE" and field_type == "ATTRIBUTE"):
            return [], f"Error: action {index} ({kind} {field}) needs `values`. Nothing was created."
        if field == "object-marking":
            nodes, err = await resolve_markings(gql, values)
            if err:
                return [], err.replace("Nothing was written.", "Nothing was created.")
            values = [n["id"] for n in nodes]
            if kind == "ADD":
                lower, err = await _lower_markings(gql, nodes)
                if err:
                    return [], err
                actions.append({"type": kind, "context": {"field": field, "type": field_type, "values": values}})
                if lower:
                    if raises is not None:
                        raises.add(len(actions))
                    actions.append({"type": "REMOVE", "context": {"field": field, "type": field_type, "values": lower}})
                continue
        elif field == "object-label":
            values, err = await _resolve_labels(gql, values)
            if err:
                return [], err
        actions.append({"type": kind, "context": {"field": field, "type": field_type, "values": values}})
    return actions, None


async def _lower_markings(gql: Gql, added: list[dict[str, Any]]) -> tuple[list[str], str | None]:
    """The ids of the catalog markings below an added ordered marking of their type (#4958).

    A marking the same action adds is never removed by it.
    """
    if not any(str(n.get("definition_type") or "").strip().upper() in ORDERED_MARKING_TYPES for n in added):
        return [], None
    catalog, err = await fetch_markings(gql)
    if err:
        return [], f"Error: could not read the marking definitions: {err} Nothing was created."
    added_ids = {n.get("id") for n in added}
    lower: list[str] = []
    for node in added:
        for below in ordered_raise(catalog, node)[0]:
            if below.get("id") not in added_ids and below["id"] not in lower:
                lower.append(below["id"])
    return lower, None


def _describe(action: dict[str, Any]) -> str:
    context = action.get("context") or {}
    parts = [action["type"]]
    if context.get("field"):
        parts.append(context["field"])
    if context.get("values"):
        parts.append("= " + ", ".join(context["values"]))
    return " ".join(parts)


def register(
    base_url: str,
    headers: Any,
    executor: CallableToolExecutor,
    *,
    autonomous: bool = False,
    hitl_approval_fn: ApprovalFn | None = None,
) -> list[ToolDefinition]:
    """Register ``create_opencti_background_task`` on *executor*."""

    async def _gql(query: str, variables: dict[str, Any] | None = None) -> tuple[dict[str, Any], str | None]:
        async with _client(headers, timeout=60) as client:
            return await _graphql(client, base_url, headers, query, variables)

    async def create_opencti_background_task(
        actions: list[dict[str, Any]],
        filters: str = "",
        search: str = "",
        excluded_ids: list[str] | None = None,
        ids: list[str] | None = None,
        description: str = "",
        confirm: bool = False,
    ) -> str:
        """Create one OpenCTI background task applying *actions* to many objects."""
        id_list = _strings(ids)
        filters_text = filters.strip() if isinstance(filters, str) else json.dumps(filters) if filters else ""
        if bool(id_list) == bool(filters_text):
            return (
                "Error: give either `filters` (a FilterGroup JSON: every object it matches) or `ids` "
                "(a list of object ids), not both and not neither. Nothing was created."
            )
        if len(id_list) > MAX_IDS:
            return f"Error: at most {MAX_IDS} `ids` per task; use `filters` for more. Nothing was created."

        target: dict[str, Any]
        note = ""
        if filters_text:
            try:
                filter_group = json.loads(filters_text)
            except json.JSONDecodeError:
                return "Error: 'filters' must be a valid JSON string (OpenCTI FilterGroup format). Nothing was created."
            if not isinstance(filter_group, dict) or not (
                filter_group.get("filters") or filter_group.get("filterGroups")
            ):
                return (
                    "Error: `filters` must be a FilterGroup with at least one filter "
                    '({"mode": "and", "filters": [{"key": "entity_type", "values": ["Note"]}], '
                    '"filterGroups": []}): OpenCTI refuses a query task on everything. Nothing was created.'
                )
            filter_group, resolved, status_err = await resolve_status_names(filter_group, _gql)
            if status_err:
                return f"Error: {status_err} Nothing was created."
            note = describe_resolution(resolved)
            target = {
                "filters": filter_group,
                "search": (search or "").strip() or None,
                "excluded_ids": _strings(excluded_ids),
            }
        else:
            target = {"ids": id_list}

        raises: set[int] = set()
        task_actions, err = await build_actions(_gql, actions, raises)
        if err:
            return err
        plan = "; ".join(_describe(a) for a in task_actions)

        # The removal paired with a raise narrows who sees the data (#4958).
        if any(is_destructive(a) for i, a in enumerate(task_actions) if i not in raises):
            if autonomous and hitl_approval_fn is None:
                return (
                    "❌ Refused: this task deletes objects or removes markings on every object it targets, and an "
                    "autonomous run without human-in-the-loop cannot have it approved. Report the filter and the "
                    "actions you would run, and leave the task to a human. Nothing was created."
                )
            code = action_code(target, task_actions)
            approved = await hitl_approval_fn(code) if autonomous and hitl_approval_fn is not None else confirm
            if not approved:
                matched = await _matched_line(target)
                ask = (
                    f"Call `request_human_input` now, quoting the target and the actions above verbatim and telling "
                    f"the human their reply must START with `{HITL_APPROVAL_KEYWORD} {code}` to confirm. Once they "
                    "have approved, call this tool again with the same arguments."
                    if autonomous
                    else "Show this to the user and ask them to confirm; once they have, call this tool again with "
                    "the same arguments and `confirm: true`."
                )
                return (
                    "⏸️ Approval required before this background task: it is destructive and applies to every "
                    f"object targeted. Nothing has been created yet.\n\nTarget: {matched}\nActions: {plan}\n\n"
                    + ask
                    + " If they decline, do not retry."
                )

        task_input: dict[str, Any] = {
            "scope": "KNOWLEDGE",
            "actions": task_actions,
            "description": (description or "").strip() or f"XTM One: {plan}"[:250],
        }
        if "ids" in target:
            task_input["ids"] = target["ids"]
            mutation, root = _LIST_TASK_MUTATION, "listTaskAdd"
        else:
            task_input["filters"] = json.dumps(target["filters"])
            if target["search"]:
                task_input["search"] = target["search"]
            if target["excluded_ids"]:
                task_input["excluded_ids"] = target["excluded_ids"]
            mutation, root = _QUERY_TASK_MUTATION, "queryTaskAdd"
        data, err = await _gql(mutation, {"input": task_input})
        if err:
            return f"Error: OpenCTI refused the background task: {err} Nothing was created."
        task = (data or {}).get(root) or {}
        if not task.get("id"):
            return "Error: OpenCTI answered no background task. Check list_opencti_background_tasks before retrying."
        draft = headers.get("opencti-draft-id") if hasattr(headers, "get") else None
        lines = [
            f"Background task created: {task.get('type') or ('LIST' if 'ids' in target else 'QUERY')} "
            f"(id: {task['id']}), {task.get('task_expected_number', '?')} object(s) to process.",
            f"Actions: {plan}",
        ]
        if draft:
            lines.append(f"It applies its changes in the active draft {draft}.")
        if note:
            lines.append(note)
        lines.append(
            "OpenCTI applies it in the background: list_opencti_background_tasks shows its progress "
            "(processed of expected) and errors."
        )
        return "\n".join(lines)

    async def _matched_line(target: dict[str, Any]) -> str:
        if "ids" in target:
            return f"{len(target['ids'])} object id(s) listed"
        data, err = await _gql(_COUNT_QUERY, {"filters": target["filters"], "search": target["search"]})
        count = ((data or {}).get("stixCoreObjectsNumber") or {}).get("count") if not err else None
        where = f"filter {json.dumps(target['filters'])}"
        if count is None:
            return f"every object matching {where} (count unavailable)"
        excluded = f", {len(target['excluded_ids'])} id(s) excluded" if target["excluded_ids"] else ""
        return f"{count} STIX core object(s) matching {where}{excluded}"

    executor.register(TOOL_NAME, create_opencti_background_task)
    return [
        ToolDefinition(
            name=TOOL_NAME,
            description=(
                "Apply one change to many OpenCTI objects as ONE background task (the UI's mass operation): "
                "every object a FilterGroup matches (`filters`) or a list of `ids`. Use it instead of one "
                "add_opencti_marking / add_opencti_label call per object. Markings and labels are resolved by "
                "name or id; an unknown one creates nothing. DELETE and removing markings need approval. "
                "Progress: list_opencti_background_tasks."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "description": (
                            "Each {type, field, values}. type: ADD, REMOVE, REPLACE, DELETE (no field), SHARE or "
                            "UNSHARE (values: organization ids, no field). field: marking, label, author, assignee, "
                            "participant, status, or an attribute (confidence, x_opencti_score, description...)."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": list(ACTION_TYPES)},
                                "field": {"type": "string"},
                                "values": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["type"],
                        },
                    },
                    "filters": {
                        "type": "string",
                        "description": "FilterGroup JSON (as list_opencti_entities takes); not with ids.",
                    },
                    "search": {"type": "string", "description": "Free-text search narrowing `filters`."},
                    "excluded_ids": {"type": "array", "items": {"type": "string"}, "description": "With filters."},
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": f"Object ids (at most {MAX_IDS}); not with filters.",
                    },
                    "description": {"type": "string", "description": "Task description shown in OpenCTI."},
                    "confirm": {
                        "type": "boolean",
                        "description": "Interactive runs: true once the user confirmed a destructive task.",
                    },
                },
                "required": ["actions"],
            },
            source=_SOURCE,
        )
    ]
