# SPDX-License-Identifier: Apache-2.0

"""The removal of an overlapping detection change, tracked as its own production change (#6111).

Two deployed detection changes of a case on the same techniques and asset scope overlap (#6043): the
newer one may duplicate the first (doubled alerts, two rollback paths). The validation gate used to ask a
person to remove it, an action none of its options carried and nothing tracked. Now:

- each newer change of an overlap group (:func:`app.services.ctem_cases_view.overlap_duplicates`) is
  one ``ctem.production_change`` decision, keyed on its rule (``ctem:production-change:rule:<rule id>``,
  the change's event id when it names no readable rule id), created or joined: a second applied change
  of the case seen later joins it, never a second decision;
- its entry in ``payload.changes`` has kind :data:`OVERLAP_REMOVAL` and no gap, so no gap answer, fold
  or re-file ends it, and no card of the case folds into it
  (``work_item_case_decision_fold.decides_card``);
- the validation gate's lead only points to it (``ctem_cases_view.overlap_sentence``).

#6381: the removal is a question, never a recommendation. A shared technique id does not say that the kept
rule detects what the removed one does, so the card says the queries were not compared, shows what was
recorded for each rule and recommends keeping both. The removal never names a rule another deployed change
holds (``remove_ids`` of :func:`app.services.ctem_cases_view.overlap_duplicates`), and a change made of such
rules only files nothing.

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


def _remove_ids(duplicate: dict[str, Any]) -> list[str]:
    """The rule ids the removal of *duplicate* is about: those no other deployed change holds (#6381). Pure."""
    ids = duplicate.get("remove_ids")
    if ids is None:
        ids = (duplicate.get("newer") or {}).get("ids")
    return [str(i).strip() for i in ids or [] if str(i).strip()]


def removal_rule(duplicate: dict[str, Any]) -> str:
    """The rule the removal decision is keyed on: the first rule id to remove, else the change's event id. Pure.

    A newer change returning the same ids as the change it overlaps (two platforms numbering their rules
    alike) is keyed on its event id: the rule id alone would name the change to keep too.
    """
    newer, first = duplicate.get("newer") or {}, duplicate.get("first") or {}
    ids = _remove_ids(duplicate)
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
        "remove_ids": _remove_ids(duplicate)[:20],
        # #6381: rules of the same recorded change that another deployed change holds: they stay deployed.
        "keep_ids": list(duplicate.get("shared_ids") or [])[:20],
        "remove_integration": newer.get("integration"),
        "remove_kind": newer.get("kind"),
        # #6381: "modified" says the rule existed before the change: its rollback restores it, never deletes it.
        "remove_change": newer.get("change"),
        "rollback": newer.get("rollback"),
        "duplicates_event_id": first.get("event_id"),
        "duplicates_ids": list(first.get("ids") or [])[:20],
        "techniques": list(duplicate.get("techniques") or [])[:20],
        "scope": duplicate.get("scope") or None,
    }


#: Techniques a sentence of the card lists before it counts the rest.
_TECHNIQUES_SHOWN = 6


def _listed(techniques: list[str]) -> str:
    more = len(techniques) - _TECHNIQUES_SHOWN
    return ", ".join(techniques[:_TECHNIQUES_SHOWN]) + (f" and {more} more" if more > 0 else "")


def _several_rules(change: dict[str, Any]) -> bool:
    """Whether *change* holds several rules with no record of which technique each one detects (#6381). Pure."""
    return len(change.get("ids") or []) > 1


