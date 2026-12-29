# SPDX-License-Identifier: Apache-2.0

"""Recording an exposure read on a case."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.services.ctem.cases import cases as rules

#: The most sources, or unreadable sources, one record keeps; the longest text of one of its fields.
EXPOSURE_READ_MAX_ITEMS = 20


EXPOSURE_READ_TEXT_MAX = 200


def _read_text(item: dict[str, Any], name: str, where: str, *, required: bool) -> str | None:
    value = item.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise rules.CaseRuleError(f"exposure_read.{where}.{name} is required")
        return None
    if not isinstance(value, str):
        raise rules.CaseRuleError(f"exposure_read.{where}.{name} must be a text")
    text = " ".join(value.split())
    if len(text) > EXPOSURE_READ_TEXT_MAX:
        raise rules.CaseRuleError(f"exposure_read.{where}.{name}: at most {EXPOSURE_READ_TEXT_MAX} characters")
    return text


def _read_items(value: Any, where: str, fields: tuple[tuple[str, bool], ...]) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise rules.CaseRuleError(f"exposure_read.{where} must be a list")
    if len(value) > EXPOSURE_READ_MAX_ITEMS:
        raise rules.CaseRuleError(f"exposure_read.{where}: at most {EXPOSURE_READ_MAX_ITEMS} entries")
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise rules.CaseRuleError(f"exposure_read.{where} entries must be objects")
        items.append({name: _read_text(item, name, where, required=required) for name, required in fields})
    return items


def exposure_read_record(exposure_read: Any) -> dict[str, Any]:
    """The exposure read a scoping verdict stores (#5355), checked: ``{sources, unreadable}``.

    ``sources`` the sources the agent read, each ``{name, read_at, window, result}`` (``name`` and
    ``result`` required; ``read_at`` an ISO-8601 time; ``window`` the period read, e.g. "30 days");
    ``unreadable`` the sources it could not read, each ``{name, reason}``. At least one entry.
    Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(exposure_read, dict):
        raise rules.CaseRuleError("exposure_read must be an object with sources and/or unreadable")
    sources = _read_items(
        exposure_read.get("sources"),
        "sources",
        (("name", True), ("read_at", False), ("window", False), ("result", True)),
    )
    for source in sources:
        if source["read_at"] is not None:
            try:
                datetime.fromisoformat(source["read_at"].replace("Z", "+00:00"))
            except ValueError as exc:
                raise rules.CaseRuleError("exposure_read.sources.read_at must be an ISO-8601 time") from exc
    unreadable = _read_items(exposure_read.get("unreadable"), "unreadable", (("name", True), ("reason", True)))
    if not sources and not unreadable:
        raise rules.CaseRuleError("exposure_read needs at least one source read or one source not readable")
    return {"sources": sources, "unreadable": unreadable}


def exposure_read_of(evidence: str | None) -> dict[str, Any] | None:
    """The stored record of an ``exposure_read`` event (#5355), ``None`` when unreadable."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    sources = record.get("sources") if isinstance(record.get("sources"), list) else []
    unreadable = record.get("unreadable") if isinstance(record.get("unreadable"), list) else []
    return {
        "sources": [s for s in sources if isinstance(s, dict)],
        "unreadable": [u for u in unreadable if isinstance(u, dict)],
    }
