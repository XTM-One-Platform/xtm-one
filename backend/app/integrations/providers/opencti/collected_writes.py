"""Pure helpers of ``create_opencti_indicators_from_collected`` (#2686).

The bulk tool writes every ``$collected`` item server side, so no model ever
copies an item's text into a write argument. These helpers read the list the
platform resolved into ``items``, the indicator id a create answer carries,
the targets an item names for an update, and the receipt digest.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_INDICATOR_ID_RE = re.compile(r"^\s*ID:\s*(\S+)\s*$", re.MULTILINE)


def collected_records(items: Any) -> list[dict[str, Any]] | None:
    """The item dicts of a resolved ``$collected.<key>`` value, or None when *items* is not one.

    The platform injects a whole list or object as its JSON text; a
    ``collect_task_results`` list is an object keyed by item id, whose values
    are the items in collection order.
    """
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except (json.JSONDecodeError, TypeError):
            return None
    if isinstance(items, dict):
        values = list(items.values())
    elif isinstance(items, list):
        values = items
    else:
        return None
    return [item for item in values if isinstance(item, dict)]


def indicator_id_of(answer: str) -> str | None:
    """The OpenCTI id a ``create_opencti_indicator`` answer names, else None."""
    if not answer or not answer.startswith("Indicator created"):
        return None
    match = _INDICATOR_ID_RE.search(answer)
    if match is None or match.group(1) == "unknown":
        return None
    return match.group(1)


def match_targets(value: Any) -> list[str]:
    """The existing indicator ids an item's match field names (one id or a list)."""
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if isinstance(v, str) and v.strip()]
    return []


def text_field(item: dict[str, Any], key: str) -> str:
    """The string *item* holds under *key*, else ``""``."""
    value = item.get(key)
    return value if isinstance(value, str) else ""


def confidence_value(value: Any) -> tuple[int | None, str | None]:
    """An OpenCTI confidence (0-100) read from a call argument or an item, or why it is refused.

    ``None`` and ``""`` mean unset. An integer, or a string holding one, is
    taken when it lies in 0-100; anything else (a bool, a float with a
    fraction, text) is refused with the reason.
    """
    if value is None or value == "":
        return None, None
    if isinstance(value, bool):
        return None, f"confidence must be an integer from 0 to 100, got {value!r}"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return None, f"confidence must be an integer from 0 to 100, got {value!r}"
    if not isinstance(value, int) or not 0 <= value <= 100:
        return None, f"confidence must be an integer from 0 to 100, got {value!r}"
    return value, None


def main_observable_type_of(
    item_value: str, call_value: str, pattern_type: str, list_types_items: bool
) -> tuple[str, str]:
    """The main observable type one collected item is written with, and the receipt note (#3456).

    The item's own value wins. A non-STIX list where some items carry their
    own type never gets the call-level value stamped on the items that carry
    none: a behavioural rule stays untyped rather than typed as its neighbour.
    """
    if item_value.strip():
        return item_value.strip(), f"main observable type {item_value.strip()} (item)"
    if call_value and list_types_items and pattern_type.strip().lower() != "stix":
        return "", "main observable type unset (the call-level value is not stamped on an untyped item of a mixed list)"
    if call_value:
        return call_value, f"main observable type {call_value} (call)"
    return "", "main observable type unset"


def rule_label(rule: dict[str, Any]) -> str:
    """The matched entity an update line names (#5968): its name and pattern type."""
    name = str(rule.get("name") or "").strip() or "unnamed"
    ptype = str(rule.get("pattern_type") or "").strip() or "pattern type unknown"
    return f"{name}, {ptype}"


def looks_like_stix_pattern(pattern: str) -> bool:
    """Whether *pattern* reads as a STIX pattern: one or more ``[...]`` observation expressions.

    A grouped pattern opens with parentheses, e.g.
    ``([a:b = 'c'] OR [d:e = 'f']) WITHIN 5 SECONDS``: the leading ``(`` are skipped.
    """
    text = (pattern or "").lstrip("( \t\r\n")
    return text.startswith("[") and "]" in text


def stix_pattern_problem(rules: list[dict[str, Any]], pattern: str, pattern_type: str) -> str:
    """Why *pattern* may not be written on one of *rules*, else ``""`` (#5968).

    A ``stix`` indicator only takes a STIX pattern: a KQL, SPL or Sigma text
    (or a call or item ``pattern_type`` other than stix) is refused before
    any write, so the item is never half applied.
    """
    if not pattern:
        return ""
    other_type = bool(pattern_type) and pattern_type.strip().lower() != "stix"
    for rule in rules:
        if str(rule.get("pattern_type") or "").strip().lower() != "stix":
            continue
        if other_type or not looks_like_stix_pattern(pattern):
            given = f"a {pattern_type.strip()} pattern" if other_type else "a pattern that is not STIX"
            return f"{rule.get('id')} ({rule_label(rule)}) is a stix indicator and the item carries {given}"
    return ""


def pattern_digest(pattern: str) -> str:
    """The sha256 prefix the receipt shows for a written pattern."""
    return hashlib.sha256((pattern or "").encode("utf-8")).hexdigest()[:12]