def removal_ask(
    duplicate: dict[str, Any], changes: list[dict[str, Any]], case_title: object
) -> tuple[dict[str, Any], str, str]:
    """(ask, title, description) of the removal decision of *duplicate*. Pure.

    The card names both sides by their rule ids (``ctem_cases_view.change_label``) and opens on what the
    removal can lose, so the card's cut never drops it; the event ids and the rollback as written go in the
    description. #6381: the queries of the two rules are not compared, so it recommends keeping both.
    """
    from app.services.builtin_tools.ctem_cases import gap_ask
    from app.services.ctem_case_loop import RULE_MODIFIED
    from app.services.ctem_cases_view import change_label
    from app.services.decision_ask import fit

    newer, first = duplicate.get("newer") or {}, duplicate.get("first") or {}
    remove_ids, shared = _remove_ids(duplicate), [str(i) for i in duplicate.get("shared_ids") or []]
    removed, kept = change_label({**newer, "ids": remove_ids}, changes), change_label(first, changes)
    techniques = _listed(duplicate.get("techniques") or [])
    scope = duplicate.get("scope") or "tenant-wide"
    uncovered = _listed(duplicate.get("uncovered") or [])
    staying = change_label({**newer, "ids": shared}) if shared else ""
    facts = [f"{removed} and {kept} are both mapped to {techniques}; their queries were not compared."]
    if uncovered:
        facts.insert(
            0,
            f"Removing {removed} drops the detection of {uncovered}, which {kept} does not cover: keep both, or "
            "deploy that coverage first.",
        )
    else:
        facts.append(f"Removing {removed} can lose a detection that {kept} does not make.")
    if shared:
        facts.append(f"The recorded rollback also reverts {staying}, which must stay deployed.")
    if _several_rules({"ids": remove_ids}):
        facts.append(
            f"{removed} were recorded as one change: which of them detects {techniques} is not recorded, so the "
            "removal can also revert rules that detect something else."
        )
    if _several_rules(first):
        facts.append(f"{kept} were recorded as one change: which of them detects {techniques} is not recorded.")
    facts.append(f"Scope: {scope}.")
    recorded = [
        f"Recorded for {name}: {change.get('pushed') or 'nothing'}"
        for name, change in ((kept, first), (removed, newer))
    ]
    restored = newer.get("change") == RULE_MODIFIED
    if restored:
        facts.append(f"{removed} existed before this change: undoing it restores its previous setting.")
    act = "Restore" if restored else "Remove"
    done = "is set back to what it was before this change" if restored else "is removed"
    lost = f"{uncovered} is no longer detected" if uncovered else f"what only {removed} detects is lost"
    question = fit(f"{act} {removed}, mapped to the same technique as {kept}, or keep both?", 500)
    title = fit(f"Production change: {act.lower()} {removed} or keep it beside {kept}", 200)
    ask = gap_ask(
        case_title,
        " ".join([*facts, *recorded]),
        {
            "question": question,
            "options": [
                {
                    "key": APPLY,
                    "label": fit(f"{act} {removed}", 120),
                    "effect": fit(
                        f"{removed} {done} through its security platform and read back; {kept} stays deployed and "
                        f"{lost}.",
                        400,
                    ),
                },
                {
                    "key": KEEP_BOTH,
                    "label": "Keep both",
                    "effect": "Every rule stays deployed; your reason is recorded on the decision.",
                    "needs_text": True,
                },
                {"key": DECLINED, "label": "Declined", "effect": "Nothing is removed."},
            ],
            "recommendation": KEEP_BOTH,
        },
    )
    body = [
        f"Production change: {act.lower()} {removed} (event {newer.get('event_id') or 'unknown'}, ids to remove "
        f"{', '.join(remove_ids) or 'none'}, via {newer.get('integration') or 'unknown'}), or keep it beside {kept} "
        f"(event {first.get('event_id') or 'unknown'}, ids {', '.join(map(str, first.get('ids') or [])) or 'none'}, via "
        f"{first.get('integration') or 'unknown'}).",
        *facts,
        *recorded,
        f"Rollback of the change to remove, as recorded: {newer.get('rollback') or 'none recorded'}.",
        *([f"Partial duplicate: {removed} alone covers {uncovered}."] if uncovered else []),
        *([f"{removed} was modified, not created, by this change: never delete it."] if restored else []),
        *(
            [f"Never run that rollback as written: ids {', '.join(shared)} belong to another deployed change and stay."]
            if shared
            else []
        ),
        "Answered apply: through the member holding its platform, remove the ids to remove only, never an id another "
        "deployed change of the case holds, read back that the kept rules are still deployed and note the result on "
        "this item; keep_both or declined: note it, nothing to change. This decision opens no gap: answering, folding "
        "or re-filing a gap or a validation gate of the case never ends it.",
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
        "change": f"remove the overlapping detection change {removal_rule(duplicate)}",
        "rollback": entry.get("rollback"),
        "ctem_case_id": entry["case_id"],
        "changes": [entry],
    }


async def removal_states(db: Any, events: list[Any]) -> dict[str, str]:
    """The state of the removal decision of each duplicate change of a case, by its identity (#6111, #6381).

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
        change_identity,
        overlap_duplicates,
    )

    wanted: dict[str, tuple[str, str]] = {}
    for duplicate in overlap_duplicates(applied_detection_changes_of(events)):
        event_id = str(duplicate["newer"].get("event_id") or "")
        key = removal_key(duplicate)
        if event_id and key:
            wanted[change_identity(duplicate["newer"])] = (event_id, key)
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.status, WorkItem.payload).where(
                WorkItem.correlation_key.in_(sorted({key for _event, key in wanted.values()}))
            )
        )
    ).all()
    out: dict[str, str] = {}
    for identity, (event_id, key) in wanted.items():
        for row_key, status, payload in rows:
            changes = (payload or {}).get("changes") if isinstance(payload, dict) else None
            if row_key != key or not any(
                isinstance(c, dict) and str(c.get("remove_event_id") or "") == event_id for c in changes or []
            ):
                continue
            state = REMOVAL_DECIDED if status in WORK_ITEM_TERMINAL_STATUSES else REMOVAL_OPEN
            if out.get(identity) != REMOVAL_OPEN:
                out[identity] = state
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
                        note=f"Joined: the overlapping detection change {change_label(duplicate['newer'], changes)} "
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
