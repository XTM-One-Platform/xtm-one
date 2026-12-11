# SPDX-License-Identifier: Apache-2.0

"""#4897: the detection desk's ``open_gaps`` list, keyed and reconciled.

The desk's shared state (``openaev_detection_desk.STATE_KEY``) carries an ``open_gaps`` list its
prompts write. Before #4897 nothing owned the shape of an entry nor removed one that could no
longer close: on a live tenant the list held 60 entries for 58 gaps, 23 of them in four ad-hoc
shapes (``{item, simulation_id, inject_id}``, ``{gap, sim, t, rc, fix}``, ...), and 42 pointed at a
remediation item a person or a case delete had cancelled weeks before.

Now:

- every entry carries ``key``, the gap key (``openaev:detection-desk:gap:<asset>:<technique>:<root
  cause>``, :data:`app.agents.openaev_detection_desk.GAP_KEY_SHAPE`), and the prompts write the list
  with ``unique_by_json {"open_gaps": "key"}`` (:data:`OPEN_GAPS_UNIQUE_BY`);
- :func:`normalise_open_gaps` derives the key of an entry in any of the old shapes and folds two
  entries of one gap into one (the keyed entry's fields win, the other's fill the blanks); an entry
  whose key cannot be derived is kept as it is, unless it names the same remediation item as a
  keyed entry, which makes it a duplicate;
- :func:`reconcile_open_gaps` moves out of ``open_gaps`` every gap whose remediation item is
  cancelled (by a person, a decline or the case-delete cascade, #2389), into ``abandoned_gaps``
  with the reason and the date;
- :func:`run_upgrade_repair` runs both once per :data:`UPGRADE_VERSION` over every desk state row,
  at the start of the worker (``ctem_upgrade_repairs``), one replica at a time under an advisory
  lock. Idempotent: a second run finds nothing to change.

The re-test whose source scenario or simulation is gone (404 in OpenAEV) needs OpenAEV and is the
desk's own reconciliation step (the "Weekly validation plan" prompt); it is never decided here.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.openaev_detection_desk import (
    ABANDONED_GAPS,
    ABANDONED_KEEP_LAST,
    CONFIGURATION_PREFIX,
    OPEN_GAPS,
    STATE_KEY,
)
from app.agents.openaev_detection_desk import REMEDIATION_PREFIX as GAP_PREFIX
from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The write rule of the open gaps list: one entry per gap key.
OPEN_GAPS_UNIQUE_BY: dict[str, str] = {OPEN_GAPS: "key"}
#: The remediation item statuses that end a gap's remediation without a fix.
DEAD_ITEM_STATUSES: tuple[str, ...] = ("cancelled",)
#: The repair rules the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_VERSION = "4897"
UPGRADE_MARKER_KEY = f"ctem:detection-desk-gap-reconcile:{UPGRADE_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-detection-desk-gap-reconcile"

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
#: The field names the old shapes used, in the order they are read.
_ASSET_FIELDS = ("asset_id", "asset", "host")
_TECHNIQUE_FIELDS = ("technique_id", "technique", "tech", "t")
_ROOT_FIELDS = ("root_cause", "rc", "cause")
_ITEM_FIELDS = ("item_id", "item", "remediation_item", "remediation_item_id", "work_item_id")
_KEY_FIELDS = ("key", "gap_key", "gap", "item", "correlation_key")


def _text(entry: dict[str, Any], fields: tuple[str, ...]) -> str:
    for name in fields:
        value = entry.get(name)
        if isinstance(value, str | int | float) and str(value).strip():
            return str(value).strip()
    return ""


def _canonical(key: str) -> str:
    """A gap key with its technique normalised (``t1059.001`` reads ``T1059.001``). Pure."""
    from app.services.ctem_cases_view import detection_gap_key

    if key.startswith(CONFIGURATION_PREFIX):
        return key
    parts = key[len(GAP_PREFIX) :].split(":")
    if len(parts) == 3 and all(p.strip() for p in parts):
        return f"{GAP_PREFIX}{detection_gap_key(parts[0], parts[1], parts[2])}"
    return key


def entry_item_id(entry: dict[str, Any]) -> str:
    """The remediation item id an entry names, ``""`` when none. Pure."""
    found = _text(entry, _ITEM_FIELDS)
    return found.lower() if _UUID.match(found) else ""


def gap_entry_key(entry: dict[str, Any], item_keys: dict[str, str] | None = None) -> str:
    """The gap key of one ``open_gaps`` entry, whatever its shape; ``""`` when it cannot be read. Pure.

    A field holding a gap key wins; else the asset, technique and root cause it names; else the
    correlation key of the remediation item it names (*item_keys*: item id to correlation key).
    """
    from app.services.ctem_cases_view import detection_gap_key

    if not isinstance(entry, dict):
        return ""
    for name in _KEY_FIELDS:
        value = entry.get(name)
        if isinstance(value, str) and value.strip().startswith(GAP_PREFIX):
            return _canonical(value.strip())
    asset, technique, root = _text(entry, _ASSET_FIELDS), _text(entry, _TECHNIQUE_FIELDS), _text(entry, _ROOT_FIELDS)
    if asset and technique and root:
        return f"{GAP_PREFIX}{detection_gap_key(asset, technique, root)}"
    item = entry_item_id(entry)
    found = (item_keys or {}).get(item, "") if item else ""
    if found.startswith(GAP_PREFIX):
        return _canonical(found)
    return ""


def normalise_open_gaps(
    entries: list[Any], item_keys: dict[str, str] | None = None
) -> tuple[list[dict[str, Any]], int]:
    """The open gaps keyed and folded to one entry per gap, and how many entries were folded. Pure.

    Order is kept (a gap stands where it first appeared). Folding two entries of one gap keeps the
    keyed entry's fields and fills its blanks from the other. An entry whose key cannot be derived
    is kept as it is, unless it names the remediation item of a keyed entry: then it is a duplicate.
    """
    keyed: dict[str, dict[str, Any]] = {}
    #: The gaps whose kept entry already carried its key as written (an old shape fills it, never wins).
    written_keyed: set[str] = set()
    order: list[tuple[str, Any]] = []
    folded = 0
    for raw in entries or []:
        if not isinstance(raw, dict):
            folded += 1
            continue
        key = gap_entry_key(raw, item_keys)
        if not key:
            order.append(("", raw))
            continue
        if key in keyed:
            kept = keyed[key]
            this_is_keyed = isinstance(raw.get("key"), str) and raw["key"].startswith(GAP_PREFIX)
            if this_is_keyed and key not in written_keyed:
                kept.update({k: v for k, v in raw.items() if v not in (None, "", [], {})})
                written_keyed.add(key)
            else:
                for name, value in raw.items():
                    if kept.get(name) in (None, "", [], {}):
                        kept[name] = value
            kept["key"] = key
            folded += 1
            continue
        if isinstance(raw.get("key"), str) and raw["key"].startswith(GAP_PREFIX):
            written_keyed.add(key)
        entry = {**raw, "key": key}
        keyed[key] = entry
        order.append((key, entry))
    items_of_keyed = {entry_item_id(e) for e in keyed.values()} - {""}
    out: list[dict[str, Any]] = []
    for key, entry in order:
        if not key and entry_item_id(entry) in items_of_keyed:
            folded += 1
            continue
        out.append(entry)
    return out, folded


def reconcile_open_gaps(
    state: dict[str, Any],
    item_status: dict[str, str],
    *,
    now: datetime | None = None,
    item_keys: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """The state with ``open_gaps`` keyed, folded and cleared of dead remediations; the counts. Pure.

    *item_status* maps a gap key or a remediation item id to that item's status. A gap whose item is
    cancelled leaves ``open_gaps`` for ``abandoned_gaps`` with its reason and date (the newest
    :data:`ABANDONED_KEEP_LAST` kept); a gap with no known item, or a live or done one, stays.
    """
    when = (now or datetime.now(UTC)).isoformat()
    value = dict(state or {})
    raw = value.get(OPEN_GAPS)
    if not isinstance(raw, list):
        return value, {"folded": 0, "abandoned": 0}
    entries, folded = normalise_open_gaps(raw, item_keys)
    kept: list[dict[str, Any]] = []
    gone: list[dict[str, Any]] = []
    for entry in entries:
        key = str(entry.get("key") or "")
        item = entry_item_id(entry)
        status = item_status.get(key) or (item_status.get(item) if item else None) or ""
        if status in DEAD_ITEM_STATUSES:
            gone.append(
                {
                    **entry,
                    "abandoned_reason": f"remediation item {status}",
                    "abandoned_at": when,
                }
            )
            continue
        kept.append(entry)
    value[OPEN_GAPS] = kept
    if gone:
        previous = value.get(ABANDONED_GAPS)
        history = [e for e in previous if isinstance(e, dict)] if isinstance(previous, list) else []
        gone_keys = {g["key"] for g in gone}
        history = [e for e in history if str(e.get("key") or "") not in gone_keys] + gone
        value[ABANDONED_GAPS] = history[-ABANDONED_KEEP_LAST:]
    return value, {"folded": folded, "abandoned": len(gone)}


def is_desk_state_key(key: str) -> bool:
    """Whether a shared state key is the desk's state, namespaced by a workspace or not. Pure."""
    return key == STATE_KEY or key.endswith(f":{STATE_KEY}")


