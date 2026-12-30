# SPDX-License-Identifier: Apache-2.0

"""A HubSpot workflow definition as data: its graph, the changes asked on it, what differs.

HubSpot replaces the whole workflow at an update, so a change is applied here to
the definition HubSpot stores (:func:`apply_operations`): everything the caller
does not name stays exactly as it was read. A workflow is a graph: each action
names the next one by id in a connection, a branching action has one connection
per branch. One ``STANDARD`` connection enters an action, the others are
``GOTO`` (HubSpot's "go to action").

No I/O: ``hubspot_workflows`` reads and writes, this module computes.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from app.core.redaction import redact_secrets
from app.core.utils import redact_secret_text

Flow = dict[str, Any]
Action = dict[str, Any]

#: The list of branches of each branching action type.
BRANCH_LISTS = {
    "LIST_BRANCH": "listBranches",
    "STATIC_BRANCH": "staticBranches",
    "AB_TEST_BRANCH": "testBranches",
    "CRITERIA_BRANCH": "branches",
}
CONTACT_OBJECT_TYPE = "0-1"
#: Read fields HubSpot's guide removes before an update.
_NOT_SENT_ON_UPDATE = ("createdAt", "updatedAt", "dataSources")
#: What identifies a stored workflow, left out of a copy.
_IDENTITY = ("id", "revisionId", "createdAt", "updatedAt", "uuid", "crmObjectCreationStatus")
#: Fields an operation never sets by path, and what changes them.
_PROTECTED = {
    "id": "HubSpot sets it",
    "revisionId": "HubSpot sets it",
    "createdAt": "HubSpot sets it",
    "updatedAt": "HubSpot sets it",
    "nextAvailableActionId": "it follows the actions",
    "type": "a workflow keeps its type",
    "objectTypeId": "a workflow keeps its object type",
    "isEnabled": "set_hubspot_workflow_status switches a workflow on or off",
    "actions": "use the action and branch operations",
    "startActionId": "use move_action or add_action with after='start'",
    "dataSources": "HubSpot derives it from the actions",
}
#: Fields that move by themselves at every write.
_MOVING = frozenset({"revisionId", "updatedAt", "createdAt"})

#: A header, parameter or input whose value is a credential.
_SECRET_NAME_RE = re.compile(
    r"auth|token|secret|passw|credential|signature|api[-_ ]?key|access[-_ ]?key|(?:^|[^a-z])(?:key|sig|pat)$",
    re.IGNORECASE,
)
#: A definition key whose value is one. HubSpot calls the placeholder of a property a
#: token too (``propertyToken``): those are no credential.
_SECRET_KEY_RE = re.compile(
    r"^(?:authorization|password|secret|client_?secret|api_?key|access_?key|private_?key|access_?token|auth_?token|token)$",
    re.IGNORECASE,
)
_HIDDEN = "***"
_HIDDEN_RE = re.compile(r"\*{3}|<redacted-[a-z-]+>")


class WorkflowChangeError(ValueError):
    """A change that cannot be applied; its text is for the caller."""


class Slot(NamedTuple):
    """One way out of an action: the branch it belongs to and where its connection is held."""

    branch: str
    holder: dict[str, Any]
    key: str

    @property
    def target(self) -> str:
        edge = self.holder.get(self.key)
        return str(edge.get("nextActionId") or "") if isinstance(edge, Mapping) else ""

    @property
    def goto(self) -> bool:
        edge = self.holder.get(self.key)
        return isinstance(edge, Mapping) and str(edge.get("edgeType") or "").upper().replace("-", "") == "GOTO"

    def connect(self, target: str, *, goto: bool = False) -> None:
        if target:
            self.holder[self.key] = {"edgeType": "GOTO" if goto else "STANDARD", "nextActionId": target}
        else:
            self.holder.pop(self.key, None)


# ── Reading the graph ───────────────────────────────────────────────────────


def actions_of(flow: Mapping[str, Any]) -> list[Action]:
    return [a for a in flow.get("actions") or [] if isinstance(a, dict)]


def actions_by_id(flow: Mapping[str, Any]) -> dict[str, Action]:
    return {str(a.get("actionId")): a for a in actions_of(flow)}


def branch_list_key(action: Mapping[str, Any]) -> str:
    """The key of *action*'s branches, ``""`` for an action that does not branch."""
    key = BRANCH_LISTS.get(str(action.get("type") or ""), "")
    # HubSpot's own examples of branching actions leave the type out.
    return key or next((k for k in BRANCH_LISTS.values() if isinstance(action.get(k), list)), "")


