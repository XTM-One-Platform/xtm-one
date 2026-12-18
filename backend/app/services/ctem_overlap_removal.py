# SPDX-License-Identifier: Apache-2.0

"""The removal of a duplicate detection change, tracked as its own production change (#6111).

Two deployed detection changes of a case on the same techniques and asset scope overlap (#6043): the
newer one duplicates the first (doubled alerts, two rollback paths). The validation gate used to ask a
person to remove it, an action none of its options carried and nothing tracked. Now:

- each newer change of an overlap group (:func:`app.services.ctem_cases_view.overlap_duplicates`) is
  one ``ctem.production_change`` decision, keyed on its rule (``ctem:production-change:rule:<rule id>``,
  the change's event id when it names no readable rule id), created or joined: a second applied change
  of the case seen later joins it, never a second decision;
- its entry in ``payload.changes`` has kind :data:`OVERLAP_REMOVAL` and no gap, so no gap answer, fold
  or re-file ends it, and no card of the case folds into it
  (``work_item_case_decision_fold.decides_card``);
- the validation gate's lead only points to it (``ctem_cases_view.overlap_sentence``).

The builders here are pure; :func:`file_overlap_removals` writes, after the change is committed.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The ``kind`` of the entry of a duplicate change to remove in a production change decision's ``changes``.
OVERLAP_REMOVAL = "overlap_removal"
#: The options of the removal decision.
APPLY = "apply"
KEEP_BOTH = "keep_both"
DECLINED = "declined"
#: Most removals one applied change files (a case with more duplicates files the rest at its next change).
MAX_REMOVALS = 5


def removal_rule(duplicate: dict[str, Any]) -> str:
    """The rule the removal decision is keyed on: the newer change's rule id, else its event id. Pure.

    A newer change returning the same ids as the change it duplicates is keyed on its event id: the
    rule id alone would name the change to keep too.
    """
    newer, first = duplicate.get("newer") or {}, duplicate.get("first") or {}
    ids = [str(i).strip() for i in newer.get("ids") or [] if str(i).strip()]
    same = ids == [str(i).strip() for i in first.get("ids") or [] if str(i).strip()]
    if ids and not same and newer.get("kind") == "detection_rule":
        return ids[0]
    return str(newer.get("event_id") or (ids[0] if ids else "")).strip()


def removal_key(duplicate: dict[str, Any]) -> str:
    """The correlation key of the removal decision of *duplicate*, ``""`` without a rule or event id. Pure."""
    from app.services.builtin_tools.ctem_cases import production_change_rule_key

    return production_change_rule_key(removal_rule(duplicate))


def removal_entry(duplicate: dict[str, Any], case_id: object, case_title: object = "") -> dict[str, Any]:
    """The entry of *duplicate* in the decision's ``changes``: one per case and duplicate change. Pure."""
    newer, first = duplicate.get("newer") or {}, duplicate.get("first") or {}
    return {
        "kind": OVERLAP_REMOVAL,
        "case_id": str(case_id),
        "case_title": str(case_title or "")[:200],
        "gap": f"{OVERLAP_REMOVAL}:{newer.get('event_id') or removal_rule(duplicate)}",
        "remove_event_id": newer.get("event_id"),
        "remove_ids": list(newer.get("ids") or [])[:20],
        "remove_integration": newer.get("integration"),
        "remove_kind": newer.get("kind"),
        "rollback": newer.get("rollback"),
        "duplicates_event_id": first.get("event_id"),
        "duplicates_ids": list(first.get("ids") or [])[:20],
        "techniques": list(duplicate.get("techniques") or [])[:20],
        "scope": duplicate.get("scope") or None,
    }


