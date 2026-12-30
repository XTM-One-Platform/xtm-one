# SPDX-License-Identifier: Apache-2.0

"""A HubSpot workflow definition in words, and what it refers to.

:func:`describe_flow` writes a definition as ordered text: how records enrol,
the settings, then every action with its branches. Nothing is skipped: an action
type, a filter or a setting without wording of its own is shown with its raw
fields. :func:`references` lists the properties, forms, lists, emails, workflows
and webhook addresses a definition names, to look their names up and to find the
workflows that use one.

No I/O: the names come in a :class:`Names` that ``hubspot_workflows`` fills.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from app.integrations.providers.hubspot_workflow_model import (
    BRANCH_LISTS,
    Action,
    actions_by_id,
    branch_list_key,
    mask_flow,
    slots,
)

#: HubSpot's documented built-in actions (its action type list leaves some of them out).
ACTION_NAMES = {
    "0-1": "Delay for a set time, or until a day or time",
    "0-3": "Create task",
    "0-4": "Send email",
    "0-5": "Edit record (set a property)",
    "0-8": "Send internal email notification",
    "0-9": "Send in-app notification",
    "0-11": "Rotate record to owner",
    "0-14": "Create record",
    "0-15": "Enroll in another workflow",
    "0-18": "Set Salesforce campaign",
    "0-19": "Create Salesforce task",
    "0-23": "Send internal marketing email",
    "0-29": "Delay until an event occurs",
    "0-30": "Add to or remove from ads audience",
    "0-31": "Set marketing contact status",
    "0-35": "Delay until a date",
    "0-4702372": "Unenroll from sequence",
    "0-18224765": "Delete contact",
    "0-25085031": "Send WhatsApp message",
    "0-40900952": "Send SMS message",
    "0-43347357": "Manage communication subscriptions",
    "0-44475148": "Assign conversation owner",
    "0-46510720": "Enroll in a sequence",
    "0-61139476": "Remove association labels",
    "0-61139484": "Update association labels",
    "0-63189541": "Create associations",
    "0-63809083": "Add to static list",
    "0-63863438": "Remove from static list",
    "0-73444249": "Apply association labels",
    "0-169425243": "Create note",
    "0-177946906": "Enrich record",
    "0-225935194": "Validate and format phone number",
    "1-179507819": "Send Slack notification",
    "1-100451": "Create Asana task",
    "1-2825058": "Create Trello card",
}
_TYPE_NAMES = {
    "WEBHOOK": "Webhook",
    "CUSTOM_CODE": "Custom code",
    "LIST_BRANCH": "Branch on filters",
    "STATIC_BRANCH": "Branch on a value",
    "AB_TEST_BRANCH": "Random split",
    "CRITERIA_BRANCH": "Branch on criteria",
}
#: HubSpot's documented enrolment events.
EVENT_NAMES = {
    "4-1553675": "ad interaction",
    "4-1741072": "call ended",
    "4-1733817": "call started",
    "4-1463224": "CRM record created",
    "4-1814177": "playbook logged",
    "4-655002": "property value changed",
    "6-2117363": "custom event",
    "4-666288": "link clicked in an email",
    "4-5470331": "email bounced",
    "4-665536": "email delivered",
    "4-667638": "email sent",
    "4-666440": "email opened",
    "4-665538": "email replied to",
    "4-666289": "email subscription status updated",
    "4-1639799": "form interaction",
    "4-1639801": "form submission",
    "4-1639797": "form view",
    "4-1720599": "meeting booked",
    "4-1724222": "meeting outcome change",
    "4-1522438": "document view finished",
    "4-1522436": "document viewed",
    "4-1522437": "document shared",
    "4-675773": "meeting booked through a sequence",
    "4-675777": "enrolled in a sequence",
    "4-675778": "sequence finished",
    "4-675776": "unenrolled from a sequence",
    "4-1497402": "unenrolled from a sequence by a workflow",
    "4-675775": "unenrolled from a sequence by hand",
    "4-1752910": "SMS delivery failed",
    "4-1722276": "link clicked in an SMS",
    "4-1752904": "SMS sending failed",
    "4-1721168": "SMS delivered",
    "4-1725149": "SMS dropped",
    "4-1719453": "SMS sent",
    "4-1555805": "CTA clicked",
    "4-1555804": "CTA viewed",
    "4-100216": "legacy CTA clicked",
    "4-100215": "legacy CTA viewed",
    "4-96000": "page visited",
    "4-675783": "media played",
    "4-1753168": "workflow goal reached",
    "4-1466013": "enrolled in a workflow",
    "4-1466014": "unenrolled from a workflow",
}
OBJECT_NAMES = {"0-1": "contacts", "0-2": "companies", "0-3": "deals", "0-5": "tickets"}

#: What the id held by a definition key names.
_KEY_KINDS = {
    "formId": "form",
    "form_id": "form",
    "listId": "list",
    "list_id": "list",
    "suppressionListIds": "list",
    "content_id": "email",
    "emailId": "email",
    "flowId": "workflow",
    "flowIds": "workflow",
    "flow_id": "workflow",
    "workflowId": "workflow",
    "workflow_id": "workflow",
    "owner_id": "owner",
    "owner_ids": "owner",
    "user_id": "user",
    "user_ids": "user",
    "team_id": "team",
    "team_ids": "team",
    "webhookUrl": "webhook",
}
_PROPERTY_KEYS = (
    "property",
    "propertyName",
    "property_name",
    "targetProperty",
    "contactProperty",
    "dateProperty",
    "appendPropertyName",
)
#: Properties of an enrolment event whose values name something else.
_EVENT_FORM, _EVENT_PROPERTY = "hs_form_id", "hs_name"
_TOKEN_RE = re.compile(r"\{\{\s*enrolled_object\.(\w+)")
#: Numbers of the definition itself, never something it refers to.
_STRUCTURE_KEYS = frozenset(
    {"actionId", "nextActionId", "startActionId", "nextAvailableActionId", "revisionId", "id", "associationTypeId"}
)
_CODE_SHOWN = 4000


class Reference(NamedTuple):
    """Something a definition names: its kind, its id, and where it is named."""

    kind: str
    id: str
    where: str
    #: For a property: the object type it belongs to (``""`` when unknown) and a value given to it.
    object_type: str = ""
    value: str = ""


@dataclass
class Names:
    """The names of what a definition refers to by id; an unknown one shows its id."""

    known: dict[tuple[str, str], str] = field(default_factory=dict)
    property_label: Callable[[str, str], str] = lambda _type, name: name
    value_label: Callable[[str, str, str], str] = lambda _type, _name, raw: raw

    def of(self, kind: str, item_id: Any) -> str:
        name = self.known.get((kind, str(item_id)))
        return f"{kind} '{name}' ({item_id})" if name else f"{kind} {item_id}"

    def prop(self, object_type: str, name: str) -> str:
        label = self.property_label(object_type, name)
        return f"'{label}' ({name})" if label != name else name


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def _words(code: Any) -> str:
    return str(code or "").replace("_", " ").replace("-", " ").lower()


def object_name(object_type_id: Any) -> str:
    name = OBJECT_NAMES.get(str(object_type_id))
    return f"{name} ({object_type_id})" if name else f"object type {object_type_id}"


def action_title(action: Mapping[str, Any], names: Names | None = None) -> str:
    """What *action* does, in a few words."""
    type_id = str(action.get("actionTypeId") or "")
    if type_id:
        catalog = (names.known.get(("action type", type_id)) if names else None) or ""
        return ACTION_NAMES.get(type_id) or catalog or f"action type {type_id}"
    key = branch_list_key(action)
    kind = str(action.get("type") or next((t for t, k in BRANCH_LISTS.items() if k == key), ""))
    return _TYPE_NAMES.get(kind) or f"action type {kind or 'unknown'}"


# ── What a definition refers to ─────────────────────────────────────────────


def bare_property(name: Any) -> str:
    """A property's name without the object type HubSpot's editor writes before it (``0-1/city``)."""
    return str(name or "").rsplit("/", 1)[-1]


def _static(value: Any) -> list[str]:
    """The literal values *value* holds."""
    if isinstance(value, Mapping):
        value = value.get("staticValue", value.get("value"))
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str | int | float)]
    return [str(value)] if isinstance(value, str | int | float) and value != "" else []


def _given_values(node: Mapping[str, Any]) -> list[str]:
    operation = node.get("operation")
    if isinstance(operation, Mapping):
        return [*_static(operation.get("values")), *_static(operation.get("value"))]
    return _static(node.get("value"))


class _Collector:
    def __init__(self) -> None:
        self.found: dict[Reference, None] = {}
        self.where = ""

    def add(self, kind: str, item_id: Any, object_type: str = "", value: str = "") -> None:
        if item_id not in (None, ""):
            self.found[Reference(kind, str(item_id), self.where, object_type, value)] = None

    def walk(self, node: Any, key: str, object_type: str, event: bool) -> None:
        if isinstance(node, list):
            for item in node:
                self.walk(item, key, object_type, event)
        elif isinstance(node, Mapping):
            self._mapping(node, key, object_type, event)
        elif isinstance(node, str | int | float) and not isinstance(node, bool):
            self._scalar(str(node), key, object_type)

    def _scalar(self, text: str, key: str, object_type: str) -> None:
        if key == "sourceCode":
            self.add("custom code", text)
        elif key == "propertyNames":
            self.add("property", text, object_type)
        elif key in _KEY_KINDS:
            self.add(_KEY_KINDS[key], text)
        elif key not in _STRUCTURE_KEYS:
            self.add("value", text)
        for name in _TOKEN_RE.findall(text):
            self.add("property", name, object_type)

    def _mapping(self, node: Mapping[str, Any], key: str, object_type: str, event: bool) -> None:
        kind = _KEY_KINDS.get(key)
        if kind:
            for item in _static(node):
                self.add(kind, item)
        branch = node.get("filterBranchType")
        if branch == "ASSOCIATION":
            object_type, event = str(node.get("objectTypeId") or ""), False
        elif branch == "UNIFIED_EVENTS":
            event = True
        owner = "" if node.get("association") else object_type
        values = _given_values(node)
        for name_key in _PROPERTY_KEYS:
            name = bare_property(node.get(name_key)) if isinstance(node.get(name_key), str) else ""
            if not name:
                continue
            if event and name_key == "property":
                refers = {_EVENT_FORM: "form", _EVENT_PROPERTY: "property"}.get(name)
                for value in values if refers else []:
                    self.add(str(refers), value, object_type)
                continue
            for value in values or [""]:
                self.add("property", name, owner, value)
        chosen = node.get("inputValue")
        if isinstance(chosen, Mapping) and chosen.get("propertyName"):
            for option in node.get("staticBranches") or []:
                if isinstance(option, Mapping):
                    self.add("property", chosen["propertyName"], object_type, str(option.get("branchValue") or ""))
        for child, item in node.items():
            inner = str(node.get("object_type_id") or object_type) if child == "properties" else object_type
            if child not in _PROPERTY_KEYS:
                self.walk(item, str(child), inner, event)


def references(flow: Mapping[str, Any]) -> list[Reference]:
    """Everything *flow* names, in reading order, once per place."""
    collector = _Collector()
    object_type = str(flow.get("objectTypeId") or "")
    for key, item in flow.items():
        if key in ("actions", "name", "description", "objectTypeId", "createdAt", "updatedAt", "uuid"):
            continue
        collector.where = "the enrolment" if key == "enrollmentCriteria" else f"the settings ({key})"
        collector.walk(item, str(key), object_type, False)
    for action_id, action in actions_by_id(flow).items():
        collector.where = f"action {action_id} ({action_title(action)})"
        collector.walk(action, "", object_type, False)
    return list(collector.found)


def uses(flow: Mapping[str, Any], wanted: str) -> list[str]:
    """Where *flow* names *wanted*: a property, form, list, email or workflow id, or a part of a webhook address."""
    text = wanted.strip().lower()
    out: dict[str, None] = {}
    for ref in references(flow):
        if ref.kind in ("webhook", "custom code"):
            hit = len(text) > 3 and text in ref.id.lower()
        elif ref.kind == "value":
            # A bare number such as 1 is a delay or a score, not an id.
            hit = len(text) > 3 and (text == ref.id.lower() or ("://" in ref.id and text in ref.id.lower()))
        else:
            hit = text == ref.id.lower()
        if hit:
            out[f"{ref.kind} in {ref.where}"] = None
    named = {line.partition(" in ")[2] for line in out if not line.startswith("value in ")}
    return [line for line in out if not (line.startswith("value in ") and line.partition(" in ")[2] in named)]


# ── The definition in words ─────────────────────────────────────────────────

_DESCRIBED = frozenset(
    {
        "id",
        "name",
        "isEnabled",
        "objectTypeId",
        "type",
        "flowType",
        "revisionId",
        "createdAt",
        "updatedAt",
        "description",
        "enrollmentCriteria",
        "suppressionListIds",
        "suppressionFilterBranch",
        "goalFilterBranch",
        "unEnrollmentSetting",
        "timeWindows",
        "blockedDates",
        "actions",
        "startActionId",
        "nextAvailableActionId",
        "uuid",
        "crmObjectCreationStatus",
        "dataSources",
    }
)


def _clock(value: Any) -> str:
    if isinstance(value, Mapping) and "hour" in value:
        return f"{int(value.get('hour') or 0):02d}:{int(value.get('minute') or 0):02d}"
    return str(value)


class _Writer:
    """Writes one (masked) definition."""

    def __init__(self, flow: Mapping[str, Any], names: Names) -> None:
        self.flow = flow
        self.names = names
        self.object_type = str(flow.get("objectTypeId") or "")
        self.by_id = actions_by_id(flow)
        self.done: set[str] = set()
        self.lines: list[str] = []

    # Values

    def value(self, value: Any, object_type: str = "", name: str = "") -> str:
        if isinstance(value, Mapping):
            if "staticValue" in value:
                return self.value(value["staticValue"], object_type, name)
            if value.get("propertyName"):
                return f"the record's {self.names.prop(self.object_type, str(value['propertyName']))}"
            if value.get("type") == "TIMESTAMP":
                return "the time the action runs"
            if value.get("type") == "MULTI_VALUE":
                return self.value(value.get("value"), object_type, name)
            return compact(value)
        if isinstance(value, list) and all(isinstance(v, str | int | float) for v in value):
            return ", ".join(self.value(v, object_type, name) for v in value) or "nothing"
        if isinstance(value, list):
            return compact(value)
        if value in (None, ""):
            return "empty"
        raw = str(value)
        return f'"{self.names.value_label(object_type, name, raw) if name else raw}"'

    # Filters

    def _operation(self, operation: Mapping[str, Any], shown: Callable[[Any], str]) -> str:
        text = _words(operation.get("operator") or operation.get("operationType"))
        values = operation.get("values", operation.get("value"))
        if values not in (None, []):
            text += f" {shown(values)}"
        skipped = ("operator", "operationType", "propertyType", "values", "value", "includeObjectsWithNoValueSet")
        rest = {k: v for k, v in operation.items() if k not in skipped and v is not None}
        if rest:
            text += f" {compact(rest)}"
        return text + (" (or no value)" if operation.get("includeObjectsWithNoValueSet") else "")

    def filter(self, item: Mapping[str, Any], object_type: str, event: bool) -> str:
        kind = str(item.get("filterType") or "")
        operation = item.get("operation")
        used = {"filterType"}
        if isinstance(operation, Mapping) and item.get("property"):
            used |= {"property", "operation"}
            name = str(item["property"])
            if event and name == _EVENT_FORM:
                text = "form " + self._operation(operation, lambda v: self._listed("form", v))
            elif event and name == _EVENT_PROPERTY:
                text = "property " + self._operation(
                    operation, lambda v: ", ".join(self.names.prop(object_type, n) for n in _static(v))
                )
            else:
                owner = "" if event else object_type
                text = f"{self.names.prop(owner, name)} " + self._operation(
                    operation, lambda v: self.value(v, owner, name)
                )
        else:
            text = _words(kind) or "filter"
            if item.get("operator"):
                used.add("operator")
                text = f"{_words(item['operator'])}" + ("" if kind in ("IN_LIST", "FORM_SUBMISSION") else f" [{text}]")
            for key in ("listId", "formId", "emailId"):
                if item.get(key):
                    used.add(key)
                    text += f" {self.names.of(_KEY_KINDS[key], item[key])}"
        rest = {k: v for k, v in item.items() if k not in used and v is not None}
        return text + (f" {compact(rest)}" if rest else "")

    def _listed(self, kind: str, value: Any) -> str:
        return ", ".join(self.names.of(kind, v) for v in _static(value)) or self.value(value)

    def filters(self, branch: Any, object_type: str | None = None, event: bool = False) -> str:
        """A filter branch on one line, ``(A and B) or C``."""
        if not isinstance(branch, Mapping) or not branch:
            return "no condition"
        object_type = self.object_type if object_type is None else object_type
        kind = str(branch.get("filterBranchType") or "")
        prefix = ""
        if kind == "ASSOCIATION":
            object_type, event = str(branch.get("objectTypeId") or ""), False
            association = f"{branch.get('associationCategory')} {branch.get('associationTypeId')}"
            prefix = f"an associated record ({object_name(object_type)}, association {association}) with "
        elif kind == "UNIFIED_EVENTS":
            event = True
            type_id = str(branch.get("eventTypeId") or "")
            done = "" if branch.get("operator") in (None, "HAS_COMPLETED") else f"{_words(branch['operator'])} "
            prefix = f"{done}{EVENT_NAMES.get(type_id) or 'event'} (event {type_id})"
        elif kind.startswith("NOT_") or kind == "RESTRICTED":
            prefix = f"{_words(kind)} of "
        parts = [self.filter(f, object_type, event) for f in branch.get("filters") or [] if isinstance(f, Mapping)]
        parts += [self.filters(b, object_type, event) for b in branch.get("filterBranches") or []]
        parts += [
            f"{_words(re.sub('([A-Z])', r'_\1', key))} {compact(branch[key])}"
            for key in ("pruningRefineBy", "coalescingRefineBy")
            if branch.get(key)
        ]
        joiner = " or " if kind == "OR" or str(branch.get("filterBranchOperator") or "") == "OR" else " and "
        text = joiner.join(parts)
        if len(parts) > 1:
            text = f"({text})"
        if kind == "UNIFIED_EVENTS":
            return prefix + (f" where {text}" if text else ", any")
        return prefix + (text or "no condition")

    # Settings

    def enrolment(self) -> None:
        criteria = self.flow.get("enrollmentCriteria")
        if not isinstance(criteria, Mapping) or not criteria:
            self.lines.append("Enrolment: no trigger set (records are enrolled by hand or by another workflow).")
            return
        kind = str(criteria.get("type") or "")
        used = {"type", "shouldReEnroll"}
        self.lines.append(f"Enrolment ({_words(kind) or 'trigger'}):")
        if kind == "MANUAL":
            self.lines.append("- by hand only")
        for key, label in (
            ("listFilterBranch", "when"),
            ("eventFilterBranches", "on"),
            ("listMembershipFilterBranches", "on list membership"),
            ("refinementCriteria", "only if"),
            ("reEnrollmentTriggersFilterBranches", "re-enrolled when"),
        ):
            used.add(key)
            found = criteria.get(key)
            for branch in found if isinstance(found, list) else [found] if found else []:
                self.lines.append(f"- {label} {self.filters(branch)}")
        again = criteria.get("shouldReEnroll")
        self.lines.append(f"- re-enrolment: {'allowed' if again else 'no'}")
        if "unEnrollObjectsNotMeetingCriteria" in criteria:
            used.add("unEnrollObjectsNotMeetingCriteria")
            leaves = "yes" if criteria["unEnrollObjectsNotMeetingCriteria"] else "no"
            self.lines.append(f"- records that stop meeting the conditions are removed: {leaves}")
        rest = {k: v for k, v in criteria.items() if k not in used and v not in (None, [], {})}
        self.lines.extend(f"- {k}: {self._field(k, v)}" for k, v in rest.items())

    def settings(self) -> None:
        flow = self.flow
        out = []
        if flow.get("suppressionListIds"):
            out.append(f"never enrolled: {self._listed('list', flow['suppressionListIds'])}")
        if flow.get("suppressionFilterBranch"):
            out.append(f"never enrolled: {self.filters(flow['suppressionFilterBranch'])}")
        if flow.get("goalFilterBranch"):
            out.append(f"goal: {self.filters(flow['goalFilterBranch'])}")
        leaving = flow.get("unEnrollmentSetting")
        if isinstance(leaving, Mapping):
            others = self._listed("workflow", leaving.get("flowIds")) if leaving.get("flowIds") else "every other one"
            out.append(f"enrolling removes the record from: {others} ({_words(leaving.get('type'))})")
        windows = [w for w in flow.get("timeWindows") or [] if isinstance(w, Mapping)]
        if windows:
            days = [
                f"{_words(w.get('day'))} {_clock(w.get('startTime') or 'start')}-{_clock(w.get('endTime') or 'end')}"
                for w in windows
            ]
            out.append(f"actions run only: {', '.join(days)}")
        blocked = [b for b in flow.get("blockedDates") or [] if isinstance(b, Mapping)]
        if blocked:
            days = [f"{b.get('dayOfMonth')} {_words(b.get('month'))} {b.get('year') or ''}".strip() for b in blocked]
            out.append(f"no action on: {', '.join(days)}")
        for key, value in flow.items():
            if key not in _DESCRIBED and value not in (None, "", [], {}, False):
                out.append(f"{key}: {self._field(key, value)}")
        if out:
            self.lines += ["Settings:", *(f"- {line}" for line in out)]

    # Actions

    def _field(self, key: str, value: Any) -> str:
        kind = _KEY_KINDS.get(key)
        if kind and kind != "webhook" and _static(value):
            return self._listed(kind, value)
        return self.value(value) if value not in ([], {}) else "empty"

    def _delay(self, fields: Mapping[str, Any]) -> tuple[str, set[str]]:
        used = {"delta", "time_unit", "time_of_day", "days_of_week", "date"}
        amount = str(fields.get("delta") or "")
        words = f"{amount} {_words(fields.get('time_unit'))}".strip() if amount not in ("", "0") else ""
        text = "Wait"
        if fields.get("date") is not None:
            text += f" until {self.value(fields['date'])}" + (f" ({words} from it)" if words else "")
        elif words:
            text += f" {words}"
        if fields.get("days_of_week"):
            text += f", until {self.value(fields['days_of_week'])}"
        if fields.get("time_of_day"):
            text += f", at {_clock(fields['time_of_day'])}"
        return text, used

    def _body(self, node: Any) -> Any:
        """A webhook body as the JSON it sends."""
        if not isinstance(node, Mapping):
            return node
        kind = node.get("schemaType")
        if kind == "OBJECT":
            return {k: self._body(v) for k, v in (node.get("properties") or {}).items()}
        if kind == "ARRAY":
            return [self._body(v) for v in node.get("items") or []]
        if kind == "LEAF":
            leaf = node.get("value")
            return self.value(leaf.get("value")) if isinstance(leaf, Mapping) else leaf
        return node

    def _inputs(self, items: Any) -> str:
        return "; ".join(
            f"{i.get('name')} = {self.value(i.get('value'))}" for i in items or [] if isinstance(i, Mapping)
        )

    def _webhook(self, action: Action) -> tuple[str, list[str], set[str]]:
        details = []
        auth = action.get("authSettings")
        if isinstance(auth, Mapping):
            details.append(
                f"authentication: {', '.join(f'{k} {v}' for k, v in auth.items())} (the secret is not shown)"
            )
        if action.get("queryParams"):
            details.append(f"parameters: {self._inputs(action['queryParams'])}")
        if action.get("body"):
            details.append(f"body: {compact(self._body(action['body']))}")
        used = {"method", "webhookUrl", "authSettings", "queryParams", "body"}
        return f"Webhook {action.get('method') or ''} {action.get('webhookUrl') or ''}".rstrip(), details, used

    def _code(self, action: Action) -> tuple[str, list[str], set[str]]:
        details = []
        if action.get("secretNames"):
            details.append(f"secrets used, by name: {', '.join(map(str, action['secretNames']))}")
        if action.get("inputFields"):
            details.append(f"inputs: {self._inputs(action['inputFields'])}")
        if action.get("outputFields"):
            details.append(f"outputs: {compact(action['outputFields'])}")
        code = str(action.get("sourceCode") or "")
        cut = f"\n... ({len(code)} characters, whole in the definition)" if len(code) > _CODE_SHOWN else ""
        details.append(f"code:\n{code[:_CODE_SHOWN]}{cut}")
        used = {"runtime", "secretNames", "inputFields", "outputFields", "sourceCode"}
        return f"Custom code ({action.get('runtime') or 'unknown runtime'})", details, used

    def _single(self, action: Action) -> tuple[str, list[str]]:
        raw = action.get("fields")
        fields: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        type_id = str(action.get("actionTypeId") or "")
        text = action_title(action, self.names)
        used: set[str] = set()
        if type_id in ("0-1", "0-35"):
            text, used = self._delay(fields)
        elif type_id == "0-5" and fields.get("property_name"):
            linked = fields.get("association")
            owner = "" if linked else self.object_type
            name = bare_property(fields["property_name"])
            text = f"Set {self.names.prop(owner, name)} to {self.value(fields.get('value'), owner, name)}"
            text += f" on the associated records ({compact(linked)})" if linked else ""
            used = {"property_name", "value", "association"}
        elif type_id == "0-14" and fields.get("object_type_id"):
            owner = str(fields["object_type_id"])
            given = [p for p in fields.get("properties") or [] if isinstance(p, Mapping)]
            pairs = [
                f"{self.names.prop(owner, bare_property(p.get('targetProperty')))} = "
                f"{self.value(p.get('value'), owner, bare_property(p.get('targetProperty')))}"
                for p in given
            ]
            text = f"Create record ({object_name(owner)})" + (f": {'; '.join(pairs)}" if pairs else "")
            used = {"object_type_id", "properties"}
        elif type_id not in ACTION_NAMES:
            text += f" (type {type_id})" if type_id not in text else ""
        return text, [f"{k}: {self._field(k, v)}" for k, v in fields.items() if k not in used]

    def action(self, action: Action) -> tuple[str, list[str]]:
        kind = str(action.get("type") or "")
        used = {"actionId", "type", "connection"}
        if kind == "WEBHOOK":
            text, details, own = self._webhook(action)
        elif kind == "CUSTOM_CODE":
            text, details, own = self._code(action)
        elif branch_list_key(action):
            chosen = action.get("inputValue")
            text = action_title(action) + (f": {self.value(chosen)}" if chosen else "")
            details, own = [], {branch_list_key(action), "inputValue", "defaultBranch", "defaultBranchName"}
        else:
            text, details = self._single(action)
            own = {"actionTypeId", "actionTypeVersion", "fields"}
        rest = {k: v for k, v in action.items() if k not in used | own and v not in (None, [], {})}
        return text, [*details, *(f"{k}: {compact(v)}" for k, v in rest.items())]

    def _condition(self, action: Action, holder: Mapping[str, Any]) -> str:
        if "filterBranch" in holder:
            return f"if {self.filters(holder['filterBranch'])}"
        if "branchValue" in holder or "operator" in holder:
            chosen = action.get("inputValue")
            name = str(chosen.get("propertyName") or "") if isinstance(chosen, Mapping) else ""
            value = self.value(holder.get("branchValue"), self.object_type, name)
            return f"if it {_words(holder.get('operator') or 'IS_EQUAL_TO')} {value}"
        if "percentage" in holder:
            return f"{holder['percentage']}% of the records"
        return f"if {compact({k: v for k, v in holder.items() if k not in ('connection', 'branchName')})}"

    def path(self, start: str, depth: int) -> None:
        """Write the actions from *start*, each branch indented under its action."""
        pad = "  " * depth
        current, goto = start, False
        while current:
            action = self.by_id.get(current)
            if action is None:
                self.lines.append(f"{pad}(goes to action {current}, which does not exist)")
                return
            if goto or current in self.done:
                self.lines.append(f"{pad}-> continues at action {current}")
                return
            self.done.add(current)
            text, details = self.action(action)
            self.lines.append(f"{pad}[action {current}] {text}")
            self.lines.extend(f"{pad}    " + line.replace("\n", f"\n{pad}    ") for line in details)
            ways = slots(action)
            if not branch_list_key(action):
                current, goto = ways[0].target, ways[0].goto
                continue
            for way in ways:
                default = way.key == "defaultBranch"
                condition = "for every other record" if default else self._condition(action, way.holder)
                self.lines.append(f"{pad}  Branch '{way.branch}', {condition}:")
                if way.goto:
                    self.lines.append(f"{pad}    -> continues at action {way.target}")
                elif way.target:
                    self.path(way.target, depth + 2)
                else:
                    self.lines.append(f"{pad}    (ends)")
            return

    def write(self) -> str:
        flow = self.flow
        state = "ON" if flow.get("isEnabled") else "off"
        self.lines.append(
            f"Workflow {flow.get('id', '(new)')} '{flow.get('name') or '(no name)'}': {state}, on "
            f"{object_name(self.object_type)}, revision {flow.get('revisionId', 'none')}"
            + (f", created {flow['createdAt']}" if flow.get("createdAt") else "")
            + (f", updated {flow['updatedAt']}" if flow.get("updatedAt") else "")
        )
        if flow.get("description"):
            self.lines.append(f"Description: {flow['description']}")
        self.enrolment()
        self.settings()
        self.lines.append(f"Actions ({len(self.by_id)}):" if self.by_id else "Actions: none.")
        self.path(str(flow.get("startActionId") or ""), 0)
        for action_id in self.by_id:
            if action_id not in self.done:
                self.lines.append("Not reached from the start:")
                self.path(action_id, 0)
        return "\n".join(self.lines)


def describe_flow(flow: Mapping[str, Any], names: Names | None = None) -> str:
    """*flow* in words, credentials hidden."""
    return _Writer(mask_flow(flow), names or Names()).write()