def branch_name(branch: Mapping[str, Any], number: int) -> str:
    return str(branch.get("branchName") or branch.get("branchValue") or f"branch {number}")


def slots(action: Action) -> list[Slot]:
    """The ways out of *action*, in order, whether connected or not."""
    key = branch_list_key(action)
    if not key:
        return [Slot("", action, "connection")]
    out = [
        Slot(branch_name(b, n), b, "connection")
        for n, b in enumerate(action.get(key) or [], start=1)
        if isinstance(b, dict)
    ]
    if key != BRANCH_LISTS["AB_TEST_BRANCH"]:
        out.append(Slot(str(action.get("defaultBranchName") or "default"), action, "defaultBranch"))
    return out


def reachable(flow: Mapping[str, Any], start: str | None = None) -> list[str]:
    """The action ids met from *start* (the workflow's first action by default), nearest first."""
    by_id = actions_by_id(flow)
    queue = [str(flow.get("startActionId") or "") if start is None else start]
    seen: dict[str, None] = {}
    while queue:
        current = queue.pop(0)
        if current in seen or current not in by_id:
            continue
        seen[current] = None
        queue.extend(s.target for s in slots(by_id[current]) if s.target)
    return list(seen)


def _entries(flow: Mapping[str, Any], target: str) -> list[Slot]:
    return [s for a in actions_of(flow) for s in slots(a) if s.target == target]


def flow_problems(flow: Mapping[str, Any]) -> list[str]:
    """What makes the graph of *flow* broken: a workflow HubSpot could not run."""
    problems: list[str] = []
    ids = [str(a.get("actionId") or "") for a in actions_of(flow)]
    if "" in ids:
        problems.append("an action has no actionId")
    problems.extend(
        f"actionId {i} is used by several actions" for i in sorted({i for i in ids if i and ids.count(i) > 1})
    )
    start = str(flow.get("startActionId") or "")
    if ids and start not in ids:
        problems.append(f"startActionId '{start}' is not one of the actions")
    for action in actions_of(flow):
        for slot in slots(action):
            if slot.target and slot.target not in ids:
                where = f"action {action.get('actionId')}" + (f", branch '{slot.branch}'" if slot.branch else "")
                problems.append(f"{where} goes to action {slot.target}, which does not exist")
    met = set(reachable(flow))
    problems.extend(f"action {i} can no longer be reached from the start" for i in ids if i and i not in met)
    return problems


def connection_warnings(flow: Mapping[str, Any]) -> list[str]:
    """Connections HubSpot is known to refuse without naming them."""
    out = []
    start = str(flow.get("startActionId") or "")
    for action_id in actions_by_id(flow):
        standard = sum(1 for s in _entries(flow, action_id) if not s.goto) + (action_id == start)
        if standard > 1:
            out.append(f"{standard} STANDARD connections enter action {action_id}; all but one must be GOTO")
    return out


def _settle_edges(flow: Flow, targets: Iterable[str]) -> None:
    """Give each of *targets* exactly one ``STANDARD`` way in, the one met first from the start."""
    order = {action_id: n for n, action_id in enumerate(reachable(flow))}
    by_id = actions_by_id(flow)
    start = str(flow.get("startActionId") or "")
    for target in dict.fromkeys(targets):
        if target not in by_id:
            continue
        ways = sorted(
            (
                (order.get(i, len(order)), n, s)
                for i, a in by_id.items()
                for n, s in enumerate(slots(a))
                if s.target == target
            ),
            key=lambda way: way[:2],
        )
        standard = [s for _, _, s in ways if not s.goto]
        keep = None if target == start else (standard[0] if standard else (ways[0][2] if ways else None))
        for _, _, slot in ways:
            wanted = slot is not keep
            if slot.goto != wanted:
                slot.connect(target, goto=wanted)


