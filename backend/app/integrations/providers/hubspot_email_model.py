# SPDX-License-Identifier: Apache-2.0

"""HubSpot marketing emails: their text, and the exact replacements made in it.

The text of an email is held by its modules (``content.widgets``, and
``content.widgetContainers`` in older templates), as the strings of each
module's ``body``. A replacement changes those strings and nothing else.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, MutableMapping, MutableSequence
from typing import Any, NamedTuple

from app.integrations.providers.hubspot_definition import DefinitionChangeError, apply_changes, diff, run_operations
from app.integrations.providers.hubspot_records import html_to_text

Email = dict[str, Any]

#: What a change writes; the rest of an email is HubSpot's own.
EDITABLE = (
    "name",
    "subject",
    "from",
    "language",
    "campaign",
    "content",
    "subscriptionDetails",
    "to",
    "webversion",
    "activeDomain",
)
_PREVIEW = "preview_text"
_TEXT_PARTS = ("widgets", "widgetContainers", "smartFields")
#: Keys of a module's body that hold its layout, never its text.
_LAYOUT_KEYS = frozenset(
    {"path", "schema_version", "module_id", "id", "name", "type", "css", "css_class", "child_css", "style", "styles"}
    | {"hs_wrapper_css", "hs_enable_module_padding", "parent_widget_container", "deleted_at"}
)
#: The strings of a body that are read as text, the main one first.
_READ_KEYS = ("html", "value", "text", "rich_text", "content", "alt", "destination", "link", "url", "src")
_TOKEN_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_WHERE = ("subject", _PREVIEW, "body")
_ABSENT = object()
#: Settings that are off when HubSpot leaves them out.
_FALSE_WHEN_ABSENT = frozenset({"to/limitSendFrequency"})


class Text(NamedTuple):
    """One string of an email: where it is, and what holds it."""

    where: str
    path: str
    holder: MutableMapping[str, Any] | MutableSequence[Any]
    key: Any

    @property
    def value(self) -> str:
        return str(self.holder[self.key])


def _strings(node: Any, path: str, where: str, in_body: bool) -> Iterator[Text]:
    if isinstance(node, dict):
        if node.get("deleted_at"):
            return
        items: Any = list(node.items())
    elif isinstance(node, list):
        items = list(enumerate(node))
    else:
        return
    for key, item in items:
        here = f"{path}/{key}"
        if in_body and key in _LAYOUT_KEYS:
            continue
        inside = in_body or key == "body"
        if isinstance(item, str):
            if inside and item:
                yield Text(where, here, node, key)
        else:
            yield from _strings(item, here, where, inside)


def texts(email: Mapping[str, Any]) -> list[Text]:
    """The subject, the preview text and every text of the body, in the order of the modules."""
    found: list[Text] = []
    if email.get("subject") and isinstance(email, dict):
        found.append(Text("subject", "subject", email, "subject"))
    content = email.get("content") or {}
    for part in _TEXT_PARTS:
        held = content.get(part)
        if not isinstance(held, dict):
            continue
        for name, module in sorted(held.items(), key=_module_order):
            where = _PREVIEW if name == _PREVIEW else "body"
            found += _strings(module, f"content/{part}/{name}", where, False)
    return sorted(found, key=lambda t: _WHERE.index(t.where))


def _module_order(entry: tuple[str, Any]) -> tuple[int, list[int], str]:
    """Modules are laid out by section, column, row (``module-1-0-0``), or by their own ``order``."""
    name, module = entry
    numbers = [int(n) for n in re.findall(r"\d+", name)]
    order = module.get("order") if isinstance(module, Mapping) else None
    return (order if isinstance(order, int) else 10_000, numbers, name)


def preview_text(email: Mapping[str, Any]) -> str:
    return next((t.value for t in texts(email) if t.where == _PREVIEW), "")


def tokens(email: Mapping[str, Any]) -> dict[str, list[str]]:
    """The personalisation tokens (``{{ ... }}``) of an email, and the parts that hold each."""
    found: dict[str, list[str]] = {}
    for text in texts(email):
        for token in _TOKEN_RE.findall(text.value):
            places = found.setdefault(token, [])
            if text.where not in places:
                places.append(text.where)
    return found


# ── Operations ──────────────────────────────────────────────────────────────


def _replace(email: Email, op: Mapping[str, Any]) -> None:
    find, new = op.get("find"), op.get("replace")
    if not isinstance(find, str) or not find or not isinstance(new, str):
        raise DefinitionChangeError("pass find, the exact text to replace, and replace")
    where = str(op.get("in") or "")
    if where and where not in _WHERE:
        raise DefinitionChangeError(f"in is one of {', '.join(_WHERE)}, or empty for all of them")
    holding = [t for t in texts(email) if (not where or t.where == where) and find in t.value]
    count = sum(t.value.count(find) for t in holding)
    if not count:
        raise DefinitionChangeError(
            f"'{find}' is not in the {where or 'email'}. The body is HTML: a text can be cut by tags or hold "
            "entities (&nbsp;). get_hubspot_marketing_email with definition=true gives it exactly"
        )
    if count > 1 and not op.get("all"):
        places = ", ".join(dict.fromkeys(t.path for t in holding))
        raise DefinitionChangeError(
            f"'{find}' is there {count} times ({places}): give a longer text that is there once, or all=true"
        )
    for text in holding:
        text.holder[text.key] = text.value.replace(find, new)


def _set_text(email: Email, op: Mapping[str, Any]) -> None:
    where, value = str(op.get("in") or ""), op.get("value")
    if where not in ("subject", _PREVIEW) or not isinstance(value, str):
        raise DefinitionChangeError("pass in (subject or preview_text) and value; the body is changed with replace")
    if where == "subject":
        email["subject"] = value
        return
    content = email.setdefault("content", {})
    widget = content.setdefault("widgets", {}).setdefault(_PREVIEW, {"name": _PREVIEW, "type": "text", "body": {}})
    widget.pop("deleted_at", None)
    widget.setdefault("body", {})["value"] = value


def _change_settings(email: Email, op: Mapping[str, Any]) -> None:
    protected = {k: "HubSpot sets it" for k in email if k not in EDITABLE}
    protected |= {"content": "use replace or set_text", "subject": "use set_text"}
    for path in [*(op.get("set") or {}), *(op.get("unset") or [])]:
        first = str(path).strip().strip("/").split("/")[0]
        if first not in EDITABLE:
            allowed = ", ".join(k for k in EDITABLE if k not in ("content", "subject"))
            protected.setdefault(first, f"settings start with {allowed}")
    apply_changes(email, op, protected)


OPERATIONS = {"replace": _replace, "set_text": _set_text, "change_settings": _change_settings}


def apply_operations(email: Mapping[str, Any], operations: Any) -> Email:
    return run_operations(email, operations, OPERATIONS)


def update_body(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of *after* that differ. The content goes whole: HubSpot deletes the modules left out of it."""
    return {k: after[k] for k in EDITABLE if k in after and after[k] != before.get(k)}