async def reconcile_state_rows(db: AsyncSession, *, dry_run: bool = True) -> dict[str, Any]:
    """Normalise and reconcile every desk state row's ``open_gaps``; dry run by default."""
    from app.models.shared_state import SharedState
    from app.models.work_item import WorkItem

    rows = [
        row
        for row in (
            await db.execute(
                select(SharedState).where(or_(SharedState.key == STATE_KEY, SharedState.key.like(f"%:{STATE_KEY}")))
            )
        ).scalars()
        if is_desk_state_key(str(row.key or "")) and isinstance(row.value, dict)
    ]
    out: dict[str, Any] = {"rows_read": len(rows), "rows_changed": 0, "folded": 0, "abandoned": 0}
    if not rows:
        return out
    items = list(
        (
            await db.execute(
                select(WorkItem.id, WorkItem.correlation_key, WorkItem.status, WorkItem.user_id, WorkItem.workspace_id)
                .where(WorkItem.correlation_key.like(f"{GAP_PREFIX}%"))
                .order_by(WorkItem.created_at)
            )
        ).all()
    )
    now = datetime.now(UTC)
    for row in rows:
        scope_items = [
            i
            for i in items
            if (row.workspace_id is not None and i.workspace_id == row.workspace_id)
            or (row.workspace_id is None and row.user_id is not None and i.user_id == row.user_id)
        ]
        item_keys = {str(i.id).lower(): str(i.correlation_key) for i in scope_items}
        status: dict[str, str] = {}
        for i in scope_items:
            # The newest item of a key wins: a gap re-filed after a cancel is live again.
            status[_canonical(str(i.correlation_key))] = str(i.status)
            status[str(i.id).lower()] = str(i.status)
        value, counts = reconcile_open_gaps(dict(row.value or {}), status, now=now, item_keys=item_keys)
        if value == row.value:
            continue
        out["rows_changed"] += 1
        out["folded"] += counts["folded"]
        out["abandoned"] += counts["abandoned"]
        if not dry_run:
            row.value = value
            row.value_updated_at = now
    if not dry_run:
        await db.flush()
    return out


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("Detection desk gap reconcile: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("Detection desk gap reconcile: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, Any]:
    """#4897: key, fold and reconcile the desk's open gaps once per version, at upgrade. Never raises."""
    from app.core.database import async_session

    out: dict[str, Any] = {}
    try:
        if await _upgrade_done():
            return out
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return out
            try:
                async with async_session() as db:
                    out = await reconcile_state_rows(db, dry_run=False)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4897 detection desk gap reconcile at upgrade: %s", out)
    except Exception as exc:
        logger.error("Detection desk gap reconcile at upgrade not run: %s", format_exception_message(exc))
    return out