# ── Paths ───────────────────────────────────────────────────────────────────


def _segments(path: Any) -> list[str]:
    parts = [p.replace("~1", "/").replace("~0", "~") for p in str(path or "").strip().strip("/").split("/")]
    if not parts or not all(parts):
        raise WorkflowChangeError(f"'{path}' is not a path: write the keys separated by '/', e.g. fields/delta")
    return parts


def _index(part: str, size: int, path: Any) -> int:
    if not part.isdigit() or int(part) >= size:
        raise WorkflowChangeError(f"'{path}': '{part}' is not a position of a list of {size} (positions start at 0)")
    return int(part)


def _descend(root: Any, parts: Sequence[str], path: Any, *, create: bool) -> Any:
    node = root
    for part in parts:
        if isinstance(node, list):
            node = node[_index(part, len(node), path)]
        elif isinstance(node, dict):
            if part not in node:
                if not create:
                    raise WorkflowChangeError(f"'{path}': there is no '{part}'")
                node[part] = {}
            node = node[part]
        else:
            raise WorkflowChangeError(f"'{path}': '{part}' is inside a plain value")
    return node


def set_path(root: Any, path: Any, value: Any) -> None:
    """Set *path* (keys separated by ``/``, ``-`` to append to a list) to *value*."""
    *parents, last = _segments(path)
    holder = _descend(root, parents, path, create=True)
    if isinstance(holder, list):
        if last == "-":
            holder.append(copy.deepcopy(value))
        else:
            holder[_index(last, len(holder), path)] = copy.deepcopy(value)
    elif isinstance(holder, dict):
        holder[last] = copy.deepcopy(value)
    else:
        raise WorkflowChangeError(f"'{path}': '{last}' is inside a plain value")


def unset_path(root: Any, path: Any) -> None:
    *parents, last = _segments(path)
    holder = _descend(root, parents, path, create=False)
    if isinstance(holder, list):
        del holder[_index(last, len(holder), path)]
    elif isinstance(holder, dict) and last in holder:
        del holder[last]
    else:
        raise WorkflowChangeError(f"'{path}': there is no '{last}'")


# ── Operations ──────────────────────────────────────────────────────────────


def _action(flow: Flow, action_id: Any) -> Action:
    by_id = actions_by_id(flow)
    found = by_id.get(str(action_id or "").strip())
    if found is None:
        raise WorkflowChangeError(f"there is no action {action_id!r}; the actions are {', '.join(by_id) or 'none'}")
    return found


def _way(action: Action, branch: Any) -> Slot:
    """The way out of *action* that *branch* names: a name, a number from 1, or ``default``."""
    ways = slots(action)
    action_id = action.get("actionId")
    wanted = str(branch if branch is not None else "").strip()
    if not branch_list_key(action):
        if wanted:
            raise WorkflowChangeError(f"action {action_id} has no branches")
        return ways[0]
    known = ", ".join(f"{n} '{w.branch}'" for n, w in enumerate(ways, start=1))
    if not wanted:
        raise WorkflowChangeError(f"action {action_id} branches: pass branch, one of {known}")
    if wanted.lower() == "default" and ways[-1].key == "defaultBranch":
        return ways[-1]
    named = [w for w in ways if w.branch.strip().lower() == wanted.lower()]
    if len(named) == 1:
        return named[0]
    if not named and wanted.isdigit() and 1 <= int(wanted) <= len(ways):
        return ways[int(wanted) - 1]
    problem = "is the name of several branches" if named else "is not a branch"
    raise WorkflowChangeError(f"'{wanted}' {problem} of action {action_id}: pass one of {known}")


