# SPDX-License-Identifier: Apache-2.0

"""The open decisions of a CTEM case follow its title (#4227).

A decision item copies the case title once, when it is filed: "Remediation
decision: <case title>", and an ask whose question or context names the case
(``remediation_decision.decision_ask``, ``gap_ask_context``). A
first-measurement roll-up (#3202) keeps its title current as assets join or are
measured (``first_measurement.retitle_first_measurement``), so the person deciding
read a card whose count was the one at filing (499 assets on the case, 370 on
its card). Here every open decision of the case is rewritten from the new title:

- the item's title and its ask's question and context, the old title replaced
  by the new one; the options, the recommendation, the answers and the id are
  kept, so the open ``decisions`` row is re-asked in place (``decision_hooks``);
- a member folded into a grouped card (``ctem_decision_groups``): its line on the
  group's card is rewritten too;
- an answered or finished decision is never touched: it records what was asked.

One write per title change, inside the caller's transaction. The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import decision_group_cards

logger = logging.getLogger(__name__)


#: The ask fields that may name the case (its "Full context" too, #5531).
#: The options and the recommendation are never rewritten.
_ASK_TEXT_FIELDS: tuple[str, ...] = ("question", "context", "context_full")


#: The longest item title (the filing writes ``[:200]``).
_TITLE_CHARS = 200


def stored_answer(payload: object) -> Mapping[str, Any] | None:
    """The answer a person gave, stored on the item's *payload* (``answer.answered_at``), else ``None`` (pure).

    The one rule that says an item was answered: an item that no longer waits and stores none was never
    decided by anyone (#7396).
    """
    answer = payload.get("answer") if isinstance(payload, Mapping) else None
    return answer if isinstance(answer, Mapping) and answer.get("answered_at") else None


def _answered(item: Any) -> bool:
    """An item no longer waiting whose answer is stored: the decision it records is kept as asked (pure)."""
    return not getattr(item, "needs_human", None) and stored_answer(item.payload) is not None


def retitled_text(text: object, old: str, new: str) -> str | None:
    """*text* with the case title *old* replaced by *new*; ``None`` when it does not name it (pure)."""
    if not isinstance(text, str) or not old or old == new or old not in text:
        return None
    return text.replace(old, new)


def retitled_ask(ask: object, old: str, new: str) -> dict[str, Any] | None:
    """A copy of *ask* whose question and context name *new*; ``None`` when nothing changes (pure).

    The options, the recommendation, the deadline and the links are copied as
    they are: the person answers the same choice, only its scope reads current.
    """
    if not isinstance(ask, Mapping):
        return None
    changed = {
        field: text for field in _ASK_TEXT_FIELDS if (text := retitled_text(ask.get(field), old, new)) is not None
    }
    if not changed:
        return None
    return {**dict(ask), **changed}


def is_case_decision_key(correlation_key: object, case_id: str) -> bool:
    """Whether *correlation_key* is a ``ctem:<gate>:<case id>`` decision of the case (pure).

    A group card (``ctem:group:...``) names no case and is rewritten from its members.
    """
    key = str(correlation_key or "")
    return key.startswith("ctem:") and key.endswith(f":{case_id}") and not decision_group_cards.is_group_key(key)


async def refresh_open_decisions(
    db: AsyncSession, case_id: uuid.UUID, old_title: str, new_title: str, *, now: datetime | None = None
) -> int:
    """Rewrite the open decisions of *case_id* from *new_title*; how many items changed.

    Each item's title and ask name the new title (same id, options and
    recommendation); a grouped member's line on its group card follows. Never
    raises: a decision left with the old title is logged, the case keeps its new
    title.
    """
    if not old_title or old_title == new_title:
        return 0
    try:
        async with db.begin_nested():
            return await _refresh(db, str(case_id), old_title, new_title, now or datetime.now(UTC))
    except Exception:
        logger.warning("CTEM case %s retitled; its open decisions keep the old title", case_id, exc_info=True)
        return 0


async def _refresh(db: AsyncSession, case_id: str, old: str, new: str, now: datetime) -> int:
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.like(f"ctem:%{case_id}"),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .order_by(WorkItem.created_at)
            )
        )
        .scalars()
        .all()
    )
    changed = 0
    for item in rows:
        if not is_case_decision_key(item.correlation_key, case_id) or _answered(item):
            continue
        title = retitled_text(item.title, old, new)
        ask = retitled_ask(item.ask, old, new)
        if title is None and ask is None:
            continue
        if title is not None:
            item.title = title[:_TITLE_CHARS]
        if ask is not None:
            item.ask = ask  # a new dict: the decision row is re-asked with it (decision_hooks "reask")
        item.last_activity_at = now
        changed += 1
        if title is not None:
            await _refresh_group_line(db, item, now)
    return changed


async def _refresh_group_line(db: AsyncSession, item: Any, now: datetime) -> None:
    """Rewrite the line of a grouped *item* on its group card from its new title."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    group_id = decision_group_cards.group_id_of(item)
    if group_id is None:
        return
    group = (
        await db.execute(
            select(WorkItem)
            .where(WorkItem.id == group_id, WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if group is None or not decision_group_cards.is_group_key(group.correlation_key):
        return
    spec = dict(group.payload or {}).get("group") or {}
    members = [dict(m) for m in spec.get("members") or [] if isinstance(m, Mapping)]
    hit = False
    for member in members:
        if str(member.get("item_id")) == str(item.id):
            member["title"] = str(item.title)[:_TITLE_CHARS]
            hit = True
    if not hit:
        return
    stored_keys = spec.get("option_keys")
    decision_group_cards.write_group(
        group,
        str(spec.get("kind") or decision_group_cards.FIRST_MEASURE),
        str(spec.get("recipient") or ""),
        members,
        now,
        option_keys=[str(k) for k in stored_keys] if isinstance(stored_keys, list) else None,
    )
