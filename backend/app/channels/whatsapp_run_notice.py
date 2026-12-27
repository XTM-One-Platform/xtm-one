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

"""An assignment run's result sent to its owner by the WhatsApp bot."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.services.channel_notices import localized_reply, notice_language
from app.services.notify import load_run_user, tell_on_web
from app.services.vault import reveal_field, reveal_json_field

logger = logging.getLogger(__name__)


async def notify_run(db: AsyncSession, agent: Agent, message: str, run: AssignmentRun, _assignment: Assignment) -> None:
    """Send a WhatsApp DM to the run's owner via the ``whatsapp_bot`` channel bot.

    The recipient phone number comes from the user's linked channel identity
    (``whatsapp:<phone>``), recorded automatically the first time they
    message the bot.  Falls back to a web notification when the bot is not
    configured, no identity is linked, or delivery fails.
    """
    from app.channels.base import OutboundMessage, get_channel_bot
    from app.channels.whatsapp import WhatsAppChannel

    bot = await get_channel_bot("whatsapp_bot")
    access_token = (await reveal_field(bot, "api_key_enc") if bot else None) or ""
    extra = (await reveal_json_field(bot, "extra_config_enc") or {}) if bot else {}
    phone_number_id = extra.get("phone_number_id", "")
    if not access_token or not phone_number_id:
        await tell_on_web(run, agent, "WhatsApp notification", "WhatsApp bot not configured — " + message)
        return

    user = await load_run_user(db, run)
    if not user:
        return

    phone = next(
        (key.split(":", 1)[1] for key in (user.channel_identities or {}) if key.startswith("whatsapp:")),
        "",
    )
    if not phone:
        logger.info(
            "WhatsApp: no linked WhatsApp identity for %s, fell back to web",
            user.email,
        )
        await tell_on_web(run, agent, "WhatsApp notification", message)
        return

    channel = WhatsAppChannel(phone_number_id, access_token)
    result = await channel.send_message(
        OutboundMessage(
            text=f"*{agent.name}*\n\n{localized_reply(message, notice_language(user))}",
            channel_user_id=phone,
        )
    )
    if result:
        logger.info("WhatsApp notification sent for assignment run %s", run.id)
    else:
        logger.warning("WhatsApp notification failed for assignment run %s", run.id)
        await tell_on_web(run, agent, "WhatsApp notification", message)