def _branch_position(action: Action, branch: Any) -> tuple[list[Any], int]:
    way = _way(action, branch)
    if way.key == "defaultBranch":
        raise WorkflowChangeError(
            f"the default branch of action {action.get('actionId')} always exists: change its name with "
            "change_action (defaultBranchName)"
        )
    branches = action[branch_list_key(action)]
    return branches, next(n for n, b in enumerate(branches) if b is way.holder)


def _next_action_id(flow: Flow) -> str:
    used = [int(i) for i in actions_by_id(flow) if i.isdigit()]
    declared = str(flow.get("nextAvailableActionId") or "")
    number = max([int(declared) if declared.isdigit() else 1, *(i + 1 for i in used)])
    flow["nextAvailableActionId"] = str(number + 1)
    return str(number)


def _insert(flow: Flow, action: Action, op: Mapping[str, Any]) -> None:
    """Put *action* after the place *op* names; what came next follows it."""
    after = str(op.get("after") or "").strip()
    action_id = str(action["actionId"])
    if after.lower() in ("", "start"):
        if not after and flow.get("startActionId"):
            raise WorkflowChangeError("pass after: the action it follows, or 'start' to put it first")
        following, goto = str(flow.get("startActionId") or ""), False
        flow["startActionId"] = action_id
    else:
        if after == action_id:
            raise WorkflowChangeError(f"action {action_id} cannot follow itself")
        way = _way(_action(flow, after), op.get("branch"))
        following, goto = way.target, way.goto
        way.connect(action_id)
    if not following:
        return
    out = slots(action)[-1]
    if branch_list_key(action) and op.get("rest_to"):
        out = _way(action, op.get("rest_to"))
    if out.target:
        raise WorkflowChangeError(
            f"the actions that follow, from action {following}, have no place: '{out.branch or 'the action'}' of the "
            "action put there already leads elsewhere"
        )
    out.connect(following, goto=goto)


def _drop(flow: Flow, ids: Iterable[str]) -> None:
    gone = set(ids)
    flow["actions"] = [a for a in flow.get("actions") or [] if str(a.get("actionId")) not in gone]


def _redirect(flow: Flow, old: str, new: str, *, goto: bool) -> None:
    """Send every way into *old* to *new* (nowhere when empty)."""
    for slot in _entries(flow, old):
        slot.connect(new, goto=goto or slot.goto)
    if str(flow.get("startActionId") or "") == old:
        if new:
            flow["startActionId"] = new
        else:
            flow.pop("startActionId", None)


def _orphans(flow: Flow, known: Iterable[str]) -> list[str]:
    met = set(reachable(flow))
    present = actions_by_id(flow)
    return [i for i in known if i in present and i not in met]


def _drop_orphans(flow: Flow, before: Iterable[str], op: Mapping[str, Any], what: str) -> None:
    orphans = _orphans(flow, before)
    if not orphans:
        return
    if not op.get("remove_actions"):
        raise WorkflowChangeError(
            f"removing {what} leaves action(s) {', '.join(orphans)} without a way in: pass remove_actions=true to "
            "remove them too, or move them first"
        )
    _drop(flow, orphans)


def _changes(op: Mapping[str, Any]) -> tuple[dict[str, Any], list[Any]]:
    to_set, to_unset = op.get("set") or {}, op.get("unset") or []
    if not isinstance(to_set, dict) or not isinstance(to_unset, list) or not (to_set or to_unset):
        raise WorkflowChangeError("pass set (an object of path to value) and/or unset (a list of paths)")
    return to_set, to_unset


def _apply_changes(root: dict[str, Any], op: Mapping[str, Any], protected: Mapping[str, str]) -> None:
    to_set, to_unset = _changes(op)
    for path in [*to_set, *to_unset]:
        reason = protected.get(_segments(path)[0])
        if reason:
            raise WorkflowChangeError(f"'{path}' is not changed this way: {reason}")
    for path, value in to_set.items():
        set_path(root, path, value)
    for path in to_unset:
        unset_path(root, path)