def removal_ask(
    duplicate: dict[str, Any], changes: list[dict[str, Any]], case_title: object
) -> tuple[dict[str, Any], str, str]:
    """(ask, title, description) of the removal decision of *duplicate*. Pure.

    The card names the changes in words (``ctem_cases_view.change_label``); the ids, the event ids and the
    rollback as written go in the description, where a person never has to read them on the card.
    """
    from app.services.builtin_tools.ctem_cases import gap_ask_context
    from app.services.ctem_cases_view import change_label
    from app.services.decision_ask import fit

    newer, first = duplicate.get("newer") or {}, duplicate.get("first") or {}
    removed, kept = change_label(newer, changes), change_label(first, changes)
    techniques = ", ".join(duplicate.get("techniques") or [])
    scope = duplicate.get("scope") or "tenant-wide"
    uncovered = ", ".join(duplicate.get("uncovered") or [])
    if uncovered:
        coverage = (
            f"Removing the newer one drops the detection of {uncovered}, which {kept} does not cover: keep both, "
            "or deploy that coverage first."
        )
        apply_effect = (
            f"{removed} is removed through its security platform with its recorded rollback and read back; {kept} "
            f"stays deployed and {uncovered} is no longer detected."
        )
    else:
        coverage = "Removing the newer one keeps the coverage."
        apply_effect = (
            f"{removed} is removed through its security platform with its recorded rollback and read back; {kept} "
            "stays deployed."
        )
    question = fit(f"Remove the duplicate detection change {removed}, which repeats {kept}?", 500)
    title = fit(f"Production change: remove the duplicate detection change {removed}", 200)
    ask = {
        "question": question,
        "context": gap_ask_context(
            case_title,
            f"Two deployed detection changes overlap on {techniques} ({scope}): {removed} duplicates {kept}, so "
            f"every detection alerts twice and has two rollback paths. {coverage}",
        ),
        "options": [
            {
                "key": APPLY,
                "label": "Remove the duplicate",
                "effect": apply_effect,
            },
            {
                "key": KEEP_BOTH,
                "label": "Keep both",
                "effect": "Both changes stay deployed; your reason is recorded on the decision.",
                "needs_text": True,
            },
            {"key": DECLINED, "label": "Declined", "effect": "Nothing is removed."},
        ],
        "recommendation": KEEP_BOTH if uncovered else APPLY,
    }
    body = [
        f"Production change: remove the duplicate detection change {removed} (event "
        f"{newer.get('event_id') or 'unknown'}, ids {', '.join(map(str, newer.get('ids') or [])) or 'none'}, via "
        f"{newer.get('integration') or 'unknown'}).",
        f"It duplicates {kept} (event {first.get('event_id') or 'unknown'}, ids "
        f"{', '.join(map(str, first.get('ids') or [])) or 'none'}) on {techniques} ({scope}).",
        f"Rollback of the change to remove, as recorded: {newer.get('rollback') or 'none recorded'}.",
        *(
            [f"Partial duplicate: {removed} alone covers {uncovered}; removing it drops that detection."]
            if uncovered
            else []
        ),
        "Answered apply: remove it through the member holding its platform with that rollback, read it back and "
        "note the result on this item; keep_both or declined: note it, nothing to change. This decision opens no "
        "gap: answering, folding or re-filing a gap or a validation gate of the case never ends it.",
    ]
    return ask, title, "\n\n".join(body)


def removal_payload(
    duplicate: dict[str, Any], entry: dict[str, Any], gate: str = "ctem.production_change"
) -> dict[str, Any]:
    """The payload of the removal decision of *duplicate*. Pure."""
    return {
        "gate": gate,
        "rule_id": removal_rule(duplicate),
        "root_cause": OVERLAP_REMOVAL,
        "change": f"remove the duplicate detection change {removal_rule(duplicate)}",
        "rollback": entry.get("rollback"),
        "ctem_case_id": entry["case_id"],
        "changes": [entry],
    }


async def removal_states(db: Any, events: list[Any]) -> dict[str, str]:
    """The state of the removal decision of each duplicate change of a case, by its event id (#6111).

    ``open`` for a decision not finished yet, ``decided`` for a done or cancelled one; a duplicate with no
    decision (overlap recorded before #6111, a filing that failed or was cut at :data:`MAX_REMOVALS`) is
    absent, so the validation card never claims a production change that does not exist. Raises on a
    database error: the caller keeps the card without the lead.
    """
    from sqlalchemy import select

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_cases_view import (
        REMOVAL_DECIDED,
        REMOVAL_OPEN,
        applied_detection_changes_of,
        overlap_duplicates,
    )

    wanted: dict[str, str] = {}
    for duplicate in overlap_duplicates(applied_detection_changes_of(events)):
        event_id = str(duplicate["newer"].get("event_id") or "")
        key = removal_key(duplicate)
        if event_id and key:
            wanted[event_id] = key
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.status, WorkItem.payload).where(
                WorkItem.correlation_key.in_(sorted(set(wanted.values())))
            )
        )
    ).all()
    out: dict[str, str] = {}
    for event_id, key in wanted.items():
        for row_key, status, payload in rows:
            changes = (payload or {}).get("changes") if isinstance(payload, dict) else None
            if row_key != key or not any(
                isinstance(c, dict) and str(c.get("remove_event_id") or "") == event_id for c in changes or []
            ):
                continue
            state = REMOVAL_DECIDED if status in WORK_ITEM_TERMINAL_STATUSES else REMOVAL_OPEN
            if out.get(event_id) != REMOVAL_OPEN:
                out[event_id] = state
    return out


