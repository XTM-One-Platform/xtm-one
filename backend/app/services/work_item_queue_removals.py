# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The time of a merge queue removal a delivery reports, read before the work items are told.

A code host may announce a removal without saying when it happened. The delivery
proves it; its time comes from the host's own record, read with the credential of
an owner of the items concerned. No answer keeps the time the delivery was
received: a failed read never costs an item its wake (#7031).
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from app.core.utils import format_exception_message
from app.integrations.pull_request_events import PullRequestEvent
from app.models.work_item import WorkItem

logger = logging.getLogger(__name__)

#: Longest the reads may hold the delivery, whose sender waits for the answer.
READ_BUDGET_SECONDS = 5.0
#: Owners whose credential is tried for one removal.
MAX_OWNERS = 3


async def date_delivered_removal(event: PullRequestEvent) -> PullRequestEvent:
    """The delivered ``dequeued`` *event* with the code host's removal time, unchanged when not read. Never raises."""
    from app.core.database import async_session
    from app.integrations.reference_state import queue_removal_daters
    from app.services import work_item_blocked_refs, work_item_pull_requests

    daters = queue_removal_daters()
    if event.kind != "dequeued" or not daters:
        return event
    try:
        async with async_session() as db:
            ids = {
                *await work_item_blocked_refs._candidate_ids(db, event),
                *await work_item_pull_requests._candidate_ids(db, event),
            }
            if not ids:
                return event
            owners = select(WorkItem.user_id).where(WorkItem.id.in_(ids), WorkItem.user_id.is_not(None)).distinct()
            credentials = [
                (dater, token)
                for user_id in (await db.execute(owners.limit(MAX_OWNERS))).scalars().all()
                for provider, dater in daters.items()
                if (token := await work_item_blocked_refs.reference_token(db, provider, user_id))
            ]
        async with asyncio.timeout(READ_BUDGET_SECONDS):
            for dater, token in credentials:
                dated = await dater(event, token)
                if dated is not None:
                    return dated
    except Exception as exc:
        logger.warning("Merge queue removal on %s not dated: %s", event.repo, format_exception_message(exc))
    return event