def _op_rename(flow: Flow, op: Mapping[str, Any]) -> None:
    name = str(op.get("name") or "").strip()
    if not name:
        raise WorkflowChangeError("pass name")
    flow["name"] = name


def _op_change_settings(flow: Flow, op: Mapping[str, Any]) -> None:
    _apply_changes(flow, op, _PROTECTED)


def _op_add_action(flow: Flow, op: Mapping[str, Any]) -> None:
    given = op.get("action")
    if not isinstance(given, dict) or not (given.get("actionTypeId") or given.get("type") or branch_list_key(given)):
        raise WorkflowChangeError(
            "pass action: an object with actionTypeId and fields, or the type of a branch, a webhook or a custom code"
        )
    action = copy.deepcopy(given)
    if any(slot.target for slot in slots(action)):
        raise WorkflowChangeError("a new action carries no connection: pass after (and branch)")
    action["actionId"] = _next_action_id(flow)
    if action.get("actionTypeId"):
        action.setdefault("type", "SINGLE_CONNECTION")
        action.setdefault("actionTypeVersion", 0)
        action.setdefault("fields", {})
    _insert(flow, action, op)
    flow.setdefault("actions", []).append(action)


def _op_change_action(flow: Flow, op: Mapping[str, Any]) -> None:
    action = _action(flow, op.get("action_id"))
    protected = {
        "actionId": "an action keeps its id",
        "connection": "use connect or move_action",
        "defaultBranch": "use connect",
    }
    _apply_changes(action, op, protected)


def _op_remove_action(flow: Flow, op: Mapping[str, Any]) -> None:
    action = _action(flow, op.get("action_id"))
    action_id = str(action["actionId"])
    before = [i for i in reachable(flow) if i != action_id]
    following, goto = "", False
    if not branch_list_key(action) or op.get("keep_branch"):
        way = _way(action, op.get("keep_branch"))
        following, goto = way.target, way.goto
    if following == action_id:
        following = ""
    _redirect(flow, action_id, following, goto=goto)
    _drop(flow, [action_id])
    _drop_orphans(flow, before, op, f"action {action_id}")


def _op_move_action(flow: Flow, op: Mapping[str, Any]) -> None:
    action = _action(flow, op.get("action_id"))
    action_id = str(action["actionId"])
    if not str(op.get("after") or "").strip():
        raise WorkflowChangeError("pass after: the action it follows, or 'start'")
    if branch_list_key(action):
        # A branching action moves with what its branches lead to.
        if str(op["after"]).strip() in reachable(flow, action_id):
            raise WorkflowChangeError(f"action {op['after']} is behind action {action_id}: move it out first")
        behind = {id(a) for i, a in actions_by_id(flow).items() if i in reachable(flow, action_id)}
        for other in actions_of(flow):
            for slot in slots(other) if id(other) not in behind else []:
                if slot.target == action_id:
                    slot.connect("")
        if str(flow.get("startActionId") or "") == action_id:
            flow.pop("startActionId")
    else:
        way = slots(action)[0]
        following, goto = way.target, way.goto
        _redirect(flow, action_id, "" if following == action_id else following, goto=goto)
        way.connect("")
    _insert(flow, action, op)


def _op_connect(flow: Flow, op: Mapping[str, Any]) -> None:
    way = _way(_action(flow, op.get("action_id")), op.get("branch"))
    target = str(op.get("to") or "").strip()
    if target:
        _action(flow, target)
    way.connect(target, goto=bool(target) and any(not s.goto for s in _entries(flow, target)))


