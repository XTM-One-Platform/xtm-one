# SPDX-License-Identifier: Apache-2.0

"""HubSpot forms: their definition in words, and the changes made on it.

A form is an ordered list of rows (``fieldGroups``): a row holds text, fields
side by side, or both. A field may hold conditional fields (``dependentFields``).
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple

from app.integrations.providers.hubspot_definition import DefinitionChangeError, apply_changes, diff, run_operations
from app.integrations.providers.hubspot_records import html_to_text
from app.integrations.providers.hubspot_workflow_text import OBJECT_NAMES

Form = dict[str, Any]
Field = dict[str, Any]

#: What a change writes; the rest of a definition is HubSpot's own.
EDITABLE = ("name", "fieldGroups", "configuration", "displayOptions", "legalConsentOptions")
FIELD_TYPES = (
    "email",
    "phone",
    "mobile_phone",
    "single_line_text",
    "multi_line_text",
    "number",
    "single_checkbox",
    "multiple_checkboxes",
    "dropdown",
    "radio",
    "datepicker",
    "file",
    "payment_link_radio",
)
_CHOICES = frozenset({"multiple_checkboxes", "dropdown", "radio", "payment_link_radio"})
_NEW_EDITOR = "V4"
#: Lists HubSpot gives back in an order of its own.
_UNORDERED = frozenset({"notifyRecipients", "blockedEmailDomains"})


def is_new_editor(form: Mapping[str, Any]) -> bool:
    """Whether *form* was made in HubSpot's new editor, which its API reads and never writes."""
    return str((form.get("configuration") or {}).get("embedType") or "").upper() == _NEW_EDITOR


