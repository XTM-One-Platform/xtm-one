# SPDX-License-Identifier: Apache-2.0

"""HubSpot form tools: read, create, copy, edit and delete a form.

HubSpot's API writes the forms of its legacy editor only. A form of the new
editor (``configuration.embedType`` V4) is read-only through it: that is said
before the write, with the way round (a copy, which is a legacy form).
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.providers.hubspot_definition import (
    DefinitionChangeError,
    Request,
    StoredObjects,
    body_of,
    definition_from_file,
    given,
    keep_definition,
    refuse,
    refuse_kept,
    tool,
)
from app.integrations.providers.hubspot_form_model import (
    OPERATIONS,
    Form,
    apply_operations,
    describe_form,
    differences,
    is_new_editor,
    new_form,
    update_body,
)
from app.integrations.providers.hubspot_records import split_ids
from app.llm.base import FileRef
from app.tools.base import FileContext, ToolDefinition, ToolResult
from app.tools.effects import Effects

_READ_MAX = 10
_FORM_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_NO_ID = "Error: pass form_id: a form id (list_hubspot_forms gives it) or its HubSpot editor link."


def form_id_of(value: Any) -> str:
    """The form id *value* is or links to, else ``""``."""
    found = _FORM_ID_RE.search(str(value or ""))
    return found.group(0) if found else ""


def _read_only(form: Mapping[str, Any]) -> str:
    return (
        f"Error: form {form.get('id')} '{form.get('name') or ''}' was made in HubSpot's new form editor (v4). HubSpot's "
        "API only reads those: it refuses to change them (403). Nothing was written. Either change it in HubSpot, or "
        f"make a copy with create_hubspot_form(copy_from='{form.get('id')}'): the copy is a legacy-editor form, which "
        "can be changed here; pages and workflows go on using the original until they are pointed at the copy."
    )


class HubSpotForms(StoredObjects):
    """The form tools of one toolbox."""

    what = "form"
    path = "/marketing/v3/forms"
    scopes = "forms"

    def __init__(self, request: Request, *, changed: Callable[[], None], **options: Any) -> None:
        super().__init__(request, **options)
        #: Called once the account's forms may have changed: what lists them reads them again.
        self._changed = changed

    async def get_hubspot_form(self, form_ids: Any, definition: bool = False) -> ToolResult:
        """One or several forms in full."""
        asked = split_ids(form_ids)
        ids = list(dict.fromkeys(form_id_of(i) for i in asked))
        if not ids or "" in ids:
            return refuse(_NO_ID)
        if len(ids) > _READ_MAX:
            return refuse(f"Error: read at most {_READ_MAX} forms at once.")
        parts: list[str] = []
        read = 0
        async with egress_client(timeout=60) as client:
            used, unread = await self._used_by(client, ids) if self._used_by else ({}, "")
            for form_id in ids:
                form, err = await self._get(client, form_id)
                if err:
                    parts.append(err)
                    continue
                read += 1
                text = describe_form(form)
                if self._used_by:
                    lines = "\n".join(f"- {line}" for line in used.get(form_id, []))
                    text += f"\nWorkflows that use it:\n{lines}" if lines else "\nWorkflows that use it: none found."
                if definition:
                    text += f"\nDefinition:\n{json.dumps(form, ensure_ascii=False, indent=2)}"
                parts.append(text)
        if unread:
            parts.append(f"Note: not all workflows were read ({' '.join(unread.split())[:300]}).")
        return ToolResult(tool_call_id="", content="\n\n".join(parts), is_error=not read)

    async def _keep(self, form: Form) -> tuple[FileRef | None, str, str]:
        stamp = re.sub(r"\D", "", str(form.get("updatedAt") or ""))[:14]
        ref, line, err = await keep_definition(self._persist, form, f"hubspot-form-{form.get('id')}-{stamp}.json")
        return ref, f"{line} create_hubspot_form with definition_file_id makes a form from it.", err

    async def _start(
        self, client: httpx.AsyncClient, form: Any, updated_at: Any = ""
    ) -> tuple[Form, ToolResult | None]:
        form_id = form_id_of(form)
        if not form_id:
            return {}, refuse(_NO_ID)
        stored, err = await self._get(client, form_id)
        err = err or self._moved(stored, updated_at)
        return stored, refuse(err) if err else None

    async def update_hubspot_form(
        self, form_id: str, operations: Any, updated_at: str = "", preview: bool = False
    ) -> ToolResult:
        """Apply *operations* to a form and answer with what changed."""
        async with egress_client(timeout=60) as client:
            before, refused = await self._start(client, form_id, updated_at)
            if refused:
                return refused
            if is_new_editor(before):
                return refuse(_read_only(before))
            try:
                changed = apply_operations(before, given(operations, list, "operations"))
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was changed.")
            found = str(before["id"])
            title = f"form {found} '{changed.get('name') or ''}'"
            body = update_body(before, changed)
            if not body:
                return ToolResult(tool_call_id="", content=f"Nothing to change: {title} is already so.")
            if preview:
                lines = [f"Preview of {title}. Nothing was written.", *differences(before, changed)]
                lines += await self._uses(client, found)
                lines.append(f"To apply it, send the same operations with updated_at {before.get('updatedAt')}.")
                return ToolResult(tool_call_id="", content="\n".join(lines))
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            resp, failed = await self._call(client, "patch", f"/{found}", f"update form {found}", json=body)
            self._changed()
            if failed:
                end = (
                    f"Whether the change was applied is unknown: read form {found} before trying again."
                    if self._unknown(resp)
                    else "Nothing was changed."
                )
                return refuse_kept(f"{self._explain(resp, failed, found)} {end}", kept, ref)
            after, err = await self._get(client, found)
        if err:
            return refuse_kept(
                f"HubSpot accepted the change to {title}, but it could not be read back: {err}", kept, ref
            )
        lines = [f"Updated {title}. What changed, read back from HubSpot:"]
        lines += differences(before, after) or ["- nothing: HubSpot kept the form as it was"]
        other = differences(changed, after)
        if other:
            lines += ["HubSpot stored this differently from what was asked:", *other]
        return ToolResult(tool_call_id="", content="\n".join([*lines, kept]), files=[ref])

    async def _base(
        self,
        client: httpx.AsyncClient,
        copy_from: str,
        definition: Any,
        definition_file_id: str,
        file_context: FileContext | None,
    ) -> Form:
        """The definition a new form starts from."""
        if sum(1 for source in (copy_from, definition, definition_file_id) if source) > 1:
            raise DefinitionChangeError("pass only one of copy_from, definition and definition_file_id")
        if copy_from:
            form_id = form_id_of(copy_from)
            source, err = await self._get(client, form_id) if form_id else ({}, _NO_ID)
            if err:
                raise DefinitionChangeError(err.removeprefix("Error: ").rstrip("."))
            return source
        if definition_file_id:
            definition = await definition_from_file(file_context, definition_file_id, "form")
        return given(definition, dict, "definition") or {}

    async def create_hubspot_form(
        self,
        name: str = "",
        copy_from: str = "",
        definition: Any = None,
        definition_file_id: str = "",
        operations: Any = None,
        preview: bool = False,
        file_context: FileContext | None = None,
    ) -> ToolResult:
        """Create a form from nothing, a definition, a kept file or an existing form."""
        async with egress_client(timeout=60) as client:
            try:
                base = await self._base(client, copy_from, definition, definition_file_id, file_context)
                named = str(name or "").strip() or (f"Copy of {base.get('name')}" if copy_from else "")
                now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                form = new_form(base, name=named, now=now)
                changes = given(operations, list, "operations")
                if changes:
                    form = apply_operations(form, changes)
                if not form["name"]:
                    raise DefinitionChangeError("pass name")
                if not any(group.get("fields") for group in form["fieldGroups"]):
                    raise DefinitionChangeError("a form needs a field: add one with operations (add_field)")
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was created.")
            note = (
                "\nThe form copied is of HubSpot's new editor; the copy is a legacy-editor form, with what HubSpot's API "
                "gives of the original. Compare the two in HubSpot before using it."
                if is_new_editor(base)
                else ""
            )
            if preview:
                return ToolResult(
                    tool_call_id="", content=f"Preview. Nothing was created.\n{describe_form(form)}{note}"
                )
            resp, err = await self._call(client, "post", "", "create a form", json=form)
            self._changed()
            if err:
                unknown = "Whether it was created is unknown: list_hubspot_forms tells."
                end = unknown if self._unknown(resp) else "Nothing was created."
                return refuse(f"{self._explain(resp, err)} {end}")
            created = str(body_of(resp).get("id") or "")
            stored, err = await self._get(client, created) if created else ({}, "HubSpot gave no id")
        if err:
            return ToolResult(
                tool_call_id="", content=f"Created form {created}. It could not be read back: {err}{note}"
            )
        text = f"Created form {created}.\n{describe_form(stored)}"
        other = differences(form, stored) if copy_from or definition or definition_file_id else []
        fields = [line for line in other if line.startswith(("- field", "- order", "- text"))]
        if fields:
            text += "\n" + "\n".join(["HubSpot stored this differently from what was asked:", *fields])
        return ToolResult(tool_call_id="", content=text + note)

    async def delete_hubspot_form(self, form_id: str, updated_at: str = "", preview: bool = False) -> ToolResult:
        """Delete a form, its definition kept first."""
        async with egress_client(timeout=60) as client:
            before, refused = await self._start(client, form_id, updated_at)
            if refused:
                return refused
            found = str(before["id"])
            title = f"form {found} '{before.get('name') or ''}'"
            used = await self._uses(client, found)
            effect = "It stops accepting submissions at once, and HubSpot deletes it for good after 3 months."
            if preview:
                lines = [f"Preview: {title} would be deleted. Nothing was written. {effect}", *used]
                lines.append(f"To delete it, call again with updated_at {before.get('updatedAt')}.")
                return ToolResult(tool_call_id="", content="\n".join(lines))
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            resp, failed = await self._call(client, "delete", f"/{found}", f"delete form {found}")
            self._changed()
        if failed:
            end = "Whether it was deleted is unknown: read it again." if self._unknown(resp) else "It was not deleted."
            return refuse_kept(f"{self._explain(resp, failed, found)} {end}", kept, ref)
        return ToolResult(tool_call_id="", content="\n".join([f"Deleted {title}. {effect}", *used, kept]), files=[ref])

    def handlers(self) -> dict[str, Callable[..., Awaitable[Any]]]:
        return {
            "get_hubspot_form": self.get_hubspot_form,
            "create_hubspot_form": self.create_hubspot_form,
            "update_hubspot_form": self.update_hubspot_form,
            "delete_hubspot_form": self.delete_hubspot_form,
        }


# ── Definitions ─────────────────────────────────────────────────────────────

_ID = {"type": "string", "description": "Form id or HubSpot editor link"}
_UPDATED = {"type": "string", "description": "Its updated time when read (refused if it changed since)", "default": ""}
_OPERATIONS: dict[str, Any] = {
    "type": "array",
    "description": (
        "Changes, applied in order. rename {name}; add_field {definition, after, same_row}; change_field {field, set, "
        "unset}, e.g. set {'label': 'Work email', 'required': true}; move_field {field, after, same_row}; remove_field "
        "{field}; set_text {row, html} (html empty removes it; no row adds a text row, placed by after); "
        "change_settings {set, unset}, e.g. displayOptions/submitButtonText, configuration/postSubmitAction, "
        "configuration/notifyRecipients, legalConsentOptions."
    ),
    "items": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(OPERATIONS)},
            "name": {"type": "string"},
            "field": {"type": "string", "description": "Property of the field, or objectTypeId/property"},
            "definition": {
                "type": "object",
                "description": (
                    "New field: name (property), fieldType, label, and as needed required, hidden, defaultValue, "
                    "placeholder, description, options [{value, label}], dependentFields, objectTypeId (contacts)"
                ),
            },
            "after": {"type": "string", "description": "Field it follows, or start; the end by default"},
            "same_row": {"type": "boolean", "description": "Beside that field, not under it"},
            "row": {"type": "integer", "description": "Row number, as the form is read"},
            "html": {"type": "string"},
            "set": {"type": "object", "description": "Path (keys and list positions from 0, joined by /) to value"},
            "unset": {"type": "array", "items": {"type": "string"}, "description": "Paths to remove"},
        },
        "required": ["op"],
    },
}


def form_definitions(source: str) -> list[ToolDefinition]:
    """The form tools' definitions (``hubspot.build_tools`` adds their scopes)."""
    preview = {"type": "boolean", "description": "Show the result, write nothing", "default": False}
    return [
        tool(
            source,
            "get_hubspot_form",
            Effects.READ,
            "Read HubSpot forms in full: every field in order (property, label, type, required, hidden, options, "
            "conditions), consent, submit button, what follows, who is notified, workflows that use it, and whether it "
            "can be changed here. definition=true adds the exact JSON.",
            {
                "form_ids": {"type": "string", "description": "Form ids or links, comma-separated (10 at most)"},
                "definition": {"type": "boolean", "default": False},
            },
            ["form_ids"],
        ),
        tool(
            source,
            "create_hubspot_form",
            Effects.ADDS,
            "Create a HubSpot form (legacy editor): from nothing, a copy of one (copy_from), or a definition as "
            "get_hubspot_form gives it. operations (see update_hubspot_form) then change it.",
            {
                "name": {"type": "string", "default": ""},
                "copy_from": {**_ID, "default": ""},
                "definition": {"type": "object"},
                "definition_file_id": {"type": "string", "description": "A definition kept as a file", "default": ""},
                "operations": {"type": "array", "items": {"type": "object"}},
                "preview": preview,
            },
            workspace_files=("definition_file_id",),
        ),
        tool(
            source,
            "update_hubspot_form",
            Effects.CHANGES,
            "Change a HubSpot form by operations: name, fields, texts, settings. The rest stays as it is; the change is "
            "live at once. The previous definition is kept as a file and the difference is returned. The preview names "
            "the workflows that use it. HubSpot's API cannot change a form of its new editor (v4): copy it.",
            {"form_id": _ID, "operations": _OPERATIONS, "updated_at": _UPDATED, "preview": preview},
            ["form_id", "operations"],
        ),
        tool(
            source,
            "delete_hubspot_form",
            Effects.DELETES,
            "Delete a HubSpot form: it stops accepting submissions. Its definition is kept as a file first. Preview "
            "names the workflows that use it.",
            {"form_id": _ID, "updated_at": _UPDATED, "preview": preview},
            ["form_id"],
        ),
    ]