def _op_add_branch(flow: Flow, op: Mapping[str, Any]) -> None:
    action = _action(flow, op.get("action_id"))
    key = branch_list_key(action)
    given = op.get("definition")
    if not key:
        raise WorkflowChangeError(f"action {action.get('actionId')} does not branch")
    if not isinstance(given, dict) or not given:
        raise WorkflowChangeError("pass definition: the branch as an object (branchName and its filters or value)")
    if Slot("", given, "connection").target:
        raise WorkflowChangeError("a new branch carries no connection: add its actions with add_action, or use connect")
    branches = action.setdefault(key, [])
    branches.insert(_position(op, len(branches) + 1), copy.deepcopy(given))


def _position(op: Mapping[str, Any], last: int) -> int:
    raw = "" if op.get("position") is None else str(op["position"])
    if not raw:
        return last - 1
    if not raw.isdigit() or not 1 <= int(raw) <= last:
        raise WorkflowChangeError(f"position must be between 1 and {last}")
    return int(raw) - 1


def _op_change_branch(flow: Flow, op: Mapping[str, Any]) -> None:
    branches, position = _branch_position(_action(flow, op.get("action_id")), op.get("branch"))
    _apply_changes(branches[position], op, {"connection": "use connect or the action operations"})


def _op_move_branch(flow: Flow, op: Mapping[str, Any]) -> None:
    if op.get("position") in (None, ""):
        raise WorkflowChangeError("pass position, from 1")
    branches, position = _branch_position(_action(flow, op.get("action_id")), op.get("branch"))
    target = _position(op, len(branches))
    branches.insert(target, branches.pop(position))


def _op_remove_branch(flow: Flow, op: Mapping[str, Any]) -> None:
    action = _action(flow, op.get("action_id"))
    before = reachable(flow)
    branches, position = _branch_position(action, op.get("branch"))
    name = branch_name(branches[position], position + 1)
    del branches[position]
    _drop_orphans(flow, before, op, f"branch '{name}' of action {action.get('actionId')}")


#: What ``update_hubspot_workflow`` can do, and how each operation is applied.
OPERATIONS: dict[str, Callable[[Flow, Mapping[str, Any]], None]] = {
    "rename": _op_rename,
    "change_settings": _op_change_settings,
    "add_action": _op_add_action,
    "change_action": _op_change_action,
    "move_action": _op_move_action,
    "remove_action": _op_remove_action,
    "add_branch": _op_add_branch,
    "change_branch": _op_change_branch,
    "move_branch": _op_move_branch,
    "remove_branch": _op_remove_branch,
    "connect": _op_connect,
}


def _ways_in(flow: Mapping[str, Any]) -> dict[str, list[tuple[str, str, bool]]]:
    """Each action's ways in, to tell which actions a change touched."""
    out: dict[str, list[tuple[str, str, bool]]] = {}
    for action_id, action in actions_by_id(flow).items():
        for slot in slots(action):
            if slot.target:
                out.setdefault(slot.target, []).append((action_id, slot.branch, slot.goto))
    out.setdefault(str(flow.get("startActionId") or ""), []).append(("start", "", False))
    return out


def apply_operations(flow: Mapping[str, Any], operations: Any) -> Flow:
    """A copy of *flow* with *operations* applied in order; *flow* is untouched.

    Raises :class:`WorkflowChangeError` naming the operation that cannot be
    applied, or what the operations together would break.
    """
    if not isinstance(operations, list) or not operations:
        raise WorkflowChangeError("operations must be a list with at least one operation")
    changed: Flow = copy.deepcopy(dict(flow))
    for number, op in enumerate(operations, start=1):
        name = str(op.get("op") or "") if isinstance(op, Mapping) else ""
        run = OPERATIONS.get(name)
        if run is None:
            raise WorkflowChangeError(f"operation {number}: op must be one of {', '.join(OPERATIONS)}")
        try:
            run(changed, op)
        except WorkflowChangeError as exc:
            raise WorkflowChangeError(f"operation {number} ({name}): {exc}") from None
    before, after = _ways_in(flow), _ways_in(changed)
    _settle_edges(changed, [i for i, ways in after.items() if ways != before.get(i)])
    refuse_new(flow_problems(flow), flow_problems(changed))
    return changed