# ── In words ────────────────────────────────────────────────────────────────


def _around(old: str, new: str) -> tuple[str, str]:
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


def differences(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """What differs in what can be changed, a long text shown around the place that changed."""
    out: list[str] = []
    old, new = ({t.path: t.value for t in texts(e)} for e in (before, after))
    for path in dict.fromkeys([*old, *new]):
        if old.get(path) != new.get(path):
            was, now = _around(old.get(path, ""), new.get(path, ""))
            out.append(f"- {path}: '{was}' -> '{now}'")
    rest: list[str] = []
    settings = [{k: v for k, v in e.items() if k in EDITABLE} for e in (before, after)]
    diff(settings[0], settings[1], "", rest)
    return out + [line for line in rest if line[2:].partition(": ")[0] not in {**old, **new}]


def _is_unset(value: Any, path: str) -> bool:
    """Whether HubSpot may as well leave *value* out: null, its default, or an object of nothing else."""
    if value is None or value is _ABSENT:
        return True
    if isinstance(value, dict):
        return bool(value) and all(_is_unset(item, f"{path}/{key}") for key, item in value.items())
    return value is False and path in _FALSE_WHEN_ABSENT


def _without_unset(one: Any, other: Any, path: str = "") -> tuple[Any, Any]:
    """Copies of two values without the fields unset in both. Lists keep every item."""
    if isinstance(one, dict) and isinstance(other, dict):
        left: dict[str, Any] = {}
        right: dict[str, Any] = {}
        for key in dict.fromkeys([*one, *other]):
            here = f"{path}/{key}" if path else str(key)
            a, b = one.get(key, _ABSENT), other.get(key, _ABSENT)
            if _is_unset(a, here) and _is_unset(b, here):
                continue
            a, b = _without_unset(a, b, here)
            if a is not _ABSENT:
                left[key] = a
            if b is not _ABSENT:
                right[key] = b
        return left, right
    if isinstance(one, list) and isinstance(other, list) and len(one) == len(other):
        pairs = [_without_unset(a, b, f"{path}/{n}") for n, (a, b) in enumerate(zip(one, other, strict=True))]
        return [a for a, _ in pairs], [b for _, b in pairs]
    return one, other


def pending_changes(live: Mapping[str, Any], draft: Mapping[str, Any]) -> list[str]:
    """What publishing *draft* changes. HubSpot leaves out of a draft fields it gives as empty in the live email."""
    return differences(*_without_unset(dict(live), dict(draft)))


def _read(node: Any) -> str:
    """The text of one module, in words."""
    parts = []
    for text in _strings(node, "", "body", False):
        key = str(text.key)
        if key not in _READ_KEYS:
            continue
        shown = html_to_text(text.value)
        if shown:
            parts.append(shown if key in _READ_KEYS[:5] else f"[{key}: {shown}]")
    return "\n".join(parts)


def body_text(email: Mapping[str, Any]) -> str:
    """The body as text, module by module."""
    content, found = email.get("content") or {}, []
    for part in _TEXT_PARTS:
        held = content.get(part)
        for name, module in sorted((held if isinstance(held, dict) else {}).items(), key=_module_order):
            shown = "" if name == _PREVIEW else _read(module)
            if shown:
                found.append(f"[{name}]\n{shown}")
    return "\n\n".join(found)


def describe_email(email: Mapping[str, Any]) -> str:
    """The whole email in words."""
    sender = email.get("from") or {}
    reply = sender.get("customReplyTo") or sender.get("replyTo")
    content = email.get("content") or {}
    lines = [
        f"Marketing email {email.get('id')} '{email.get('name') or ''}' | {email.get('state')} | "
        f"type {email.get('type')} | {'published' if email.get('isPublished') else 'not published'}",
        f"Created {email.get('createdAt')} | updated {email.get('updatedAt')} | "
        f"published {email.get('publishedAt') or 'never'}",
        f"Subject: {email.get('subject') or '(none)'}",
        f"Preview text: {preview_text(email) or '(none)'}",
        f"From: {sender.get('fromName') or '(none)'} <{sender.get('replyTo') or '?'}>, replies to {reply or '?'}",
        f"Language: {email.get('language') or '(none)'} | template: {content.get('templatePath') or '(none)'}",
    ]
    subscription = email.get("subscriptionDetails") or {}
    if subscription:
        name = subscription.get("subscriptionName") or ""
        lines.append(f"Subscription type: {subscription.get('subscriptionId')} {name}".rstrip())
    found = tokens(email)
    lines.append("Personalisation tokens:" if found else "Personalisation tokens: none")
    lines += [f"- {token} (in {', '.join(places)})" for token, places in found.items()]
    lines.append(f"Body:\n{body_text(email) or '(no text found: definition=true gives the exact content)'}")
    if content.get("plainTextVersion"):
        lines.append("It also has a plain text version of its own (content/plainTextVersion).")
    return "\n".join(lines)
