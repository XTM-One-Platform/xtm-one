# SPDX-License-Identifier: Apache-2.0

"""``list_my_notifications``: an agent reads the bell of the person it acts for (#2198);
``dismiss_my_notifications``: it marks read entries of that bell, never a decision (#2994).

Registered with the coordination tools (``builtin_tools/work_items.py``), next to
``send_decision_card``: a desk that posted a decision card reads whether it reached
the person's bell. The answer is ``services/notification_feed.build_feed`` for that
person, the bell's own read: the same entries, order and visibility. Nothing is
marked read. Titles and summaries are other people's words, returned inside
untrusted-content delimiters.

``dismiss_my_notifications`` writes the read state the bell's own
``POST /notifications/{id}/dismiss`` writes (``notification_feed.save_read_state``),
so the bell, the phone and ``list_my_notifications`` read the same state. Only
ids on the person's current bell are accepted; a decision entry (a decision kind,
or a waiting work item's ``work_item:`` id) is refused: it stays answerable only
through its own path and is unread until answered anyway (#991). Each write is
audit-logged with the agent and the ids.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.utils import format_exception_message
from app.tools.base import ToolDefinition

logger = logging.getLogger(__name__)

TOOL_NAME = "list_my_notifications"
DISMISS_TOOL_NAME = "dismiss_my_notifications"
#: The most entries one call answers (the bell's own window is 20).
MAX_LIMIT = 50
#: The most ids one dismissal takes.
MAX_DISMISS_IDS = 50


def notifications_definition() -> ToolDefinition:
    """The tool's definition, in the coordination group."""
    return ToolDefinition(
        name=TOOL_NAME,
        description=("The bell of the person you act for: waiting decisions first, then newest. Marks nothing read."),
        input_schema={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": f"1 to {MAX_LIMIT} (default 20)"},
                "offset": {"type": "integer", "description": "Next page"},
            },
        },
        source="builtin:coordination",
    )


def dismiss_definition() -> ToolDefinition:
    """The dismissal's definition, in the coordination group."""
    return ToolDefinition(
        name=DISMISS_TOOL_NAME,
        description="Mark entries of that bell read by id; decisions are refused.",
        input_schema={
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["ids"],
        },
        source="builtin:coordination",
    )


def is_decision_entry(item: dict[str, Any]) -> bool:
    """A bell entry an agent may never dismiss: a decision kind or a waiting work item."""
    from app.services.notification_feed import (DECISION_KINDS,
                                                WORK_ITEM_WAITING_PREFIX)

    return (
        str(item.get("kind") or "") in DECISION_KINDS
        or str(item.get("id") or "").startswith(WORK_ITEM_WAITING_PREFIX)
        or bool(item.get("awaiting_answer"))
    )


def build_dismiss_my_notifications(user_id: str | None, agent_id: str | None = None) -> Callable[..., Awaitable[str]]:
    """The handler of ``dismiss_my_notifications`` for *agent_id* acting for *user_id*."""

    async def _dismiss(ids: list[str] | str | None = None) -> str:
        from app.core.database import async_session
        from app.models.user import User
        from app.services.audit import log_audit
        from app.services.notification_feed import (build_feed,
                                                    load_read_state,
                                                    save_read_state)

        try:
            uid = uuid.UUID(str(user_id))
        except (TypeError, ValueError):
            return "This run acts for nobody, so there is no notification bell to dismiss in."
        wanted = [ids] if isinstance(ids, str) else list(ids or [])
        wanted = list(dict.fromkeys(str(i).strip() for i in wanted if str(i).strip()))
        if not wanted:
            return "Error: ids is required: the entry ids list_my_notifications answers."
        if len(wanted) > MAX_DISMISS_IDS:
            return f"Error: at most {MAX_DISMISS_IDS} ids per call."
        try:
            async with async_session() as db:
                user = await db.get(User, uid)
                if user is None or not user.is_active:
                    return "This run acts for nobody, so there is no notification bell to dismiss in."
                feed = await build_feed(db, user, limit=MAX_LIMIT)
                on_bell = {str(i.get("id")): i for i in feed.get("items") or []}
                refused = [i for i in wanted if i in on_bell and is_decision_entry(on_bell[i])]
                unknown = [i for i in wanted if i not in on_bell]
                accepted = [i for i in wanted if i in on_bell and i not in refused]
                read_at, dismissed = await load_read_state(db, uid)
                fresh = [i for i in accepted if i not in set(dismissed)]
                if fresh:
                    await save_read_state(db, uid, read_at=read_at, dismissed=[*dismissed, *fresh])
                    await log_audit(
                        db,
                        user=user,
                        action="dismiss",
                        entity_type="notification",
                        summary=f"An agent marked {len(fresh)} notification(s) read",
                        details={"agent_id": agent_id, "ids": fresh, "via_agent": True},
                    )
                    await db.commit()
        except Exception as exc:
            logger.error("dismiss_my_notifications failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the notifications could not be dismissed. Nothing was marked read."
        lines = [f"{len(accepted)} entry(ies) marked read ({len(fresh)} newly)."]
        if refused:
            lines.append(f"Refused, decisions answered only on their own path: {', '.join(refused)}.")
        if unknown:
            lines.append(f"Not on the bell, nothing written: {', '.join(unknown)}.")
        return " ".join(lines)

    return _dismiss


def build_list_my_notifications(user_id: str | None) -> Callable[..., Awaitable[str]]:
    """The handler of ``list_my_notifications`` acting for *user_id*."""

    async def _list(limit: int = 20, offset: int = 0) -> str:
        from app.core.database import async_session
        from app.models.user import User
        from app.services.content_safety import wrap_untrusted
        from app.services.notification_feed import build_feed

        try:
            uid = uuid.UUID(str(user_id))
        except (TypeError, ValueError):
            return "This run acts for nobody, so there is no notification bell to read."
        try:
            bounded = max(1, min(int(limit or 20), MAX_LIMIT))
        except (TypeError, ValueError):
            bounded = 20
        try:
            skip = max(0, int(offset or 0))
        except (TypeError, ValueError):
            skip = 0
        try:
            async with async_session() as db:
                user = await db.get(User, uid)
                if user is None or not user.is_active:
                    return "This run acts for nobody, so there is no notification bell to read."
                # Past the first page only the waiting decisions are paged (#2453).
                feed = await build_feed(db, user, limit=bounded, offset=skip, decisions_only=skip > 0)
        except Exception as exc:
            logger.error("list_my_notifications failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the notifications could not be read. Please try again."
        items = feed.get("items") or []
        total = int(feed.get("waiting_decision_total") or 0)
        if not items:
            return (
                "The notification bell is empty."
                if not total
                else f"No entry past offset {skip}; {total} decision(s) wait."
            )
        # The totals are the whole bell's, never the page's (#2453).
        head = (
            f"{len(items)} notification(s) on this page, {total} decision(s) waiting in all, "
            f"{feed.get('unread_total', 0)} unread in all, waiting decisions first"
        )
        next_offset = feed.get("next_offset")
        head += f"; next page: offset={next_offset}:\n" if next_offset is not None else ":\n"
        return head + wrap_untrusted(json.dumps(items, default=str, ensure_ascii=False), "Notification bell")

    return _list


__all__ = [
    "DISMISS_TOOL_NAME",
    "MAX_DISMISS_IDS",
    "MAX_LIMIT",
    "TOOL_NAME",
    "build_dismiss_my_notifications",
    "build_list_my_notifications",
    "dismiss_definition",
    "is_decision_entry",
    "notifications_definition",
]