def refuse_new(before: Iterable[str], after: Iterable[str]) -> None:
    """Raise with the problems of *after* the workflow did not already have."""
    known = set(before)
    new = [p for p in after if p not in known]
    if new:
        raise WorkflowChangeError("; ".join(new))


# ── What is sent ────────────────────────────────────────────────────────────


def update_body(flow: Mapping[str, Any], revision_id: Any) -> Flow:
    """The whole-workflow body of an update of *revision_id*."""
    body = {k: v for k, v in flow.items() if k not in _NOT_SENT_ON_UPDATE}
    body["revisionId"] = revision_id
    return body


def _names_data_source(flow: Mapping[str, Any], source: Any) -> bool:
    name = str(source.get("name") or "") if isinstance(source, Mapping) else ""
    return bool(name) and f"fetched_objects.{name}" in json.dumps(
        {k: v for k, v in flow.items() if k != "dataSources"}, ensure_ascii=False
    )


def new_flow(definition: Mapping[str, Any], *, name: str, object_type_id: str, enabled: bool) -> Flow:
    """The body that creates *definition* as a new workflow, switched off unless *enabled*.

    HubSpot adds the data sources the actions need by itself; one is sent only
    when a token of the workflow names it.
    """
    flow = {k: copy.deepcopy(v) for k, v in definition.items() if k not in _IDENTITY}
    object_type = object_type_id or str(flow.get("objectTypeId") or CONTACT_OBJECT_TYPE)
    contacts = object_type == CONTACT_OBJECT_TYPE
    flow.update(
        name=name or str(flow.get("name") or ""),
        objectTypeId=object_type,
        type="CONTACT_FLOW" if contacts else "PLATFORM_FLOW",
        isEnabled=enabled,
    )
    flow.setdefault("flowType", "WORKFLOW")
    empty: dict[str, Any] = {"actions": [], "timeWindows": [], "blockedDates": [], "customProperties": {}}
    if contacts:
        empty |= {"suppressionListIds": [], "canEnrollFromSalesforce": False}
    for key, value in empty.items():
        flow.setdefault(key, value)
    sources = [s for s in flow.pop("dataSources", None) or [] if _names_data_source(flow, s)]
    if sources:
        flow["dataSources"] = sources
    _number_actions(flow)
    return flow


def _number_actions(flow: Flow) -> None:
    """Actions given without ids run in the order given; ids given are kept."""
    actions = actions_of(flow)
    if actions and not any(a.get("actionId") for a in actions):
        if any(branch_list_key(a) for a in actions[:-1]):
            raise WorkflowChangeError(
                "actions without actionId run one after the other, so only the last can branch: give each action an "
                "actionId and its connections, or build the branches with operations"
            )
        for number, action in enumerate(actions, start=1):
            action["actionId"] = str(number)
            if action.get("actionTypeId"):
                action.setdefault("type", "SINGLE_CONNECTION")
                action.setdefault("actionTypeVersion", 0)
            if number < len(actions):
                slots(action)[0].connect(str(number + 1))
        flow["startActionId"] = "1"
    used = [int(i) for i in actions_by_id(flow) if i.isdigit()]
    if used:
        flow["nextAvailableActionId"] = str(max(used) + 1)


# ── Differences ─────────────────────────────────────────────────────────────


