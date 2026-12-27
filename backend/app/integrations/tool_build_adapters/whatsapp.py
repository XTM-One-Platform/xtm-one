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

"""What WhatsApp's tools take."""

from __future__ import annotations

from typing import Any

from app.integrations.tool_build_adapter import ToolBuild, ToolBuildAdapter


async def _options(build: ToolBuild) -> dict[str, Any]:
    """The integration whose received messages the read tools return, and what
    produced the run, logged with every message sent through an agent account."""
    from app.services.agent_accounts.sent_log import origin_of

    return {"integration_id": build.integration_id, "send_origin": origin_of(build.context)}


ADAPTER = ToolBuildAdapter(builder_options=_options)
