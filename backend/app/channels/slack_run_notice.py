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

"""An assignment run's result sent to its owner by the Slack bot."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message, markdown_to_slack
from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.services.channel_notices import localized_reply, notice_language
from app.services.notify import load_run_user, tell_on_web
from app.services.vault import reveal_field

logger = logging.getLogger(__name__)


async def notify_run(db: AsyncSession, agent: Agent, message: str, run: AssignmentRun, _assignment: Assignment) -> None:
    """Send a Slack DM to the run's owner via the ``slack_bot`` channel bot.

    Resolves the user's Slack ID by email (``users.lookupByEmail``, requires
    the ``users:read.email`` scope) and DMs them; a refused
    message goes to the web instead.
    """
    import httpx

    from app.channels.base import get_channel_bot

    bot = await get_channel_bot("slack_bot")
    bot_token = (await reveal_field(bot, "api_key_enc") if bot else None) or ""
    if not bot_token:
        await tell_on_web(run, agent, "Slack notification", "Slack bot not configured — " + message)
        return

    user = await load_run_user(db, run)
    if not user:
        return

    headers = {"Authorization": f"Bearer {bot_token}"}
    async with httpx.AsyncClient(timeout=30) as client:
        lookup = await client.get(
            "https://slack.com/api/users.lookupByEmail",
            headers=headers,
            params={"email": user.email},
        )
        lookup_data = lookup.json()
        slack_user_id = lookup_data.get("user", {}).get("id") if lookup_data.get("ok") else None
        if not slack_user_id:
            logger.info(
                "Slack: could not resolve %s to a Slack user (%s), fell back to web",
                user.email,
                lookup_data.get("error", "unknown"),
            )
            await tell_on_web(run, agent, "Slack notification", message)
            return

        if run.status == "awaiting_human" and await _send_run_decision_card(db, run, user, bot_token, slack_user_id):
            return

        resp = await client.post(
            "https://slack.com/api/chat.postMessage",
            headers={**headers, "Content-Type": "application/json; charset=utf-8"},
            json={
                "channel": slack_user_id,
                "text": markdown_to_slack(f"*{agent.name}*\n{localized_reply(message, notice_language(user))}"),
            },
        )
        resp_data = resp.json()

    if resp_data.get("ok"):
        logger.info("Slack notification sent for assignment run %s", run.id)
    else:
        logger.warning(
            "Slack notification failed for assignment run %s: %s",
            run.id,
            resp_data.get("error", "unknown"),
        )
        await tell_on_web(run, agent, "Slack notification", message)


async def _send_run_decision_card(
    db: AsyncSession, run: AssignmentRun, user: object, bot_token: str, slack_user_id: str
) -> bool:
    """Send the paused run's decision as its Slack card, answered in place (#842, S10, I.2).

    ``False`` when the run has no open decision or Slack refused the card: the
    caller then sends its text as before.
    """
    from app.services.decision_router import open_decision
    from app.services.slack_decision_cards import send_decision_card

    try:
        decision = await open_decision(db, "run", run.id)
        if decision is None:
            return False
        return await send_decision_card(db, decision, bot_token, slack_user_id, language=notice_language(user))
    except Exception as exc:
        logger.warning("Slack decision card for run %s not sent: %s", run.id, format_exception_message(exc))
        return False
