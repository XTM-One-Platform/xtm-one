# SPDX-License-Identifier: Apache-2.0

"""The options of a HubSpot property: add some, relabel some, never remove one.

HubSpot replaces the whole list of options at an update, and an option left out
is gone. The list sent is therefore the one just read, plus what is asked.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from app.core.egress import egress_client
from app.integrations.http import required_scopes
from app.integrations.providers.hubspot_definition import (
    DefinitionChangeError,
    Request,
    StoredObjects,
    body_of,
    error_details,
    given,
    keep_definition,
    refuse,
    refuse_kept,
    rows_of,
    tool,
)
from app.integrations.providers.hubspot_records import engagement_type
from app.integrations.providers.hubspot_scope import api_object_type
from app.tools.base import ToolDefinition, ToolResult
from app.tools.effects import Effects

Option = dict[str, Any]

#: What HubSpot takes for an option.
_OPTION_KEYS = ("label", "value", "description", "displayOrder", "hidden")
#: The private app scope that changes the properties of an object type.
_WRITE_SCOPES = {
    "contacts": "crm.schemas.contacts.write",
    "companies": "crm.schemas.companies.write",
    "deals": "crm.schemas.deals.write",
    "quotes": "crm.schemas.quotes.write",
    "tickets": "tickets",
}
_CUSTOM_OBJECT_RE = re.compile(r"2-\d+")


def write_scope(object_type: str) -> str:
    """The scope that changes *object_type*'s properties, ``""`` when it is not known."""
    if _CUSTOM_OBJECT_RE.fullmatch(object_type):
        return "crm.schemas.custom.write"
    return _WRITE_SCOPES.get(object_type, "")


def _find(options: list[Option], wanted: str) -> Option:
    """The option *wanted* names: by its value, else by its label."""
    found = [o for o in options if str(o.get("value")) == wanted] or [o for o in options if o.get("label") == wanted]
    if len(found) == 1:
        return found[0]
    if found:
        raise DefinitionChangeError(f"'{wanted}' is the label of several options: name the option by its value")
    known = ", ".join(f"'{o.get('value')}'" for o in options[:30]) + (", ..." if len(options) > 30 else "")
    raise DefinitionChangeError(f"there is no option '{wanted}'. The options are {known or 'none'}")


def _text(item: Any, key: str) -> str:
    value = item.get(key) if isinstance(item, Mapping) else None
    return "" if value is None else str(value).strip()


def changed_options(stored: list[Option], add: list[Any], relabel: list[Any]) -> list[Option]:
    """*stored* with *relabel* then *add* applied; every stored option stays."""
    options = [{k: o[k] for k in _OPTION_KEYS if o.get(k) is not None} for o in stored]
    touched: list[Option] = []
    for item in relabel:
        name, label = _text(item, "option"), _text(item, "label")
        if not name or not label:
            raise DefinitionChangeError("relabel is a list of {option, label}: the option's value, and its new label")
        option = _find(options, name)
        option["label"] = label
        touched.append(option)
    for item in add:
        given_option = item if isinstance(item, Mapping) else {"label": item}
        label = _text(given_option, "label") or _text(given_option, "value")
        value = _text(given_option, "value") or label
        if not label:
            raise DefinitionChangeError("add is a list of {label, value}")
        same = next((o for o in options if str(o.get("value")) == value), None)
        if same is not None:
            if same.get("label") == label:
                continue
            raise DefinitionChangeError(
                f"there is already an option '{value}', labelled '{same.get('label')}': change its label with relabel"
            )
        orders = [o["displayOrder"] for o in options if isinstance(o.get("displayOrder"), int)]
        # -1 is HubSpot's "after the ordered ones".
        order = -1 if orders and max(orders) < 0 else max(orders, default=-1) + 1
        option = {"label": label, "value": value, "displayOrder": order, "hidden": bool(given_option.get("hidden"))}
        if _text(given_option, "description"):
            option["description"] = _text(given_option, "description")
        options.append(option)
        touched.append(option)
    for option in touched:
        if sum(1 for o in options if o.get("label") == option["label"]) > 1:
            raise DefinitionChangeError(f"two options would have the label '{option['label']}'")
    return options


def option_changes(before: list[Option], after: list[Option]) -> list[str]:
    old, new = ({str(o.get("value")): o for o in options} for options in (before, after))
    lines = [f"- option '{v}' removed (label '{old[v].get('label')}')" for v in old if v not in new]
    for value, option in new.items():
        if value not in old:
            hidden = ", hidden in forms" if option.get("hidden") else ""
            lines.append(f"- option '{value}' added, label '{option.get('label')}'{hidden}")
        elif option.get("label") != old[value].get("label"):
            lines.append(f"- option '{value}': label '{old[value].get('label')}' -> '{option.get('label')}'")
    return lines


def _not_editable(definition: Mapping[str, Any]) -> str:
    """Why the options of a property cannot be changed, else ``""``."""
    metadata = definition.get("modificationMetadata")
    if definition.get("type") != "enumeration":
        return f"it is a {definition.get('type')} property, which has no options of its own"
    if definition.get("externalOptions") or definition.get("referencedObjectType"):
        return "HubSpot fills its options itself (owners, teams and the like)"
    if isinstance(metadata, Mapping) and metadata.get("readOnlyOptions"):
        return "HubSpot does not let the options of this property be changed"
    return ""


