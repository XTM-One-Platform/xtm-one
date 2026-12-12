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

#5107: the #4909 contract was held by prompt and by one boot repair, so the list kept growing (74
entries on a live tenant, 4 of them ``{}``, 28 with no remediation item, 10 with a free-text key).
Now:

- the reconcile drops an empty entry, and moves to ``abandoned_gaps`` with its reason an entry with
  no derivable gap key, a malformed key (not ``<asset>:<technique>:<root cause>`` with a cause of
  :data:`app.agents.openaev_detection_desk.ROOT_CAUSES`) or no remediation item; a keyed entry with no
  item id takes the id of the live item filed under its key first;
- :func:`check_open_gaps_write` holds the shape at write time: an ``open_gaps`` entry a
  ``set_shared_state`` adds or changes on the desk state is normalised (its gap key and ``item_id``),
  or refused with the shape when it has no gap key or no remediation item (registered with
  ``shared_state.register_value_check`` by :func:`register_value_checks`);
- :func:`run_reconcile_pass` runs the reconcile from the CTEM background passes every
  :data:`RECONCILE_PASS_SECONDS`, so a gap a finished simulation wrote is reconciled minutes later
  and every weekly coverage report reads a reconciled list;
- the gaps marked :data:`app.agents.openaev_detection_desk.RETEST_UNAVAILABLE` and the
  ``abandoned_gaps`` leave the desk state for :data:`GAPS_ARCHIVE_KEY`, bounded under the soft
  limit, so the state keeps only the live open gaps.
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
    GAP_KEY_SHAPE,
    OPEN_GAPS,
    RETEST_UNAVAILABLE,
    ROOT_CAUSES,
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
UPGRADE_VERSION = "5107"
UPGRADE_MARKER_KEY = f"ctem:detection-desk-gap-reconcile:{UPGRADE_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-detection-desk-gap-reconcile"

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
#: The field names the old shapes used, in the order they are read.
_ASSET_FIELDS = ("asset_id", "asset", "host")
_TECHNIQUE_FIELDS = ("technique_id", "technique", "tech", "t")
_ROOT_FIELDS = ("root_cause", "rc", "cause")
_ITEM_FIELDS = ("item_id", "item", "remediation_item", "remediation_item_id", "work_item_id")
_KEY_FIELDS = ("key", "gap_key", "gap", "item", "correlation_key")

#: #5107: where the gaps that left the desk state for good are kept (abandoned, re-test unavailable).
GAPS_ARCHIVE_KEY = f"{STATE_KEY}:gaps-archive"
#: The archive's lists and their bound: the newest items kept, the value under the soft limit.
ARCHIVE_LISTS: tuple[str, ...] = (ABANDONED_GAPS, RETEST_UNAVAILABLE)
ARCHIVE_KEEP_LAST = 100
ARCHIVE_MAX_CHARS = 24000
#: The reasons an entry leaves ``open_gaps`` without a cancelled item.
NO_KEY_REASON = "no gap key"
MALFORMED_KEY_REASON = "malformed gap key"
NO_ITEM_REASON = "no remediation item"
#: #5107: the cadence of the reconcile pass (a Redis slot per window, one replica runs it).
RECONCILE_PASS_SECONDS = 600
_RECONCILE_SLOT = "ctem:detection-desk-gap-reconcile:pass"
#: What a refused write is told: the one shape of an entry.
WRITE_SHAPE = (
    f"each {OPEN_GAPS} entry of {STATE_KEY} carries key (the gap key: {GAP_KEY_SHAPE}; the root cause one "
    f"of {', '.join(ROOT_CAUSES)}; a configuration gap: its configuration item key) and item_id (the uuid "
    "of its remediation work item); file the remediation item first, then write the entry"
)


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


def is_valid_gap_key(key: str) -> bool:
    """Whether *key* is a gap key a remediation item can carry (#5107). Pure.

    A configuration item key (followed by a platform type), or ``<asset>:<technique>:<root cause>``
    after the gap prefix, three non-empty parts, the cause one of the enumerated root causes.
    """
    if not isinstance(key, str):
        return False
    if key.startswith(CONFIGURATION_PREFIX):
        return bool(key[len(CONFIGURATION_PREFIX) :].strip())
    if not key.startswith(GAP_PREFIX):
        return False
    parts = key[len(GAP_PREFIX) :].split(":")
    return len(parts) == 3 and all(p.strip() and p == p.strip() for p in parts) and parts[2] in ROOT_CAUSES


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


