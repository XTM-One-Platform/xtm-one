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

"""What Microsoft 365's tools take."""

from __future__ import annotations

import logging
from typing import Any

from app.core.security import decrypt_json
from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter

logger = logging.getLogger(__name__)


def _compose_style_of(integ: Any) -> str | None:
    """The Compose style field of a Microsoft integration row, ``None`` when unset or unreadable.

    Read from the row already loaded for the binding (no second query); a
    value that cannot be decrypted leaves the default compose style.
    """
    encrypted = getattr(integ, "extra_config_enc", None)
    if not encrypted:
        return None
    try:
        extra = decrypt_json(encrypted)
    except Exception as exc:
        logger.warning(
            "compose_style: failed to decrypt extra_config of integration %s: %s",
            getattr(integ, "id", "?"),
            exc,
        )
        return None
    value = extra.get("compose_style") if isinstance(extra, dict) else None
    if not isinstance(value, str):
        return None
    return value.strip() or None


async def _options(build: ToolBuild) -> dict[str, Any]:
    from app.integrations.providers.entra_delegated_tokens import sharepoint_token_fn
    from app.integrations.providers.microsoft.teams_scope import teams_channel_scope_from_bindings
    from app.services.agent_accounts.sent_log import origin_of

    options: dict[str, Any] = {
        # A transcript embedded in a Teams recording is read through SharePoint's
        # media API, with a token for the recording's host.
        "sp_token_fn": sharepoint_token_fn(build.holder),
        # The mailbox a send goes through, so that mailbox's new_email poller skips it.
        "integration_id": build.integration_id,
        # What produced the run, logged with every message sent through an agent account.
        "send_origin": origin_of(build.context),
    }
    # The CSS of the text the mail tools write (unset: Outlook's own).
    compose_style = _compose_style_of(build.integration)
    if compose_style is not None:
        options["compose_style"] = compose_style
    # An enforced Teams channel Scope(s) is a hard boundary on the Teams tools.
    scope = teams_channel_scope_from_bindings(build.element_scope)
    if scope is not None:
        options["teams_channel_scope"] = scope
    # The agent scopes the mail send guard (one answer per conversation across its runs).
    if build.context.get("agent_id"):
        options["agent_id"] = str(build.context["agent_id"])
    return options


ADAPTER = ToolBuildAdapter(builder_options=_options)
