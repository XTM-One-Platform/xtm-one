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

"""The "Inventory and findings" tile (#5222): the built-in group ``inventory``.

One tile per domain: the inventory reads (``inventory_query``), the inventory
summary, the exposure findings reads and the inventory writes (rows, imports,
syncs). Before #5222 the reads rode with the company context toggle, the
summary and the findings with ``ctem``, and the writes were their own
administrator-bound group (#5188).

Access is checked per call, never at bind: each read applies its own gate
(the findings read the administrator rule of ``GET /exposure-findings``), and
each write refuses unless the person the turn or run acts for is an
administrator, read again at the call (``organization_context_write._admin``).
XTM One mode only: none in Copilot mode, where there is no inventory.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

INVENTORY_GROUP = "inventory"
_SOURCE = f"builtin:{INVENTORY_GROUP}"


def inventory_tool_names() -> tuple[str, ...]:
    """Every function of the tile, in the order the tile lists them."""
    from .ctem_findings import CTEM_FINDING_TOOL_NAMES
    from .ctem_settings import INVENTORY_SUMMARY_TOOL
    from .inventory_query import INVENTORY_QUERY_TOOLS
    from .organization_write import INVENTORY_WRITE_TOOL_NAMES

    return (
        *INVENTORY_QUERY_TOOLS,
        INVENTORY_SUMMARY_TOOL,
        *CTEM_FINDING_TOOL_NAMES,
        *INVENTORY_WRITE_TOOL_NAMES,
    )


def offers_inventory_tile(builtin_tool_ids: Any) -> bool:
    """Whether a turn or run wires the tile: bound to the agent, XTM One mode only."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    return INVENTORY_GROUP in (builtin_tool_ids or ())


def build_inventory_tile_tools(
    *,
    user_id: str | None,
    caller_is_admin: bool,
    agent_name: str = "",
    conversation_id: str | None = None,
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The tile's functions acting for *user_id*; the writes refuse per call unless an administrator."""
    from .ctem_findings import build_ctem_finding_tools
    from .ctem_settings import (INVENTORY_SUMMARY_TOOL,
                                build_ctem_settings_tools)
    from .inventory_query import build_inventory_query_tools
    from .organization_write import build_inventory_write_tools

    executor = CallableToolExecutor()
    definitions: list[ToolDefinition] = []

    def _take(defs: list[ToolDefinition], source_exec: CallableToolExecutor, keep: set[str] | None = None) -> None:
        for definition in defs:
            if keep is not None and definition.name not in keep:
                continue
            handler = source_exec.handler(definition.name)
            if handler is None:
                continue
            executor.register(definition.name, handler)
            for alias in definition.aliases:
                alias_handler = source_exec.handler(alias)
                if alias_handler is not None:
                    executor.register(alias, alias_handler)
            definitions.append(dataclasses.replace(definition, source=_SOURCE))

    _take(*build_inventory_query_tools())
    scope = str(user_id or "")
    _take(*build_ctem_settings_tools(user_id=scope), keep={INVENTORY_SUMMARY_TOOL})
    _take(*build_ctem_finding_tools(user_id=scope))
    _take(
        *build_inventory_write_tools(
            user_id=user_id,
            caller_is_admin=caller_is_admin,
            agent_name=agent_name,
            conversation_id=conversation_id,
        )
    )
    return definitions, executor


def inventory_tile_tools_for(
    builtin_tool_ids: Any,
    *,
    user_id: str | None,
    caller_is_admin: bool,
    agent_name: str = "",
    conversation_id: str | None = None,
) -> tuple[list[ToolDefinition], CallableToolExecutor] | None:
    """The tile for one turn or run, ``None`` when it is not bound or there is no acting person."""
    if not user_id or not offers_inventory_tile(builtin_tool_ids):
        return None
    return build_inventory_tile_tools(
        user_id=user_id, caller_is_admin=caller_is_admin, agent_name=agent_name, conversation_id=conversation_id
    )


__all__ = [
    "INVENTORY_GROUP",
    "build_inventory_tile_tools",
    "inventory_tile_tools_for",
    "inventory_tool_names",
    "offers_inventory_tile",
]