class HubSpotProperties(StoredObjects):
    """The property tool of one toolbox."""

    what = "property"
    path = "/crm/v3/properties"

    def __init__(self, request: Request, *, changed: Callable[[str], None], **options: Any) -> None:
        super().__init__(request, used_by=None, **options)
        #: Called with an object type once its properties may have changed.
        self._changed = changed

    def _refusal(self, resp: httpx.Response | None, err: str, where: str, scope: str) -> str:
        if resp is not None and resp.status_code == 404:
            return f"Error: HubSpot has no property {where}. list_hubspot_properties gives the names."
        if resp is not None and resp.status_code == 403 and not required_scopes(resp):
            needed = scope or "that gives access to the properties of this object type"
            err = f"{err} The permission it needs here is the private app scope {needed}."
        words = error_details(resp)
        return err if not words or words in err else f"{err} HubSpot: {words}"

    async def _property(
        self, client: httpx.AsyncClient, path: str, where: str, scope: str
    ) -> tuple[dict[str, Any], str]:
        resp, err = await self._call(client, "get", path, f"read property {where}")
        if err:
            return {}, self._refusal(resp, err, where, scope)
        definition = body_of(resp)
        return definition, "" if definition.get("name") else f"Error: HubSpot gave no definition of property {where}."

    async def update_hubspot_property_options(
        self,
        object_type: str,
        property_name: str,
        add: Any = None,
        relabel: Any = None,
        updated_at: str = "",
        preview: bool = False,
    ) -> ToolResult:
        """Add options to a property or change the label of some."""
        api_type = engagement_type(object_type) or api_object_type(object_type)
        name = str(property_name or "").strip()
        if not api_type or not name:
            return refuse("Error: pass object_type and property_name (list_hubspot_properties gives the names).")
        path, where = f"/{quote(api_type, safe='')}/{quote(name, safe='')}", f"{name} of {api_type}"
        scope = write_scope(api_type)
        async with egress_client(timeout=60) as client:
            before, err = await self._property(client, path, where, scope.replace(".write", ".read"))
            err = err or self._moved({**before, "id": where}, updated_at)
            if err:
                return refuse(err)
            stored = rows_of(before, "options")
            reason = _not_editable(before)
            if reason:
                return refuse(f"Error: the options of property {where} cannot be changed: {reason}.")
            try:
                asked = [given(value, list, key) or [] for key, value in (("add", add), ("relabel", relabel))]
                if not any(asked):
                    raise DefinitionChangeError("pass add and/or relabel")
                options = changed_options(stored, *asked)
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was changed.")
            title = f"property {where} '{before.get('label') or ''}'"
            changes = option_changes(stored, options)
            if not changes:
                return ToolResult(tool_call_id="", content=f"Nothing to change: {title} is already so.")
            if preview:
                lines = [f"Preview of {title}, {len(stored)} options now. Nothing was written.", *changes]
                lines.append(f"To apply it, send the same call with updated_at {before.get('updatedAt') or '(none)'}.")
                return ToolResult(tool_call_id="", content="\n".join(lines))
            stamp = re.sub(r"\D", "", str(before.get("updatedAt") or ""))[:14]
            file_name = f"hubspot-property-{api_type}-{name}-{stamp}.json"
            ref, kept, err = await keep_definition(self._persist, before, file_name)
            if err or ref is None:
                return refuse(err)
            resp, failed = await self._call(
                client, "patch", path, f"change the options of property {where}", json={"options": options}
            )
            self._changed(api_type)
            if failed:
                end = (
                    "Whether the change was applied is unknown: read the property before trying again."
                    if self._unknown(resp)
                    else "Nothing was changed."
                )
                return refuse_kept(f"{self._refusal(resp, failed, where, scope)} {end}", kept, ref)
            after, err = await self._property(client, path, where, scope.replace(".write", ".read"))
        if err:
            return refuse_kept(
                f"HubSpot accepted the change to {title}, but it could not be read back: {err}", kept, ref
            )
        now = rows_of(after, "options")
        lines = [f"Updated {title}, {len(now)} options now. What changed, read back from HubSpot:"]
        lines += option_changes(stored, now) or ["- nothing: HubSpot kept the options as they were"]
        other = option_changes(options, now)
        if other:
            lines += ["HubSpot stored this differently from what was asked:", *other]
        return ToolResult(tool_call_id="", content="\n".join([*lines, kept]), files=[ref])

    def handlers(self) -> dict[str, Callable[..., Awaitable[Any]]]:
        return {"update_hubspot_property_options": self.update_hubspot_property_options}


def property_definitions(source: str) -> list[ToolDefinition]:
    """The property tool's definition (``hubspot.build_tools`` adds its scopes)."""
    text = {"type": "string"}
    return [
        tool(
            source,
            "update_hubspot_property_options",
            Effects.CHANGES,
            "Add options to an existing HubSpot dropdown, radio or checkbox property, or change an option's label. No "
            "option is removed and no value changes. The previous definition is kept as a file and the difference is "
            "returned.",
            {
                "object_type": {"type": "string", "description": "e.g. contacts, companies, deals, tickets or 2-123"},
                "property_name": {"type": "string", "description": "Internal name, e.g. hs_lead_status"},
                "add": {
                    "type": "array",
                    "description": "New options, put last. The value is what records hold; the label by default",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": text,
                            "value": text,
                            "description": text,
                            "hidden": {"type": "boolean", "description": "Not offered in forms"},
                        },
                        "required": ["label"],
                    },
                },
                "relabel": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "option": {"type": "string", "description": "Its value, or its current label"},
                            "label": {"type": "string", "description": "New label"},
                        },
                        "required": ["option", "label"],
                    },
                },
                "updated_at": {
                    "type": "string",
                    "description": "Its updated time when previewed (refused if it changed since)",
                    "default": "",
                },
                "preview": {"type": "boolean", "description": "Show the result, write nothing", "default": False},
            },
            ["object_type", "property_name"],
        ),
    ]
