# SPDX-License-Identifier: Apache-2.0

"""The approval card a person was shown for an OpenCTI draft (#6073).

``apply_opencti_draft`` validates a gated draft only when its content still
matches the fingerprint the draft's approval card disclosed
(``integrations.providers.opencti.draft_fingerprint``). This module answers
which text that is: the context of the answered card (kept on the answer,
``payload.answer.context``), else the context of the card as it was asked.
Only a card a person answered is checked: a card still waiting, applied by a
fleet gate that runs without approval, binds nobody's approval (review of #6082).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.work_item import WorkItem

logger = logging.getLogger(__name__)


def card_text(item: Any) -> str:
    """The card text an approval item showed: the answered card's context, else the waiting ask's."""
    payload = getattr(item, "payload", None) or {}
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if isinstance(answer, dict) and answer.get("context"):
        return str(answer["context"])
    ask = getattr(item, "ask", None) or {}
    return str(ask.get("context") or "") if isinstance(ask, dict) else ""


def answered_card_text(item: Any) -> str | None:
    """The card text a person answered on *item*; ``None`` when no person answered it.

    A card still waiting (no answer stamped) is applied by a gate that runs
    without approval: no person approved its content, so nothing is compared.
    """
    payload = getattr(item, "payload", None) or {}
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if not isinstance(answer, dict) or not answer:
        return None
    return card_text(item)


async def shown_card(db: AsyncSession, draft_id: str, user_id: str | None = None) -> str | None:
    """The card text a person answered on the newest approval item of *draft_id*.

    ``None`` when no card gates it or no person answered it (the gate runs alone).
    """
    from app.agents.opencti_pir_desk import DRAFT_APPROVAL_PREFIX

    did = (draft_id or "").strip()
    if not did:
        return None
    query = select(WorkItem).where(WorkItem.correlation_key == f"{DRAFT_APPROVAL_PREFIX}{did}")
    if user_id:
        with contextlib.suppress(ValueError):
            query = query.where(WorkItem.user_id == uuid.UUID(str(user_id)))
    item = (await db.execute(query.order_by(WorkItem.updated_at.desc()).limit(1))).scalars().first()
    if item is None:
        return None
    return answered_card_text(item)


def make_draft_card_fn(user_id: str | None = None) -> Callable[[str], Awaitable[str | None]]:
    """A callback for ``register_knowledge(draft_card_fn=...)`` on its own session.

    A lookup error fails closed: the empty text names no fingerprint, so the
    draft is not validated.
    """

    async def _shown(draft_id: str) -> str | None:
        try:
            from app.core.database import async_session

            async with async_session() as own_db:
                return await shown_card(own_db, draft_id, user_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Draft approval card lookup failed: %s", format_exception_message(exc))
            return ""

    return _shown