async def _decided_before(key: str, event_id: object) -> bool:
    """Whether a removal of *event_id* under *key* was already decided (a done or cancelled decision)."""
    from sqlalchemy import String, cast, select

    from app.core.database import async_session
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    if not event_id:
        return False
    async with async_session() as db:
        found = (
            await db.execute(
                select(WorkItem.id)
                .where(
                    WorkItem.correlation_key == key,
                    WorkItem.status.in_(WORK_ITEM_TERMINAL_STATUSES),
                    cast(WorkItem.payload, String).like(f"%{event_id}%"),
                )
                .limit(1)
            )
        ).first()
    return found is not None


async def file_overlap_removals(
    case: Any, events: list[Any], *, user_id: object, agent_id: object
) -> list[dict[str, Any]]:
    """File or join one removal decision per duplicate detection change of *case* (#6111). Never raises.

    *events* is the case history after the change was committed. One answer per duplicate:
    ``{production_change_key, decision_item_id, joined, remove}``; a duplicate whose removal was
    already decided is skipped, never asked again.
    """
    from app.services.builtin_tools.ctem_cases import merge_rule_changes
    from app.services.company_managed_writes import agent_writer
    from app.services.ctem_cases_view import applied_detection_changes_of, change_label, overlap_duplicates
    from app.services.work_item import create_work_item, update_work_item

    out: list[dict[str, Any]] = []
    try:
        changes = applied_detection_changes_of(events)
        duplicates = overlap_duplicates(changes)[:MAX_REMOVALS]
    except Exception:
        logger.warning("CTEM case %s: overlap removals unreadable", getattr(case, "id", None), exc_info=True)
        return out
    writer = agent_writer(is_company_managed=False, agent_id=agent_id)
    for duplicate in duplicates:
        key = removal_key(duplicate)
        if not key:
            continue
        entry = removal_entry(duplicate, case.id, getattr(case, "title", ""))
        try:
            if await _decided_before(key, entry.get("remove_event_id")):
                continue
            ask, title, description = removal_ask(duplicate, changes, getattr(case, "title", ""))
            item = dict(
                await create_work_item(
                    user_id=str(user_id),
                    title=title,
                    description=description,
                    owner_agent_id=str(agent_id) if agent_id else None,
                    created_by_agent_id=str(agent_id) if agent_id else None,
                    priority="high",
                    correlation_key=key,
                    payload=removal_payload(duplicate, entry),
                    needs_human=True,
                    ask=ask,
                    dedupe=True,
                    dedupe_by="key",
                    writer=writer,
                )
                or {}
            )
            joined = False
            if item.get("deduplicated"):
                stored = dict(item.get("payload") or {})
                merged, joined = merge_rule_changes(stored.get("changes"), entry)
                if joined:
                    await update_work_item(
                        str(item["id"]),
                        user_id=str(user_id),
                        payload={**stored, "changes": merged},
                        note=f"Joined: the duplicate detection change {change_label(duplicate['newer'], changes)} "
                        f"of case {case.id}.",
                        stamp_note=True,
                        writer=writer,
                    )
            out.append(
                {
                    "production_change_key": key,
                    "decision_item_id": str(item.get("id") or "") or None,
                    "joined": joined,
                    "remove": change_label(duplicate["newer"], changes),
                }
            )
        except Exception:
            logger.warning("CTEM case %s: overlap removal %s not filed", case.id, key, exc_info=True)
    return out


__all__ = [
    "APPLY",
    "DECLINED",
    "KEEP_BOTH",
    "MAX_REMOVALS",
    "OVERLAP_REMOVAL",
    "file_overlap_removals",
    "removal_ask",
    "removal_entry",
    "removal_key",
    "removal_payload",
    "removal_rule",
    "removal_states",
]
