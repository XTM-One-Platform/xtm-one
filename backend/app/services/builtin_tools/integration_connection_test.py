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

"""``test_integration``: the integration page's Test button, from a tool (#3946).

The agent side of ``POST /integrations/{id}/test``: the route itself runs, so
the visibility check, the credential holder, the relay route and the stored
``connection_test_status`` are the page's. Offered on the platform tools MCP
server (``/mcp/xtm``), so an agent that just set an integration's key over it
checks the key without asking a person to press the button.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

TEST_INTEGRATION_TOOL = "test_integration"
_SOURCE = "builtin:integrations"


def build_integration_connection_test_tool(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The connectivity test of an integration, acting for *user_id* (the route's own gates)."""
    try:
        scope: uuid.UUID | None = uuid.UUID(str(user_id))
    except ValueError:
        scope = None

    async def _test(integration_id: str = "") -> str:
        from fastapi import HTTPException

        from app.api.v1.integrations import test_integration
        from app.core.database import async_session
        from app.models.user import User

        if not str(integration_id).strip():
            return "integration_id is required (list_integrations names it). Nothing was tested."
        async with async_session() as db:
            user = await db.get(User, scope) if scope else None
            if user is None:
                return "No user: there is no integration to test."
            try:
                result: Any = await test_integration(str(integration_id).strip(), user=user, db=db)
            except HTTPException as exc:
                return f"Not tested: {exc.detail}"
            except Exception:
                logger.warning("Integration connectivity test failed", exc_info=True)
                return "Error: the test could not run right now. Nothing was changed."
        return json.dumps(result, ensure_ascii=False, default=str)

    executor = CallableToolExecutor()
    executor.register(TEST_INTEGRATION_TOOL, _test)
    definition = ToolDefinition(
        name=TEST_INTEGRATION_TOOL,
        effects=Effects.PRODUCES,
        description="Test an integration's connection (its page's Test button); records the result on it.",
        input_schema={
            "type": "object",
            "properties": {"integration_id": {"type": "string"}},
            "required": ["integration_id"],
        },
        source=_SOURCE,
    )
    return [definition], executor


__all__ = ["TEST_INTEGRATION_TOOL", "build_integration_connection_test_tool"]