def _rows(form: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [g for g in form.get("fieldGroups") or [] if isinstance(g, dict)]


# ── Finding a field ─────────────────────────────────────────────────────────


class Place(NamedTuple):
    """Where a field is: its row, and the conditional entries that hold it (``None`` at the top)."""

    field: Field
    row: int
    holder: list[Any] | None


def _places(form: Mapping[str, Any]) -> Iterator[Place]:
    def inside(field: Field, row: int) -> Iterator[Place]:
        held = field.get("dependentFields")
        for entry in held if isinstance(held, list) else []:
            child = entry.get("dependentField") if isinstance(entry, dict) else None
            if isinstance(child, dict):
                yield Place(child, row, held)
                yield from inside(child, row)

    for row, group in enumerate(_rows(form)):
        for field in group.get("fields") or []:
            if isinstance(field, dict):
                yield Place(field, row, None)
                yield from inside(field, row)


def _find(form: Mapping[str, Any], ref: Any) -> Place:
    wanted = str(ref or "").strip()
    if not wanted:
        raise DefinitionChangeError("pass field, the property the field fills (e.g. email)")
    type_id, _, name = wanted.rpartition("/")
    found = [
        p
        for p in _places(form)
        if p.field.get("name") == name and (not type_id or str(p.field.get("objectTypeId")) == type_id)
    ]
    if not found:
        known = ", ".join(dict.fromkeys(str(p.field.get("name")) for p in _places(form)))
        raise DefinitionChangeError(f"the form has no field '{wanted}'. Its fields: {known or 'none'}")
    if len(found) > 1:
        ways = ", ".join(dict.fromkeys(f"{p.field.get('objectTypeId')}/{name}" for p in found))
        raise DefinitionChangeError(f"the form has {len(found)} fields '{wanted}': name one of {ways}")
    return found[0]


def _find_top(form: Mapping[str, Any], ref: Any) -> Place:
    place = _find(form, ref)
    if place.holder is not None:
        raise DefinitionChangeError(f"'{ref}' is a conditional field: name the field that shows it")
    return place


# ── Operations ──────────────────────────────────────────────────────────────


def complete_field(field: Any) -> Field:
    """*field* with what HubSpot requires and the caller left out."""
    if not isinstance(field, Mapping) or not field.get("name") or field.get("fieldType") not in FIELD_TYPES:
        raise DefinitionChangeError(
            f"a new field needs name (the property) and fieldType, one of {', '.join(FIELD_TYPES)}"
        )
    kind = str(field["fieldType"])
    full: Field = {
        "objectTypeId": "0-1",
        "label": str(field["name"]),
        "required": False,
        "hidden": False,
        "dependentFields": [],
    }
    if kind in _CHOICES:
        if not field.get("options"):
            raise DefinitionChangeError(f"a {kind} field needs options, a list of {{value, label}}")
        full["defaultValues"] = []
    if kind == "email":
        full["validation"] = {"blockedEmailDomains": [], "useDefaultBlockList": False}
    elif kind in ("phone", "mobile_phone"):
        full["validation"] = {"minAllowedDigits": 7, "maxAllowedDigits": 20}
    if kind == "phone":
        full["useCountryCodeSelect"] = False
    if kind == "file":
        full["allowMultipleFiles"] = False
    full |= copy.deepcopy(dict(field))
    if kind in _CHOICES:
        options = [o if isinstance(o, Mapping) else {"value": o} for o in full["options"]]
        full["options"] = [
            {"label": str(o.get("value")), "displayOrder": n} | dict(o) for n, o in enumerate(options) if "value" in o
        ]
    return full


def _row_of(field: Field) -> dict[str, Any]:
    return {"groupType": "default_group", "richTextType": "text", "fields": [field]}


def _insert(form: Form, field: Field, op: Mapping[str, Any]) -> None:
    rows = form.setdefault("fieldGroups", [])
    after = str(op.get("after") or "").strip()
    if after == "start":
        rows.insert(0, _row_of(field))
    elif not after:
        rows.append(_row_of(field))
    else:
        place = _find_top(form, after)
        if op.get("same_row"):
            fields = rows[place.row]["fields"]
            fields.insert(next(n for n, f in enumerate(fields) if f is place.field) + 1, field)
        else:
            rows.insert(place.row + 1, _row_of(field))


def _take(form: Form, place: Place) -> None:
    """Remove a field; its row goes too when nothing is left in it."""
    rows = form["fieldGroups"]
    if place.holder is not None:
        place.holder[:] = [e for e in place.holder if e.get("dependentField") is not place.field]
        return
    row = rows[place.row]
    row["fields"] = [f for f in row["fields"] if f is not place.field]
    if not row["fields"] and not row.get("richText"):
        del rows[place.row]


def _rename(form: Form, op: Mapping[str, Any]) -> None:
    name = str(op.get("name") or "").strip()
    if not name:
        raise DefinitionChangeError("pass name")
    form["name"] = name


def _add_field(form: Form, op: Mapping[str, Any]) -> None:
    field = complete_field(op.get("definition"))
    same = [
        p
        for p in _places(form)
        if (p.field.get("name"), p.field.get("objectTypeId")) == (field["name"], field["objectTypeId"])
    ]
    if same:
        raise DefinitionChangeError(f"the form already has a field '{field['name']}': use change_field")
    _insert(form, field, op)


def _change_field(form: Form, op: Mapping[str, Any]) -> None:
    apply_changes(_find(form, op.get("field")).field, op, {})


def _move_field(form: Form, op: Mapping[str, Any]) -> None:
    place = _find_top(form, op.get("field"))
    after = str(op.get("after") or "").strip()
    if after and after != "start" and _find_top(form, after).field is place.field:
        raise DefinitionChangeError("a field cannot be moved after itself")
    _take(form, place)
    _insert(form, place.field, op)


def _remove_field(form: Form, op: Mapping[str, Any]) -> None:
    _take(form, _find(form, op.get("field")))


def _set_text(form: Form, op: Mapping[str, Any]) -> None:
    rows, html = form.setdefault("fieldGroups", []), str(op.get("html") or "")
    number = "" if op.get("row") is None else str(op["row"])
    if not number:
        if not html:
            raise DefinitionChangeError("pass html, and row to change the text of an existing row")
        text_row = {"groupType": "default_group", "richTextType": "text", "richText": html, "fields": []}
        after = str(op.get("after") or "").strip()
        at = 0 if after == "start" else _find_top(form, after).row + 1 if after else len(rows)
        rows.insert(at, text_row)
        return
    if not number.isdigit() or not 1 <= int(number) <= len(rows):
        raise DefinitionChangeError(f"row is a number from 1 to {len(rows)}, as the form is read")
    row = rows[int(number) - 1]
    if html:
        row["richText"] = html
    else:
        row.pop("richText", None)
        if not row.get("fields"):
            del rows[int(number) - 1]


def _change_settings(form: Form, op: Mapping[str, Any]) -> None:
    own = "HubSpot sets it"
    protected = {k: own for k in form if k not in EDITABLE} | {
        "name": "use rename",
        "fieldGroups": "use the field operations and set_text",
    }
    paths = [*(op.get("set") or {}), *(op.get("unset") or [])]
    for path in paths:
        first = str(path).strip().strip("/").split("/")[0]
        if first not in EDITABLE:
            protected.setdefault(first, f"settings start with {', '.join(EDITABLE[2:])}")
    apply_changes(form, op, protected)


OPERATIONS = {
    "rename": _rename,
    "add_field": _add_field,
    "change_field": _change_field,
    "move_field": _move_field,
    "remove_field": _remove_field,
    "set_text": _set_text,
    "change_settings": _change_settings,
}


def apply_operations(form: Mapping[str, Any], operations: Any) -> Form:
    return run_operations(form, operations, OPERATIONS)


# ── What is written ─────────────────────────────────────────────────────────


def update_body(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """The components of *after* that differ: HubSpot leaves those not sent as they are."""
    return {k: after[k] for k in EDITABLE if k in after and after[k] != before.get(k)}


def new_form(base: Mapping[str, Any], *, name: str, now: str) -> Form:
    """The body that creates a legacy-editor form from *base* (``{}``: from nothing)."""
    form: Form = {k: copy.deepcopy(base[k]) for k in EDITABLE if base.get(k) is not None}
    form["name"] = name or str(base.get("name") or "")
    configuration = form.setdefault("configuration", {})
    if isinstance(configuration, dict):
        configuration.pop("embedType", None)
    form.setdefault("fieldGroups", [])
    form.setdefault("legalConsentOptions", {"type": "none"})
    return form | {"formType": "hubspot", "archived": False, "createdAt": now, "updatedAt": now}


# ── Differences ─────────────────────────────────────────────────────────────


def _key(field: Mapping[str, Any]) -> str:
    return f"{field.get('objectTypeId')}/{field.get('name')}"


def _labelled(field: Mapping[str, Any]) -> str:
    return f"field {field.get('name')} '{field.get('label') or ''}'"


def differences(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """What differs, a field named by its property rather than by its position."""
    out: list[str] = []
    settings = [{k: v for k, v in f.items() if k in EDITABLE and k != "fieldGroups"} for f in (before, after)]
    diff(settings[0], settings[1], "", out, _UNORDERED)
    old, new = ({_key(f): f for g in _rows(form) for f in g.get("fields") or []} for form in (before, after))
    count = sum(len(g.get("fields") or []) for form in (before, after) for g in _rows(form))
    if count != len(old) + len(new):
        diff(before.get("fieldGroups"), after.get("fieldGroups"), "fieldGroups", out, _UNORDERED)
        return out
    out += [f"- {_labelled(old[k])} removed" for k in old if k not in new]
    out += [f"- {_labelled(new[k])} added: {_field_text(new[k])}" for k in new if k not in old]
    for key in old:
        if key in new:
            diff(old[key], new[key], f"field {old[key].get('name')}", out, _UNORDERED)
    kept = [[k for k in fields if k in old and k in new] for fields in (old, new)]
    layout = [
        [
            (
                g.get("groupType"),
                g.get("richTextType"),
                g.get("richText"),
                [k for f in g.get("fields") or [] if (k := _key(f)) in old and k in new],
            )
            for g in _rows(form)
        ]
        for form in (before, after)
    ]
    texts = [[row[2] for row in rows if row[2]] for rows in layout]
    if texts[0] != texts[1]:
        diff(texts[0], texts[1], "text between the fields", out)
    if kept[0] != kept[1]:
        names = [", ".join(k.partition("/")[2] for k in order) for order in kept]
        out.append(f"- order of the fields: {names[0]} -> {names[1]}")
    elif texts[0] == texts[1] and [r for r in layout[0] if r[2] or r[3]] != [r for r in layout[1] if r[2] or r[3]]:
        out.append("- the rows that hold the fields changed")
    return out


# ── In words ────────────────────────────────────────────────────────────────


def _field_text(field: Mapping[str, Any]) -> str:
    parts = [
        str(field.get("fieldType") or "?"),
        "required" if field.get("required") else "optional",
        "HIDDEN" if field.get("hidden") else "visible",
    ]
    default = field.get("defaultValue") or ", ".join(map(str, field.get("defaultValues") or []))
    parts += [
        f"{label}: {value}"
        for label, value in (
            ("default", default),
            ("placeholder", field.get("placeholder")),
            ("help text", html_to_text(field.get("description"))),
        )
        if value
    ]
    validation = {k: v for k, v in (field.get("validation") or {}).items() if v}
    if validation:
        parts.append("validation: " + ", ".join(f"{k} {v}" for k, v in validation.items()))
    options = [
        str(o.get("value")) if o.get("value") == o.get("label") else f"{o.get('value')} ({o.get('label')})"
        for o in field.get("options") or []
    ]
    if options:
        parts.append(f"options: {', '.join(options)}")
    return " | ".join(parts)


def _condition(condition: Mapping[str, Any]) -> str:
    values = condition.get("values") or [condition.get("value")]
    bounds = [condition.get("rangeStart"), condition.get("rangeEnd")]
    shown = ", ".join(str(v) for v in [*values, *bounds] if v not in (None, ""))
    return f"{str(condition.get('operator') or '').replace('_', ' ')} {shown}".strip()


def _field_lines(field: Mapping[str, Any], mark: str, indent: str = "") -> list[str]:
    type_id = str(field.get("objectTypeId") or "")
    of = OBJECT_NAMES.get(type_id, type_id)
    lines = [f"{indent}{mark} {field.get('name')} ({of}) '{field.get('label') or ''}' | {_field_text(field)}"]
    for entry in field.get("dependentFields") or []:
        child = entry.get("dependentField") if isinstance(entry, Mapping) else None
        if isinstance(child, Mapping):
            when = _condition(entry.get("dependentCondition") or {})
            lines += _field_lines(child, f"- shown when {field.get('name')} {when}:", f"{indent}   ")
    return lines


def _consent_lines(consent: Mapping[str, Any]) -> list[str]:
    kind = str(consent.get("type") or "none")
    lines = [f"Consent: {kind.replace('_', ' ')}"]
    for key, value in consent.items():
        if key == "communicationsCheckboxes":
            for box in value or []:
                need = "required" if box.get("required") else "optional"
                label = html_to_text(box.get("label"))
                lines.append(f"- checkbox '{label}' | {need} | subscription {box.get('subscriptionTypeId')}")
        elif key != "type" and value not in (None, "", []):
            lines.append(f"- {key}: {html_to_text(value) if isinstance(value, str) else value}")
    return lines


def describe_form(form: Mapping[str, Any]) -> str:
    """The whole form in words, its fields in order."""
    configuration, display = form.get("configuration") or {}, form.get("displayOptions") or {}
    editor = (
        "new editor (v4): HubSpot's API reads it and refuses to change it"
        if is_new_editor(form)
        else "legacy editor: it can be changed here"
    )
    lines = [
        f"Form {form.get('id') or '(new)'} '{form.get('name') or ''}' | type {form.get('formType')} | {editor}",
        f"Created {form.get('createdAt')} | updated {form.get('updatedAt')}"
        + (" | ARCHIVED" if form.get("archived") else ""),
        "Fields, in order (rows are numbered; fields of one row are side by side):",
    ]
    for number, group in enumerate(_rows(form), start=1):
        text = html_to_text(group.get("richText"))
        if text or group.get("richText"):
            lines.append(f"{number}. text: {text or group['richText']}")
        kind = group.get("groupType")
        special = f" [{kind}]" if kind not in (None, "default_group") else ""
        for field in group.get("fields") or []:
            lines += _field_lines(field, f"{number}.{special}")
    if not _rows(form):
        lines.append("- none")
    lines += _consent_lines(form.get("legalConsentOptions") or {})
    lines.append(f"Submit button: {display.get('submitButtonText') or '(HubSpot default)'}")
    after = configuration.get("postSubmitAction") or {}
    if after:
        value = str(after.get("value") or "")
        shown = html_to_text(value) if after.get("type") == "thank_you" else value
        lines.append(f"After it is sent: {str(after.get('type')).replace('_', ' ')}: {shown}")
    recipients = ", ".join(map(str, configuration.get("notifyRecipients") or [])) or "nobody"
    owner = ", and the contact's owner" if configuration.get("notifyContactOwner") else ""
    lines.append(f"Notified of a submission: {recipients}{owner}")
    told = {"postSubmitAction", "notifyRecipients", "notifyContactOwner", "embedType"}
    other = [f"{k}: {v}" for k, v in configuration.items() if k not in told and v not in (None, "", [])]
    other += [f"{k}: {display[k]}" for k in ("theme", "renderRawHtml", "cssClass") if display.get(k)]
    if other:
        lines.append(f"Settings: {' | '.join(other)}")
    return "\n".join(lines)