def _shown(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = f"'{text}'" if isinstance(value, str) else text
    return text if len(text) <= 300 else f"{text[:300]}... ({len(text)} characters)"


def _diff(before: Any, after: Any, path: str, out: list[str]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in dict.fromkeys([*before, *after]):
            here = f"{path}/{key}" if path else str(key)
            if key not in after:
                out.append(f"- {here}: {_shown(before[key])} removed")
            elif key not in before:
                out.append(f"- {here}: {_shown(after[key])} added")
            else:
                _diff(before[key], after[key], here, out)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for n, (old, new) in enumerate(zip(before, after, strict=True)):
            _diff(old, new, f"{path}/{n}", out)
    else:
        out.append(f"- {path}: {_shown(before)} -> {_shown(after)}")


def flow_differences(before: Mapping[str, Any], after: Mapping[str, Any], title: Callable[[Action], str]) -> list[str]:
    """What differs between two definitions, action by action (their order in the list means nothing)."""
    out: list[str] = []
    ignored = _MOVING | {"actions", "nextAvailableActionId"}
    _diff(
        {k: v for k, v in before.items() if k not in ignored},
        {k: v for k, v in after.items() if k not in ignored},
        "",
        out,
    )
    old, new = actions_by_id(before), actions_by_id(after)
    for action_id in dict.fromkeys([*old, *new]):
        if action_id not in new:
            out.append(f"- action {action_id} ({title(old[action_id])}) removed")
        elif action_id not in old:
            out.append(f"- action {action_id} ({title(new[action_id])}) added: {_shown(new[action_id])}")
        else:
            _diff(old[action_id], new[action_id], f"action {action_id} ({title(new[action_id])})", out)
    return out


# ── Secrets ─────────────────────────────────────────────────────────────────


def _masked_string(key: str, value: str) -> str:
    if key == "sourceCode":
        return redact_secrets(value)
    if "://" in value and not any(c.isspace() for c in value.strip()):
        return str(redact_secret_text(value))
    if value and _SECRET_KEY_RE.match(key):
        return _HIDDEN
    return value


def mask_flow(value: Any) -> Any:
    """A copy of *value* to show: credentials written in a webhook address, header,
    parameter or body and tokens written in custom code are hidden. The *names* of
    HubSpot secrets stay: their values are never in a definition."""
    if isinstance(value, list):
        return [mask_flow(v) for v in value]
    if not isinstance(value, Mapping):
        return value
    named = value.get("name")
    holds = value.get("value")
    if (
        isinstance(named, str)
        and _SECRET_NAME_RE.search(named)
        and isinstance(holds, Mapping)
        and "staticValue" in holds
    ):
        return {**{k: mask_flow(v) for k, v in value.items()}, "value": {**holds, "staticValue": _HIDDEN}}
    return {k: _masked_string(str(k), v) if isinstance(v, str) else mask_flow(v) for k, v in value.items()}


def hidden_values(value: Any, shown: Any = None) -> dict[str, str]:
    """Each string :func:`mask_flow` changes in *value*, and what is shown instead."""
    shown = mask_flow(value) if shown is None else shown
    out: dict[str, str] = {}
    if isinstance(value, Mapping):
        for key, item in value.items():
            out |= hidden_values(item, shown[key])
    elif isinstance(value, list):
        for old, new in zip(value, shown, strict=True):
            out |= hidden_values(old, new)
    elif isinstance(value, str) and value and value != shown:
        out[value] = str(shown)
    return out


def _hidden_places(value: Any, key: str = "", path: str = "") -> list[str]:
    if isinstance(value, Mapping):
        named = isinstance(value.get("name"), str) and _SECRET_NAME_RE.search(value["name"])
        return [
            place
            for k, v in value.items()
            for place in _hidden_places(
                v, "secret" if named and k == "value" else (key if key == "secret" else str(k)), f"{path}/{k}"
            )
        ]
    if isinstance(value, list):
        return [place for n, v in enumerate(value) for place in _hidden_places(v, key, f"{path}/{n}")]
    if not isinstance(value, str) or not _HIDDEN_RE.search(value):
        return []
    sensitive = key == "sourceCode" or _SECRET_KEY_RE.match(key) or "://" in value
    return [path.lstrip("/")] if sensitive else []


def refuse_hidden(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    """Refuse to write back a value these tools hid (``***``) in place of the real one."""
    known = set(_hidden_places(before))
    new = [p for p in _hidden_places(after) if p not in known]
    if new:
        raise WorkflowChangeError(
            f"{', '.join(new)} holds a value these tools hide when they show a workflow: write the real one, or leave "
            "the field out of the change and it stays as it is"
        )