def _entry_key(entry: dict[str, Any], item_keys: dict[str, str] | None) -> str:
    """The gap key of *entry*; a malformed one gives way to its remediation item's valid key (#5107). Pure."""
    key = gap_entry_key(entry, item_keys)
    if key and not is_valid_gap_key(key):
        item = entry_item_id(entry)
        found = _canonical((item_keys or {}).get(item, "")) if item else ""
        if is_valid_gap_key(found):
            return found
    return key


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
        if not isinstance(raw, dict) or not raw:
            # #5107: an empty object names no gap: it is dropped like a non-object.
            folded += 1
            continue
        key = _entry_key(raw, item_keys)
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


def _unkept_reason(entry: dict[str, Any]) -> str:
    """Why *entry* cannot stay in ``open_gaps`` whatever its item's status (#5107); ``""`` when it can. Pure."""
    key = str(entry.get("key") or "")
    if not key:
        return NO_KEY_REASON
    if not is_valid_gap_key(key):
        return MALFORMED_KEY_REASON
    if not entry_item_id(entry):
        return NO_ITEM_REASON
    return ""


def reconcile_open_gaps(
    state: dict[str, Any],
    item_status: dict[str, str],
    *,
    now: datetime | None = None,
    item_keys: dict[str, str] | None = None,
    key_items: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """The state with ``open_gaps`` keyed, folded and cleared of dead remediations; the counts. Pure.

    *item_status* maps a gap key or a remediation item id to that item's status; *key_items* a gap
    key to the id of the newest item filed under it, which an entry with no item id takes (#5107).
    A gap whose item is cancelled leaves ``open_gaps`` for ``abandoned_gaps`` with its reason and
    date (the newest :data:`ABANDONED_KEEP_LAST` kept); so does an entry with no gap key, a
    malformed one or no remediation item (#5107, counted ``unkeyed``). A live or done gap stays.
    """
    when = (now or datetime.now(UTC)).isoformat()
    value = dict(state or {})
    raw = value.get(OPEN_GAPS)
    if not isinstance(raw, list):
        return value, {"folded": 0, "abandoned": 0, "unkeyed": 0}
    entries, folded = normalise_open_gaps(raw, item_keys)
    kept: list[dict[str, Any]] = []
    gone: list[dict[str, Any]] = []
    unkeyed = 0
    for entry in entries:
        key = str(entry.get("key") or "")
        if key and not entry_item_id(entry):
            found = (key_items or {}).get(key, "")
            if _UUID.match(found):
                entry = {**entry, "item_id": found.lower()}
        reason = _unkept_reason(entry)
        if reason:
            unkeyed += 1
            gone.append({**entry, "abandoned_reason": reason, "abandoned_at": when})
            continue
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
        gone_keys = {g.get("key") for g in gone if g.get("key")}
        history = [e for e in history if not e.get("key") or e.get("key") not in gone_keys] + gone
        value[ABANDONED_GAPS] = history[-ABANDONED_KEEP_LAST:]
    return value, {"folded": folded, "abandoned": len(gone) - unkeyed, "unkeyed": unkeyed}


def split_archive(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """The state without its gaps that left for good, and those gaps by archive list (#5107). Pure.

    ``abandoned_gaps`` leaves whole; an ``open_gaps`` entry marked ``retest_unavailable`` leaves for
    the archive list of that name. The open gaps keep their order.
    """
    value = dict(state or {})
    moved: dict[str, list[dict[str, Any]]] = {}
    abandoned = value.pop(ABANDONED_GAPS, None)
    if isinstance(abandoned, list):
        rows = [e for e in abandoned if isinstance(e, dict) and e]
        if rows:
            moved[ABANDONED_GAPS] = rows
    elif abandoned is not None:
        value[ABANDONED_GAPS] = abandoned
    open_gaps = value.get(OPEN_GAPS)
    if isinstance(open_gaps, list):
        unavailable = [e for e in open_gaps if isinstance(e, dict) and e.get(RETEST_UNAVAILABLE)]
        if unavailable:
            value[OPEN_GAPS] = [e for e in open_gaps if not (isinstance(e, dict) and e.get(RETEST_UNAVAILABLE))]
            moved[RETEST_UNAVAILABLE] = unavailable
    return value, moved


def merge_archive(archive: dict[str, Any], moved: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """*archive* with the *moved* gaps added, one per key, bounded (#5107). Pure.

    Each list keeps its newest :data:`ARCHIVE_KEEP_LAST` items; then the oldest items of the longest
    list go until the value fits :data:`ARCHIVE_MAX_CHARS`.
    """
    from app.services.shared_state import value_size

    out = dict(archive or {})
    for name, rows in moved.items():
        previous = out.get(name)
        history = [e for e in previous if isinstance(e, dict)] if isinstance(previous, list) else []
        keys = {r.get("key") for r in rows if r.get("key")}
        history = [e for e in history if not e.get("key") or e.get("key") not in keys] + list(rows)
        out[name] = history[-ARCHIVE_KEEP_LAST:]
    while value_size(out) > ARCHIVE_MAX_CHARS:
        lists = [n for n in ARCHIVE_LISTS if isinstance(out.get(n), list) and out[n]]
        if not lists:
            break
        longest = max(lists, key=lambda n: len(out[n]))
        out[longest] = out[longest][1:]
    return out


def check_open_gaps_write(key: str, stored: dict[str, Any], new_value: dict[str, Any]) -> dict[str, Any]:
    """The value a ``set_shared_state`` on the desk state writes, its new ``open_gaps`` entries held to the shape (#5107).

    Only the entries this write adds or changes are checked (the reconcile clears what is stored).
    Each is normalised (its gap key, its ``item_id`` read from an old field) or the write is refused
    with :data:`WRITE_SHAPE`: an entry that is not an object or is empty, has no gap key, a
    malformed one, or no remediation item id.
    """
    import json

    del key
    entries = new_value.get(OPEN_GAPS) if isinstance(new_value, dict) else None
    if not isinstance(entries, list):
        return new_value
    previous = stored.get(OPEN_GAPS) if isinstance(stored, dict) else None
    known = {json.dumps(e, sort_keys=True, default=str) for e in previous} if isinstance(previous, list) else set()
    out: list[Any] = []
    changed = False
    for entry in entries:
        if json.dumps(entry, sort_keys=True, default=str) in known:
            out.append(entry)
            continue
        if not isinstance(entry, dict) or not entry:
            raise ValueError(
                f"an empty or non-object {OPEN_GAPS} entry was refused; nothing was written: {WRITE_SHAPE}"
            )
        gap_key = gap_entry_key(entry)
        item = entry_item_id(entry)
        if not is_valid_gap_key(gap_key):
            shown = json.dumps(entry, default=str)[:160]
            raise ValueError(f"the {OPEN_GAPS} entry {shown} has no valid gap key; nothing was written: {WRITE_SHAPE}")
        if not item:
            raise ValueError(
                f"the {OPEN_GAPS} entry {gap_key} names no remediation item id; nothing was written: {WRITE_SHAPE}"
            )
        normalised = {**entry, "key": gap_key, "item_id": item}
        changed = changed or normalised != entry
        out.append(normalised)
    if not changed:
        return new_value
    return {**new_value, OPEN_GAPS: out}


def register_value_checks() -> None:
    """#5107: hold the desk state's ``open_gaps`` shape at every ``set_shared_state`` write."""
    from app.services.shared_state import register_value_check

    register_value_check(is_desk_state_key, check_open_gaps_write)


def is_desk_state_key(key: str) -> bool:
    """Whether a shared state key is the desk's state, namespaced by a workspace or not. Pure."""
    return key == STATE_KEY or key.endswith(f":{STATE_KEY}")


def archive_key_of(state_key: str) -> str:
    """The gaps archive key of a desk state key, under the same namespace (#5107). Pure."""
    return f"{state_key[: len(state_key) - len(STATE_KEY)]}{GAPS_ARCHIVE_KEY}"


async def _write_archive(db: AsyncSession, row: Any, moved: dict[str, list[dict[str, Any]]], now: datetime) -> None:
    """Add *moved* to the gaps archive of desk state *row*, created in the row's scope when missing (#5107)."""
    from app.models.shared_state import SharedState

    target = archive_key_of(str(row.key))
    query = select(SharedState).where(SharedState.key == target)
    if row.workspace_id is not None:
        query = query.where(SharedState.workspace_id == row.workspace_id)
    else:
        query = query.where(SharedState.workspace_id.is_(None), SharedState.user_id == row.user_id)
    archive = (await db.execute(query.with_for_update())).scalars().first()
    if archive is None:
        archive = SharedState(
            key=target,
            user_id=row.user_id,
            is_company_managed=bool(row.is_company_managed),
            workspace_id=row.workspace_id,
            owner_agent_id=row.owner_agent_id,
            label="Detection desk gaps archive (abandoned, re-test unavailable)",
            value={},
            notes=[],
            retention={"max_chars": ARCHIVE_MAX_CHARS},
            terminal_condition="the desk is removed",
        )
        db.add(archive)
    archive.value = merge_archive(dict(archive.value or {}), moved)
    archive.value_updated_at = now


async def reconcile_state_rows(db: AsyncSession, *, dry_run: bool = True) -> dict[str, Any]:
    """Normalise and reconcile every desk state row's ``open_gaps``; dry run by default.

    #5107: the gaps that left for good (``abandoned_gaps``, the ``retest_unavailable`` entries) move
    to the row's gaps archive (:func:`archive_key_of`), so the state keeps the live open gaps only.
    The rows are read under a row lock when written, so a concurrent agent write is never lost.
    """
    from app.models.shared_state import SharedState
    from app.models.work_item import WorkItem

    query = select(SharedState).where(or_(SharedState.key == STATE_KEY, SharedState.key.like(f"%:{STATE_KEY}")))
    if not dry_run:
        query = query.with_for_update()
    rows = [
        row
        for row in (await db.execute(query)).scalars()
        if is_desk_state_key(str(row.key or "")) and isinstance(row.value, dict)
    ]
    out: dict[str, Any] = {
        "rows_read": len(rows),
        "rows_changed": 0,
        "folded": 0,
        "abandoned": 0,
        "unkeyed": 0,
        "archived": 0,
    }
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
        key_items: dict[str, str] = {}
        for i in scope_items:
            # The newest item of a key wins: a gap re-filed after a cancel is live again.
            status[_canonical(str(i.correlation_key))] = str(i.status)
            status[str(i.id).lower()] = str(i.status)
            key_items[_canonical(str(i.correlation_key))] = str(i.id).lower()
        value, counts = reconcile_open_gaps(
            dict(row.value or {}), status, now=now, item_keys=item_keys, key_items=key_items
        )
        value, moved = split_archive(value)
        if value == row.value:
            continue
        out["rows_changed"] += 1
        out["folded"] += counts["folded"]
        out["abandoned"] += counts["abandoned"]
        out["unkeyed"] += counts["unkeyed"]
        out["archived"] += sum(len(rows_) for rows_ in moved.values())
        if not dry_run:
            if moved:
                await _write_archive(db, row, moved, now)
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
        logger.info("CTEM #5107 detection desk gap reconcile at upgrade: %s", out)
    except Exception as exc:
        logger.error("Detection desk gap reconcile at upgrade not run: %s", format_exception_message(exc))
    return out


async def _pass_due() -> bool:
    """Take the reconcile pass slot for this window; False without Redis (the boot repair still runs)."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.set(_RECONCILE_SLOT, "1", nx=True, ex=RECONCILE_PASS_SECONDS))
    except Exception as exc:
        logger.warning("Detection desk gap reconcile pass: slot not taken (%s)", format_exception_message(exc))
        return False


async def run_reconcile_pass() -> dict[str, Any]:
    """#5107: the reconcile between upgrades, once per :data:`RECONCILE_PASS_SECONDS` on one replica.

    A gap a finished simulation wrote is reconciled within one window, and the Friday coverage report
    reads a reconciled list. Never raises.
    """
    from app.core.database import async_session

    out: dict[str, Any] = {}
    try:
        if not await _pass_due():
            return out
        async with async_session() as db:
            out = await reconcile_state_rows(db, dry_run=False)
            await db.commit()
    except Exception as exc:
        logger.error("Detection desk gap reconcile pass not run: %s", format_exception_message(exc))
    return out
