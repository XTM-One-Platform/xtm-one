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

"""An assignment run's result sent to a Google Chat space or to its owner by the Chat app."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.services.channel_notices import localized_reply, notice_language
from app.services.notify import load_run_user, tell_on_web

logger = logging.getLogger(__name__)


async def notify_run(db: AsyncSession, agent: Agent, message: str, run: AssignmentRun, assignment: Assignment) -> None:
    """Send the run's result to Google Chat as the Chat app (#842, S11, I.4 path (d)).

    The target is ``trigger_config.notify_space`` (a space the app is in),
    else the app's DM with the run's owner (their linked Chat identity). A
    run paused on a decision goes as its cardsV2 card, answered in place;
    anything else, or a card Chat refused, as text. No channel bot, no space
    and no DM: the web notification, as for every channel.
    """
    from app.channels.base import OutboundMessage
    from app.channels.google_chat import GoogleChatChannel, _get_googlechat_creds
    from app.services import google_chat_decision_cards as gchat

    user = await load_run_user(db, run)
    if not user:
        return
    creds = await _get_googlechat_creds()
    token = await GoogleChatChannel(creds["credentials_json"])._get_access_token() if creds else ""
    configured = str((assignment.trigger_config or {}).get("notify_space") or "")
    space = gchat.space_name(configured) if configured else None
    if space is None and token and (name := gchat.chat_user_name(user)):
        space = await gchat.direct_message_space(token, name)
    if not token or space is None:
        logger.info("Google Chat: no app token or no space for run %s, fell back to web", run.id)
        await tell_on_web(run, agent, "Google Chat notification", message)
        return
    language = notice_language(user)
    if run.status == "awaiting_human" and await _send_run_decision_card(db, run, token, space, language):
        return
    channel = GoogleChatChannel(creds["credentials_json"], space_name=space) if creds else None
    sent = (
        await channel.send_message(OutboundMessage(text=f"**{agent.name}**\n\n{localized_reply(message, language)}"))
        if channel
        else None
    )
    if sent:
        logger.info("Google Chat notification sent for assignment run %s", run.id)
        return
    logger.warning("Google Chat notification failed for assignment run %s", run.id)
    await tell_on_web(run, agent, "Google Chat notification", message)


async def _send_run_decision_card(db: AsyncSession, run: AssignmentRun, token: str, space: str, language: str) -> bool:
    """Send the paused run's decision as its Google Chat card (#842, S11); ``False``: send the text."""
    from app.services.decision_router import open_decision
    from app.services.google_chat_decision_cards import send_decision_card

    try:
        decision = await open_decision(db, "run", run.id)
        if decision is None:
            return False
        return await send_decision_card(db, decision, token, space, language=language)
    except Exception as exc:
        logger.warning("Google Chat decision card for run %s not sent: %s", run.id, format_exception_message(exc))
        return False
