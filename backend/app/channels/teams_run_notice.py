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

"""An assignment run's result sent to its owner by the Teams bot."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.services.channel_notices import localized_reply, notice_language
from app.services.notify import load_run_user, tell_on_web

logger = logging.getLogger(__name__)


async def notify_run(db: AsyncSession, agent: Agent, message: str, run: AssignmentRun, _assignment: Assignment) -> None:
    """Send a proactive Microsoft Teams message via the ``teams_bot`` channel bot.

    Uses the conversation reference stored in Redis when the user last
    messaged the bot.  Falls back to a web notification when the bot is not
    configured, the user never messaged it, or delivery fails.
    """
    from app.channels.base import OutboundMessage
    from app.channels.teams import (
        TeamsChannel,
        _get_teams_creds,
        get_conversation_reference,
    )

    # Tenant-aware Bot Framework token from the connected teams_bot.
    creds = await _get_teams_creds()
    if not creds:
        await tell_on_web(run, agent, "Teams notification", "Teams bot not configured — " + message)
        return
    bot_token, app_id = creds

    user = await load_run_user(db, run)
    if not user:
        return

    conv_ref = await get_conversation_reference(user.email)
    if not conv_ref:
        # No stored reference — user hasn't messaged the Teams bot yet
        await tell_on_web(run, agent, "Teams notification", message)
        logger.info("Teams: no conversation reference for %s, fell back to web", user.email)
        return

    if run.status == "awaiting_human" and await _send_run_decision_card(db, run, user, conv_ref):
        return

    # TeamsChannel handles Markdown normalization, chunking against the
    # Teams activity size cap, and the required Activity.from field.
    channel = TeamsChannel(
        conv_ref["service_url"],
        conv_ref["conversation_id"],
        bot_token,
        bot_id=app_id,
    )
    shown = localized_reply(message, notice_language(user))
    result = await channel.send_message(OutboundMessage(text=f"**{agent.name}**\n\n{shown}"))
    if result is not None:
        logger.info("Teams notification sent for assignment run %s", run.id)
    else:
        logger.warning("Teams proactive message failed for assignment run %s", run.id)
        await tell_on_web(run, agent, "Teams notification", message)


async def _send_run_decision_card(db: AsyncSession, run: AssignmentRun, user: object, conv_ref: dict[str, str]) -> bool:
    """Send the paused run's decision as its Teams card, answered in place (#842, S9, I.2).

    ``False`` when the run has no open decision or the card was not taken:
    the caller then sends its text as before.
    """
    from app.channels.teams_decision_delivery import send_decision_card
    from app.services.decision_router import open_decision

    try:
        decision = await open_decision(db, "run", run.id)
        if decision is None:
            return False
        conversation = {
            "service_url": str(conv_ref["service_url"]),
            "conversation_id": str(conv_ref["conversation_id"]),
            "conversation_type": "",
        }
        return await send_decision_card(db, decision, conversation, viewer=user, language=notice_language(user))
    except Exception as exc:
        logger.warning("Teams decision card for run %s not sent: %s", run.id, format_exception_message(exc))
        return False
