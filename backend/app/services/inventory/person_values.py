# SPDX-License-Identifier: Apache-2.0

"""What a person types on a synced asset, kept beside what its source sends (#7355).

A sync owns its rows and sends them whole, ``criticality: unknown`` included, so a value typed into the row itself
would be lost at the next run. The typed level and the added tags live in the row's ``set_by_person``:

- a hand write (:func:`typed`), a person's or an agent's for an administrator (#7561), records them, with the level the
  source sent;
- a sync (:func:`keep`) carries them over to the row it writes;
- the row's own ``criticality`` is the one the precedence of the asset store picks between the two
  (:func:`app.services.inventory.asset_identity.resolve_fields`), so every reader of a row sees the level that applies.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from app.services.inventory import asset_identity as identity
from app.services.organization.profile import CRITICALITY_DERIVED, SET_BY_PERSON, is_platform_source

#: The most tags a row holds (``AssetEntry.tags``).
_MAX_TAGS = 50
_UNKNOWN = "unknown"


def is_synced(row: Mapping[str, Any]) -> bool:
    """Whether a platform sync owns *row*."""
    return is_platform_source(str(row.get("source") or "")) and bool(str(row.get("external_id") or "").strip())


def _tags(row: Mapping[str, Any]) -> list[str]:
    return [str(t) for t in row.get("tags") or [] if str(t).strip()]


def _without(tags: Sequence[str], left_out: Sequence[str]) -> list[str]:
    out = {t.casefold() for t in left_out}
    return [t for t in tags if t.casefold() not in out]


def _level(value: Any) -> str:
    return str(value or "") or _UNKNOWN


def _settled(
    row: Mapping[str, Any], values: dict[str, Any], precedence: Mapping[str, Sequence[str]] | None
) -> dict[str, Any]:
    """*row* holding *values*, its ``criticality`` the one the precedence picks between the person and the source."""
    out = {k: v for k, v in row.items() if k not in (SET_BY_PERSON, CRITICALITY_DERIVED)}
    if values["criticality"] == _UNKNOWN:
        # Nothing typed: the source's own level stands, as it sent it.
        out["criticality"] = values["source_criticality"]
        if values["source_derived"]:
            out[CRITICALITY_DERIVED] = values["source_derived"]
        if values["tags"]:
            out[SET_BY_PERSON] = {**values, "source_criticality": _UNKNOWN, "source_derived": None}
        return out
    out[SET_BY_PERSON] = values
    record = identity.SourceRecord(
        source=str(row.get("source") or ""),
        external_id=str(row.get("external_id") or ""),
        fields={"criticality": values["source_criticality"], SET_BY_PERSON: values},
    )
    picked = identity.resolve_fields([record], precedence=precedence)["criticality"]
    out["criticality"] = _level(picked.value)
    if picked.derived:
        out[CRITICALITY_DERIVED] = dict(picked.derived)
    return out


def _source_level(row: Mapping[str, Any]) -> tuple[str, Any]:
    """The level the source of *row* sent, and where it derived it from."""
    held = row.get(SET_BY_PERSON) or {}
    if _level(held.get("criticality")) != _UNKNOWN:
        return _level(held.get("source_criticality")), held.get("source_derived")
    return _level(row.get("criticality")), row.get(CRITICALITY_DERIVED)


def as_sent(row: Mapping[str, Any]) -> dict[str, Any]:
    """*row* as its source sent it: its own level and tags, nothing a person set on them (#7561)."""
    held = row.get(SET_BY_PERSON)
    if not held:
        return dict(row)
    out = {k: v for k, v in row.items() if k not in (SET_BY_PERSON, CRITICALITY_DERIVED)}
    out["criticality"], derived = _source_level(row)
    if derived:
        out[CRITICALITY_DERIVED] = derived
    out["tags"] = _without(_tags(row), held.get("tags") or [])
    return out


def typed(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    precedence: Mapping[str, Sequence[str]] | None = None,
    *,
    level_named: bool = False,
    agent_tags: Collection[str] = (),
) -> dict[str, Any]:
    """The row a person's write leaves: *after* is what they saved over *before*.

    On a row a person or an agent owns, the values are simply the row's; a level typed there is no derived one. On a
    synced row a changed level is recorded as typed (``unknown`` gives the source's back) and the tags added are kept
    apart: a tag the source sends stays. *level_named*: the write names the level, so it replaces the one the person
    held even when it is the level that already applied. *agent_tags* (#7561): the stored tags an agent wrote as the
    source's, when the write names the tags: one that is saved becomes the person's, one that is left out goes.
    """
    row = {k: v for k, v in after.items() if k not in (SET_BY_PERSON, CRITICALITY_DERIVED)}
    changed = _level(after.get("criticality")) != _level(before.get("criticality"))
    if not is_synced(before):
        if not changed and before.get(CRITICALITY_DERIVED):
            row[CRITICALITY_DERIVED] = before[CRITICALITY_DERIVED]
        return row
    held = before.get(SET_BY_PERSON) or {}
    source_level, source_derived = _source_level(before)
    source_tags = _without(_tags(before), [*(held.get("tags") or []), *agent_tags])
    added = _without(_tags(after), source_tags)
    row["tags"] = [*source_tags, *added][:_MAX_TAGS]
    held_level = _level(held.get("criticality"))
    replaced = changed or (level_named and held_level != _UNKNOWN)
    values = {
        "criticality": _level(after.get("criticality")) if replaced else held_level,
        "source_criticality": source_level,
        "source_derived": source_derived,
        "tags": added,
    }
    return _settled(row, values, precedence)


def keep(
    before: Mapping[str, Any], incoming: Mapping[str, Any], precedence: Mapping[str, Sequence[str]] | None = None
) -> dict[str, Any]:
    """The row a sync writes: *incoming*, with what a person typed on the stored *before*."""
    held = before.get(SET_BY_PERSON)
    if not held or incoming.get(SET_BY_PERSON):
        return dict(incoming)
    added = [str(t) for t in held.get("tags") or []]
    row = {**incoming, "tags": [*_without(_tags(incoming), added), *added][-_MAX_TAGS:]}
    values = {
        "criticality": _level(held.get("criticality")),
        "source_criticality": _level(incoming.get("criticality")),
        "source_derived": incoming.get(CRITICALITY_DERIVED),
        "tags": added,
    }
    return _settled(row, values, precedence)


__all__ = ["as_sent", "is_synced", "keep", "typed"]
