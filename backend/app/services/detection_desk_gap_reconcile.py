# SPDX-License-Identifier: Apache-2.0

"""#4897: the detection desk's ``open_gaps`` list, keyed and reconciled.

The desk's shared state (``openaev_detection_desk.STATE_KEY``) carries an ``open_gaps`` list its
prompts write. Before #4897 nothing owned the shape of an entry nor removed one that could no
longer close: on a live tenant the list held 60 entries for 58 gaps, 23 of them in four ad-hoc
shapes (``{item, simulation_id, inject_id}``, ``{gap, sim, t, rc, fix}``, ...), and 42 pointed at a
remediation item a person or a case delete had cancelled weeks before.

Now:

- every entry carries ``key``, the gap key (``openaev:detection-desk:gap:<asset>:<technique>:<root
  cause>``, :data:`app.agents.openaev_detection_desk.GAP_KEY_SHAPE`; #5206: a gap of a CTEM case
  carries the case id before the asset, the ``decision_key`` the case tool answers), and the prompts write the list
  with ``unique_by_json {"open_gaps": "key"}`` (:data:`OPEN_GAPS_UNIQUE_BY`);
- :func:`normalise_open_gaps` derives the key of an entry in any of the old shapes and folds two
  entries of one gap into one (the keyed entry's fields win, the other's fill the blanks); an entry
  whose key cannot be derived is kept as it is, unless it names the same remediation item as a
  keyed entry, which makes it a duplicate;
- :func:`reconcile_open_gaps` moves out of ``open_gaps`` every gap whose remediation item is
  cancelled (by a person, a decline or the case-delete cascade, #2389), into ``abandoned_gaps``
  with the reason and the date;
- :func:`run_reconcile_pass` (below) runs both over every desk state row. Idempotent: a second
  run finds nothing to change.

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

#5107 reopen: the reconcile kept 21 of 23 entries whose items were cancelled
or done, because the items were matched to the state row by workspace or person only and the desk's
items are filed in another scope. Now:

- the item an entry names is read by its id, whatever its scope, and the items filed under a gap key
  are matched to the row by its workspace, its person or the desk agent that owns the row
  (:func:`item_in_row_scope`);
- the item the entry names wins over the newest item of its key; a dead or done item gives way to a
  newer live item of the same key (a gap re-filed is live again, under that item);
- a gap whose remediation item is done leaves ``open_gaps`` for :data:`REMEDIATED_GAPS` in the archive
  (its re-test is the desk's own step), so the weekly report counts only the live gaps;
- every kept entry carries its item under ``item_id`` alone (the old ``item`` field holding the same
  uuid is dropped);
- the background pass logs its counts at least once per :data:`QUIET_LOG_SECONDS` even when nothing
  changes.

#5119: a done gap left ``open_gaps`` on the next pass, before its re-test ran, while the desk records
the re-test (``retest_id``) on the ``open_gaps`` entry and closes the gap only on a passing re-run.
One rule now: a gap whose remediation item is done stays in ``open_gaps``, stamped
:data:`REMEDIATED_AT` once, until the desk closes it on a passing re-test (it removes the entry) or
marks it ``retest_unavailable``; only a done gap with no re-test result after
:data:`RETEST_WINDOW_DAYS` leaves for :data:`REMEDIATED_GAPS` in the archive, so the list stays
bounded.

#5124: the one-off boot repair is gone; the background pass is the single runner.

#6130: a gap whose remediation card a person answered ``accept_unmet`` (the item ends ``done``) stayed in
``open_gaps`` stamped ``remediated_at``, read as a fix awaiting its re-test, and a card re-filed by
#5611 and answered left the entry on its older item. Now the reconcile reads the answer of a done
item (``payload.answer.option``): ``accept_unmet`` moves the gap to :data:`ACCEPTED_GAPS` (the
archive, with the person and the date), ``declined`` to ``abandoned_gaps``; only a fix keeps
``remediated_at`` and its re-test. An ended named item gives way to an ended item of its key filed
after it. Entries already in that state are repaired by the next pass, which is idempotent.

#6130 reopen: on a live tenant every pass still logged ``accepted 0``. The entries named the case decision
the cards were folded into, and the cards #5611 re-filed from it are filed in the folded card's scope (the
person's workspace, owned by the person's agent), outside the desk row's scope, so the newest item of the
key was never the re-filed card; a ``no_response`` change with a prevention control comes back as the
production change of that control (#6052), under another key. Now the item re-filed from the named item
(``refiled_from_decision``) settles each gap it decides, whatever its scope, by its own gap key or a
``changes[].gap_item_key`` (:func:`refile_links`); a production change joined to an open decision settles
the gaps its ``changes`` name when it was filed after the entry's item.

#6449: the persona never named its closed-by-retest counter, so runs split it over four keys. The prompts
now name ``counters.gaps_closed_by_retest`` alone, and the pass adds what the three old keys hold to it and
removes them (:func:`fold_closure_counters`); once they are gone it changes nothing.

#7329: the pass first folds the open gap cards outside a case into one per asset and fix
(``ctem/cases/caseless_gap_fold.py``); each entry of a folded card follows it to the card kept.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.openaev_detection_desk import (
    ABANDONED_GAPS,
    ABANDONED_KEEP_LAST,
    CLOSED_BY_RETEST,
    CONFIGURATION_PREFIX,
    COUNTERS,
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
#: #5107 reopen: the remediation item statuses that end a gap's remediation with a fix (its re-test follows).
DONE_ITEM_STATUSES: tuple[str, ...] = ("done",)
#: #5107 reopen: the archive list of the gaps whose remediation item is done; #5119: and whose re-test
#: gave no result within :data:`RETEST_WINDOW_DAYS`.
REMEDIATED_GAPS = "remediated_gaps"
#: #5119: the field a live ``open_gaps`` entry carries once its remediation item is done (its re-test is due).
REMEDIATED_AT = "remediated_at"
#: #5119: how long a done gap awaits its re-test result in ``open_gaps`` before it leaves for the archive.
RETEST_WINDOW_DAYS = 30
#: #5119: the field the desk records a gap's re-test item under, on its ``open_gaps`` entry.
RETEST_ID = "retest_id"
#: #6130: the list of the gaps a person accepted as residual risk (a done remediation item answered
#: :data:`ACCEPT_OPTION`): never a fix awaiting its re-test, archived with the person and the date.
ACCEPTED_GAPS = "accepted_gaps"
#: #6130: the answer options of a remediation item that end it ``done`` without a fix.
ACCEPT_OPTION = "accept_unmet"
DECLINE_OPTION = "declined"
#: #6130: the reasons a settled gap carries.
ACCEPTED_REASON = "accepted as residual risk"
DECLINED_REASON = "remediation declined"

#: #6449: the keys runs counted closures on before the prompts named one: at the top of the state, and
#: under ``counters``.
OLD_CLOSURE_KEYS: tuple[str, ...] = ("closed_by_retest_count", "closed_by_retest")
OLD_CLOSURE_COUNTERS: tuple[str, ...] = ("closed_by_retest",)

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
#: The field names the old shapes used, in the order they are read.
_ASSET_FIELDS = ("asset_id", "asset", "host")
_TECHNIQUE_FIELDS = ("technique_id", "technique", "tech", "t")
_ROOT_FIELDS = ("root_cause", "rc", "cause")
_ITEM_FIELDS = ("item_id", "item", "remediation_item", "remediation_item_id", "work_item_id")
_KEY_FIELDS = ("key", "gap_key", "gap", "item", "correlation_key")
#: #5206: the field naming the CTEM case a gap was proposed on.
_CASE_FIELDS = ("ctem_case_id", "case_id")

#: #5107: where the gaps that left the desk state for good are kept (abandoned, re-test unavailable).
GAPS_ARCHIVE_KEY = f"{STATE_KEY}:gaps-archive"
#: The archive's lists and their bound: the newest items kept, the value under the soft limit.
ARCHIVE_LISTS: tuple[str, ...] = (ABANDONED_GAPS, REMEDIATED_GAPS, ACCEPTED_GAPS, RETEST_UNAVAILABLE)
ARCHIVE_KEEP_LAST = 100
ARCHIVE_MAX_CHARS = 24000
#: The reasons an entry leaves ``open_gaps`` without a cancelled item.
NO_KEY_REASON = "no gap key"
MALFORMED_KEY_REASON = "malformed gap key"
NO_ITEM_REASON = "no remediation item"
#: #5107: the cadence of the reconcile pass (a Redis slot per window, one replica runs it).
RECONCILE_PASS_SECONDS = 600
_RECONCILE_SLOT = "ctem:detection-desk-gap-reconcile:pass"
#: #5107 reopen: a pass that changed nothing still logs its counts once per this many seconds.
QUIET_LOG_SECONDS = 3600.0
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
    from app.services.ctem.cases.case_facts import detection_gap_key

    if key.startswith(CONFIGURATION_PREFIX):
        return key
    parts = key[len(GAP_PREFIX) :].split(":")
    if len(parts) == 3 and all(p.strip() for p in parts):
        return f"{GAP_PREFIX}{detection_gap_key(parts[0], parts[1], parts[2])}"
    if len(parts) == 4 and _UUID.match(parts[0]) and all(p.strip() for p in parts[1:]):
        # #5206: a gap of a CTEM case, its case first.
        return f"{GAP_PREFIX}{parts[0].lower()}:{detection_gap_key(parts[1], parts[2], parts[3])}"
    return key


def is_valid_gap_key(key: str) -> bool:
    """Whether *key* is a gap key a remediation item can carry (#5107). Pure.

    A configuration item key (followed by a platform type), or ``<asset>:<technique>:<root cause>``
    after the gap prefix, three non-empty parts, the cause one of the enumerated root causes; #5206:
    a gap of a CTEM case carries the case id (a uuid) before those three parts.
    """
    if not isinstance(key, str):
        return False
    if key.startswith(CONFIGURATION_PREFIX):
        return bool(key[len(CONFIGURATION_PREFIX) :].strip())
    if not key.startswith(GAP_PREFIX):
        return False
    parts = key[len(GAP_PREFIX) :].split(":")
    if len(parts) == 4 and _UUID.match(parts[0]):
        parts = parts[1:]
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
    from app.services.ctem.cases.case_facts import detection_gap_key

    if not isinstance(entry, dict):
        return ""
    for name in _KEY_FIELDS:
        value = entry.get(name)
        if isinstance(value, str) and value.strip().startswith(GAP_PREFIX):
            return _canonical(value.strip())
    asset, technique, root = _text(entry, _ASSET_FIELDS), _text(entry, _TECHNIQUE_FIELDS), _text(entry, _ROOT_FIELDS)
    if asset and technique and root:
        # #5206: a gap of a CTEM case is that case's own gap, keyed with the case first.
        case = _text(entry, _CASE_FIELDS).lower()
        scope = f"{case}:" if _UUID.match(case) else ""
        return f"{GAP_PREFIX}{scope}{detection_gap_key(asset, technique, root)}"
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
    item_answers: dict[str, dict[str, Any]] | None = None,
    item_created: dict[str, datetime] | None = None,
    refiled: dict[str, dict[str, str]] | None = None,
    change_items: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """The state with ``open_gaps`` keyed, folded and cleared of dead remediations; the counts. Pure.

    *item_status* maps a gap key or a remediation item id to that item's status; *key_items* a gap
    key to the id of the newest item filed under it, which an entry with no item id takes (#5107).
    A gap whose item is cancelled leaves ``open_gaps`` for ``abandoned_gaps`` with its reason and
    date (the newest :data:`ABANDONED_KEEP_LAST` kept); so does an entry with no gap key, a
    malformed one or no remediation item (#5107, counted ``unkeyed``). #5107 reopen: the status of
    the item the entry names wins over its key's; a cancelled or done item gives way to a newer live
    item of the same key; its item under ``item_id`` alone. #5119: a gap whose item is done stays,
    stamped :data:`REMEDIATED_AT` once, while its re-test is due (the desk records ``retest_id`` on it
    and removes it on a passing re-run); it leaves for :data:`REMEDIATED_GAPS` (counted ``remediated``)
    only :data:`RETEST_WINDOW_DAYS` after that stamp.

    #6130: *item_answers* maps an item id to the answer a person gave it (``payload.answer``) and
    *item_created* to its creation time. An ended named item also gives way to an ended item of its key
    created after it (a card re-filed by #5611 and already answered). A done item answered
    :data:`ACCEPT_OPTION` is no fix: its gap leaves for :data:`ACCEPTED_GAPS` (counted ``accepted``),
    one answered :data:`DECLINE_OPTION` for ``abandoned_gaps``, each with the person and the date and
    no :data:`REMEDIATED_AT`; only another done item keeps the gap for its re-test.

    #6130 reopen: *refiled* maps an ended item to the items re-filed from it (``refiled_from_decision``),
    by gap key (:func:`refile_links`). That item wins over the newest item of the key whatever its scope
    or its own key (a ``ctem:production-change:control:`` decision names the gap in ``changes``); a
    cancelled one ends the gap like a cancelled named item. *change_items* maps a gap key to the newest
    production-change decision whose ``changes`` name it, taken when filed after the named item.
    """
    moment = now or datetime.now(UTC)
    when = moment.isoformat()
    value = dict(state or {})
    raw = value.get(OPEN_GAPS)
    if not isinstance(raw, list):
        return value, {"folded": 0, "abandoned": 0, "unkeyed": 0, "remediated": 0, "accepted": 0}
    entries, folded = normalise_open_gaps(raw, item_keys)
    ended = DEAD_ITEM_STATUSES + DONE_ITEM_STATUSES
    kept: list[dict[str, Any]] = []
    gone: list[dict[str, Any]] = []
    remediated: list[dict[str, Any]] = []
    accepted: list[dict[str, Any]] = []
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
        status = item_status.get(item, "") or item_status.get(key, "")
        if status in ended:
            # A gap re-filed after its item ended is live again, under the newer item of its key.
            linked = ((refiled or {}).get(item) or {}).get(key, "").lower()
            if not linked:
                change = (change_items or {}).get(key, "").lower()
                linked = change if change and _created_after(change, item, item_created) else ""
            newer = linked or (key_items or {}).get(key, "").lower()
            newer_status = item_status.get(newer, "") if newer and newer != item else ""
            if newer_status and newer_status not in ended:
                item, status = newer, newer_status
                # #5119: a new remediation, so the old remediation's re-test no longer applies.
                entry = {k: v for k, v in entry.items() if k != RETEST_ID}
            elif newer_status in DONE_ITEM_STATUSES and (newer == linked or _created_after(newer, item, item_created)):
                # #6130: a re-filed card already answered is the gap's item; its done stamp starts again,
                # and a re-test the desk recorded on the entry since then is the newer item's own.
                item, status = newer, newer_status
                entry = {k: v for k, v in entry.items() if k != REMEDIATED_AT}
            elif newer_status in DEAD_ITEM_STATUSES and newer == linked:
                # #6130 reopen: the re-filed card was cancelled: the gap ends with it.
                item, status = newer, newer_status
        entry = with_item_id(entry, item)
        settled = _settled(entry, (item_answers or {}).get(item), status, when)
        if settled is not None:
            target, row = settled
            (accepted if target == ACCEPTED_GAPS else gone).append(row)
            continue
        if status not in ended and REMEDIATED_AT in entry:
            # #5119: a live item again (re-filed or reopened): its re-test window starts at its next done.
            entry = {k: v for k, v in entry.items() if k != REMEDIATED_AT}
        if status in DONE_ITEM_STATUSES:
            since = _parsed_time(entry.get(REMEDIATED_AT))
            if since is None:
                entry = {**entry, REMEDIATED_AT: when}
            elif (moment - since).days >= RETEST_WINDOW_DAYS:
                remediated.append({**entry, "archived_at": when})
                continue
            kept.append(entry)
            continue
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
    for name, rows in ((REMEDIATED_GAPS, remediated), (ACCEPTED_GAPS, accepted)):
        if not rows:
            continue
        previous = value.get(name)
        history = [e for e in previous if isinstance(e, dict)] if isinstance(previous, list) else []
        done_keys = {g.get("key") for g in rows if g.get("key")}
        history = [e for e in history if not e.get("key") or e.get("key") not in done_keys] + rows
        value[name] = history[-ABANDONED_KEEP_LAST:]
    return value, {
        "folded": folded,
        "abandoned": len(gone) - unkeyed,
        "unkeyed": unkeyed,
        "remediated": len(remediated),
        "accepted": len(accepted),
    }


def _created_after(newer: str, item: str, item_created: dict[str, datetime] | None) -> bool:
    """Whether item *newer* was created after item *item* (#6130); False when either time is unknown. Pure."""
    created = item_created or {}
    first, then = created.get(item), created.get(newer)
    return first is not None and then is not None and then > first


def answer_option(answer: Any) -> str:
    """The option key a person chose on a remediation item, lower case; ``""`` when none (#6130). Pure."""
    if not isinstance(answer, dict):
        return ""
    option = answer.get("option")
    return option.strip().casefold() if isinstance(option, str) else ""


def _settled(entry: dict[str, Any], answer: Any, status: str, when: str) -> tuple[str, dict[str, Any]] | None:
    """Where a gap whose done item was answered without a fix goes, and its archived row (#6130). Pure.

    ``None`` when the gap stays: its item is not done, or its answer is a fix (done, deploy, apply).
    The row carries no :data:`REMEDIATED_AT` nor :data:`RETEST_ID`: no re-test follows.
    """
    if status not in DONE_ITEM_STATUSES:
        return None
    option = answer_option(answer)
    if option not in (ACCEPT_OPTION, DECLINE_OPTION):
        return None
    row = {k: v for k, v in entry.items() if k not in (REMEDIATED_AT, RETEST_ID)}
    by = str(answer.get("answered_by") or answer.get("actor") or "").strip()
    at = str(answer.get("answered_at") or "").strip() or when
    if option == ACCEPT_OPTION:
        row.update({"accepted_reason": ACCEPTED_REASON, "accepted_at": at, "settled_at": when})
        if by:
            row["accepted_by"] = by
        return ACCEPTED_GAPS, row
    row.update({"abandoned_reason": DECLINED_REASON, "abandoned_at": at, "settled_at": when})
    if by:
        row["declined_by"] = by
    return ABANDONED_GAPS, row


def _parsed_time(raw: Any) -> datetime | None:
    """*raw* read as an aware ISO time (UTC when naive), ``None`` when it is not one (#5119). Pure."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def with_item_id(entry: dict[str, Any], item: str) -> dict[str, Any]:
    """*entry* with its remediation item under ``item_id`` alone (#5107 reopen). Pure.

    Another item field holding the same uuid (``item``, ``remediation_item``, ...) is dropped; one
    holding anything else (a gap key under ``item``) is kept.
    """
    if not item:
        return entry
    out = {
        name: value
        for name, value in entry.items()
        if not (name in _ITEM_FIELDS[1:] and isinstance(value, str) and value.strip().lower() == item)
    }
    out["item_id"] = item
    return out


def _is_count(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def fold_closure_counters(state: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The state with its closures on ``counters.gaps_closed_by_retest`` alone; how many keys were folded (#6449). Pure.

    Each old key holding a number is added to the counter and removed, so a second call changes nothing.
    A value that is not a number is left as it is: it is no count, and dropping it would lose it.
    """
    value = dict(state or {})
    stored = value.get(COUNTERS)
    if stored is not None and not isinstance(stored, dict):
        return value, 0
    counters = dict(stored or {})
    total = counters.get(CLOSED_BY_RETEST, 0)
    if not _is_count(total):
        return value, 0
    folded = 0
    for holder, names in ((value, OLD_CLOSURE_KEYS), (counters, OLD_CLOSURE_COUNTERS)):
        for name in names:
            if _is_count(holder.get(name)):
                total += holder.pop(name)
                folded += 1
    if folded:
        value[COUNTERS] = {**counters, CLOSED_BY_RETEST: total}
    return value, folded


def split_archive(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """The state without its gaps that left for good, and those gaps by archive list (#5107). Pure.

    ``abandoned_gaps`` and ``remediated_gaps`` leave whole; an ``open_gaps`` entry marked
    ``retest_unavailable`` leaves for the archive list of that name. The open gaps keep their order.
    """
    value = dict(state or {})
    moved: dict[str, list[dict[str, Any]]] = {}
    for name in (ABANDONED_GAPS, REMEDIATED_GAPS, ACCEPTED_GAPS):
        left = value.pop(name, None)
        if isinstance(left, list):
            rows = [e for e in left if isinstance(e, dict) and e]
            if rows:
                moved[name] = rows
        elif left is not None:
            value[name] = left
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


def _open_entries(value: Any) -> list[dict[str, Any]]:
    """The object entries of a desk state value's ``open_gaps`` list. Pure."""
    raw = value.get(OPEN_GAPS) if isinstance(value, dict) else None
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


def item_in_row_scope(row: Any, item: Any) -> bool:
    """Whether remediation *item* belongs to desk state *row* (#5107 reopen). Pure.

    The row's workspace, its person, or the desk agent that owns the row and files the items (as
    owner or creator): the desk's items are often filed in another scope than its state row.
    """
    if row.workspace_id is not None and item.workspace_id == row.workspace_id:
        return True
    if row.user_id is not None and item.user_id == row.user_id:
        return True
    agent = getattr(row, "owner_agent_id", None)
    return agent is not None and agent in (item.owner_agent_id, item.created_by_agent_id)


def item_maps(scope_items: list[Any], named_items: list[Any]) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """The status, item-to-key and key-to-newest-item maps the reconcile reads (#5107 reopen). Pure.

    *scope_items* (oldest first) give the gap keys: the newest item of a key wins, so a gap re-filed
    after a cancel is live again. *named_items*, the items the entries name read by id, give their
    own status and key whatever their scope.
    """
    status: dict[str, str] = {}
    item_keys: dict[str, str] = {}
    key_items: dict[str, str] = {}
    for i in scope_items:
        key = _canonical(str(i.correlation_key))
        status[key] = str(i.status)
        key_items[key] = str(i.id).lower()
    for i in [*scope_items, *named_items]:
        status[str(i.id).lower()] = str(i.status)
        if i.correlation_key:
            item_keys[str(i.id).lower()] = str(i.correlation_key)
    return status, item_keys, key_items


def item_facts(items: list[Any]) -> tuple[dict[str, dict[str, Any]], dict[str, datetime]]:
    """The answer each item carries (``payload.answer``) and its creation time, by item id (#6130). Pure."""
    answers: dict[str, dict[str, Any]] = {}
    created: dict[str, datetime] = {}
    for i in items:
        item_id = str(i.id).lower()
        payload = getattr(i, "payload", None)
        answer = payload.get("answer") if isinstance(payload, dict) else None
        if isinstance(answer, dict):
            answers[item_id] = answer
        at = getattr(i, "created_at", None)
        if isinstance(at, datetime):
            created[item_id] = at if at.tzinfo else at.replace(tzinfo=UTC)
    return answers, created


#: #6130 reopen: what a re-filed card names (#5611) and where a production-change decision lists its gaps.
REFILED_FROM_FIELD = "refiled_from_decision"
PRODUCTION_CHANGE_PREFIX = "ctem:production-change:"


def _linked_keys(item: Any) -> list[str]:
    """The gap keys *item* decides: its own gap key, and each ``changes[].gap_item_key`` (#6130 reopen). Pure."""
    keys: list[str] = []
    own = str(getattr(item, "correlation_key", "") or "")
    if own.startswith(GAP_PREFIX):
        keys.append(_canonical(own))
    payload = getattr(item, "payload", None)
    changes = payload.get("changes") if isinstance(payload, dict) else None
    for change in changes if isinstance(changes, list) else []:
        named = change.get("gap_item_key") if isinstance(change, dict) else None
        if isinstance(named, str) and named.startswith(GAP_PREFIX):
            keys.append(_canonical(named.strip()))
    return list(dict.fromkeys(keys))


def refile_links(items: list[Any]) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Which item settles a gap whose named item ended (#6130 reopen). Pure; *items* oldest first.

    The first map: the decision a card was folded into, then gap key, then the newest item re-filed from
    that decision (``payload.refiled_from_decision``, #5611) deciding that key, whether a gap card or the
    production change of its control (#6052). The second: a gap key to the newest production-change
    decision whose ``changes`` name it (a re-filed change joined to an open decision carries no source).

    #7329: a card folded into the one card of its asset and fix is settled by that card, whose
    ``payload.gaps`` names each gap and the card it came from.
    """
    from app.services.ctem.cases.caseless_gap_fold import listed_gaps

    refiled: dict[str, dict[str, str]] = {}
    change_items: dict[str, str] = {}
    for i in items:
        item_id = str(i.id).lower()
        payload = getattr(i, "payload", None)
        source = payload.get(REFILED_FROM_FIELD) if isinstance(payload, dict) else None
        keys = _linked_keys(i)
        for gap in listed_gaps(payload):
            if gap.get("item_id"):
                refiled.setdefault(str(gap["item_id"]).lower(), {})[_canonical(str(gap["key"]))] = item_id
        if isinstance(source, str) and _UUID.match(source.strip()):
            by_key = refiled.setdefault(source.strip().lower(), {})
            for key in keys:
                by_key[key] = item_id
        if str(getattr(i, "correlation_key", "") or "").startswith(PRODUCTION_CHANGE_PREFIX):
            for key in keys:
                change_items[key] = item_id
    return refiled, change_items


def _created_order(item: Any) -> datetime:
    """The sort key of an item by creation time, the unknown first (#6130 reopen). Pure."""
    at = getattr(item, "created_at", None)
    if not isinstance(at, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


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
        "remediated": 0,
        "accepted": 0,
        "archived": 0,
        "counters_folded": 0,
    }
    if not rows:
        return out
    columns = (
        WorkItem.id,
        WorkItem.correlation_key,
        WorkItem.status,
        WorkItem.user_id,
        WorkItem.workspace_id,
        WorkItem.owner_agent_id,
        WorkItem.created_by_agent_id,
        # #6130: the answer a person gave (payload.answer) and when the item was filed.
        WorkItem.payload,
        WorkItem.created_at,
    )
    items = list(
        (
            await db.execute(
                select(*columns).where(WorkItem.correlation_key.like(f"{GAP_PREFIX}%")).order_by(WorkItem.created_at)
            )
        ).all()
    )
    # #5107 reopen: the item an entry names is read by its id, whatever its key or scope.
    named = sorted({entry_item_id(e) for row in rows for e in _open_entries(row.value)} - {""})
    by_id: dict[str, Any] = {str(i.id).lower(): i for i in items}
    missing = [uuid.UUID(n) for n in named if n not in by_id]
    if missing:
        for i in (await db.execute(select(*columns).where(WorkItem.id.in_(missing)))).all():
            by_id[str(i.id).lower()] = i
    # #6130 reopen: the production-change decisions too, whatever their scope: with the gap cards (every
    # scope) they give the item re-filed from a decision, which settles the gaps folded into it.
    changes = list(
        (
            await db.execute(
                select(*columns)
                .where(WorkItem.correlation_key.like(f"{PRODUCTION_CHANGE_PREFIX}%"))
                .order_by(WorkItem.created_at)
            )
        ).all()
    )
    for i in changes:
        by_id.setdefault(str(i.id).lower(), i)
    refiled, change_items = refile_links(sorted(items + changes, key=_created_order))
    now = datetime.now(UTC)
    answers, created = item_facts(list(by_id.values()))
    for row in rows:
        scope_items = [i for i in items if item_in_row_scope(row, i)]
        status, item_keys, key_items = item_maps(scope_items, list(by_id.values()))
        value, counts = reconcile_open_gaps(
            dict(row.value or {}),
            status,
            now=now,
            item_keys=item_keys,
            key_items=key_items,
            item_answers=answers,
            item_created=created,
            refiled=refiled,
            change_items=change_items,
        )
        value, moved = split_archive(value)
        value, counters_folded = fold_closure_counters(value)
        if value == row.value:
            continue
        out["rows_changed"] += 1
        out["folded"] += counts["folded"]
        out["abandoned"] += counts["abandoned"]
        out["unkeyed"] += counts["unkeyed"]
        out["remediated"] += counts["remediated"]
        out["accepted"] += counts["accepted"]
        out["archived"] += sum(len(rows_) for rows_ in moved.values())
        out["counters_folded"] += counters_folded
        if not dry_run:
            if moved:
                await _write_archive(db, row, moved, now)
            row.value = value
            row.value_updated_at = now
    if not dry_run:
        await db.flush()
    return out


async def _pass_due() -> bool:
    """Take the reconcile pass slot for this window; False without Redis."""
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
    reads a reconciled list. #7329: the open gap cards outside a case fold first, in the same
    transaction, so the list never reads a folded card as an abandoned gap. Never raises.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import caseless_gap_fold

    out: dict[str, Any] = {}
    try:
        if not await _pass_due():
            return out
        async with async_session() as db:
            folded = await caseless_gap_fold.fold_open_gaps(db)
            out = {**await reconcile_state_rows(db, dry_run=False), "cards_folded": folded}
            await db.commit()
    except Exception as exc:
        logger.error("Detection desk gap reconcile pass not run: %s", format_exception_message(exc))
    return out


#: #5107 reopen: when this process last logged a pass's counts (monotonic seconds; 0: never).
_last_logged = 0.0


def should_log_pass(counts: dict[str, Any], *, now: float | None = None) -> bool:
    """Whether a pass's counts are logged: a change always, a pass that ran once per hour (#5107 reopen).

    A pass that did not take its slot (empty counts) is never logged. A silent pass was invisible on
    ctem.one: the counts of a pass that changed nothing show it ran and what it read.
    """
    global _last_logged
    if not counts:
        return False
    at = time.monotonic() if now is None else now
    if (
        counts.get("rows_changed")
        or counts.get("cards_folded")
        or not _last_logged
        or at - _last_logged >= QUIET_LOG_SECONDS
    ):
        _last_logged = at
        return True
    return False
