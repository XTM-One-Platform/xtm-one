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

"""The ``google_chat`` channel of a notify ask: a Chat space, or a person's DM with the Chat app.

The app posts where it is; a Google integration, when the ask names one, posts as a user
in a space the app is not in.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.channels.notify_channel import NotifyChannel
from app.services.work_item_notify import NotifyError, PermanentNotifyError, send_failure

_NAME = "google_chat"


def _clean_target(spec: Mapping[str, Any]) -> dict[str, str]:
    """A Google Chat target: ``space`` (``spaces/<id>``) or ``user`` (a person's email, the app's DM)."""
    from app.services.google_chat_decision_cards import space_name

    user = str(spec.get("user") or "").strip()
    raw_space = str(spec.get("space") or "").strip()
    if raw_space and user:
        raise NotifyError("payload.notify with channel google_chat names either space or user, not both")
    if raw_space:
        space = space_name(raw_space)
        if space is None:
            raise NotifyError("payload.notify.space is not a Google Chat space name (spaces/ followed by the space id)")
        return {"channel": _NAME, "space": space}
    if "@" not in user or any(c.isspace() or c == "," for c in user):
        raise NotifyError(
            "payload.notify with channel google_chat needs space (spaces/ followed by the space id) or user, one email address"
        )
    return {"channel": _NAME, "user": user}


def _label(spec: Mapping[str, Any]) -> str:
    return f"the Google Chat space {spec['space']}" if spec.get("space") else f"{spec.get('user') or ''} on Google Chat"


def _target_key(spec: Mapping[str, Any]) -> str:
    return str(spec.get("space") or spec.get("chat_id") or spec.get("user") or "")


async def _send(item: Any, spec: Mapping[str, Any], text: str) -> None:
    """Send *text* to a Google Chat space or a person's DM (#842, S11).

    As the Chat app first (the channel bot, app auth); where the app is not
    in the space or has no DM with the person, as a user through the Google
    integration the ask names (a space only: a user-auth DM needs its space
    name). Nothing could send: :class:`PermanentNotifyError`.
    """
    from app.core.database import async_session
    from app.services import google_chat_decision_cards as gchat

    async with async_session() as db:
        space = await gchat.app_space_for(db, spec)
    if space is not None:
        token = await gchat.app_token()
        channel_sent = bool(token) and await gchat.post_message(token, space, {"text": text}) is not None
        if channel_sent:
            return
    integration = str(spec.get("integration") or "")
    if not integration or not spec.get("space"):
        raise PermanentNotifyError(
            f"the Google Chat app could not post to {_label(spec)}, and no Google integration "
            "and space name are set to post as a user"
        )
    async with gchat.agent_chat_caller(item, integration) as _call:
        sent, content = await _call(gchat.USER_SEND_TOOL, {"space_name": str(spec["space"]), "message": text})
    if not sent:
        raise send_failure(content)


ADAPTER = NotifyChannel(
    position=4,
    clean_target=_clean_target,
    label=_label,
    target_key=_target_key,
    send=_send,
)
