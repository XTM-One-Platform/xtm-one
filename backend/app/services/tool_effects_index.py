# SPDX-License-Identifier: Apache-2.0

"""What a tool does, for a caller that holds its name alone.

An activation check, a tool list of an agent or an approval exemption stores
names. The integrations' tools declare their effects on their definitions, so
the name is looked up there first (``hitl_whitelist_derived.provider_tool_effects``,
one introspection per process); only a name no integration defines is read word
by word (``tool_classification.effects_of_name``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.tool_classification import effects_of_name
from app.tools.effects import Effects, ToolEffects


def known_tool_effects(tool_name: str) -> ToolEffects:
    """The effects declared for *tool_name* by an integration, else what the name tells."""
    from app.services.hitl_whitelist_derived import provider_tool_effects

    lowered = tool_name.lower()
    for effects in provider_tool_effects().values():
        if (declared := effects.get(lowered)) is not None:
            return declared
    return effects_of_name(tool_name)


def known_tool_type(tool_name: str) -> str:
    """``read`` or ``write`` for a tool known by its name alone."""
    return known_tool_effects(tool_name).access


def known_to_answer_data(tool_name: str) -> bool | None:
    """Whether the integration or built-in tool *tool_name* declares ``ToolDefinition.answers_data``.

    A name carrying a multi-instance suffix (``search_jira_issues__corp``) is
    read by its base. ``None``: no integration and no built-in defines it (an
    MCP server's or a custom tool), so nothing is known of its answer.
    """
    from app.services.hitl_whitelist_derived import provider_data_tools, provider_tool_effects
    from app.tools.builtin_suites import builtin_answers_data

    lowered = tool_name.lower()
    for name in dict.fromkeys((lowered, lowered.partition("__")[0])):
        providers = [provider for provider, effects in provider_tool_effects().items() if name in effects]
        if providers:
            declared = provider_data_tools()
            return any(name in declared.get(provider, ()) for provider in providers)
        if (builtin := builtin_answers_data(name)) is not None:
            return builtin
    return None


def told_to_write(tool: Mapping[str, Any]) -> bool:
    """Whether an MCP server says its *tool* (an entry of ``discovered_tools``) writes.

    Only the statement that restricts is taken: ``readOnlyHint: true`` is the
    server's word on itself, and lets nothing run that asked before.
    """
    annotations = tool.get("annotations")
    return isinstance(annotations, Mapping) and annotations.get("readOnlyHint") is False


def mcp_tool_effects(tool: Mapping[str, Any]) -> ToolEffects | None:
    """The effects of an MCP server's *tool*: a change when the server says so, else none stated."""
    return Effects.CHANGES if told_to_write(tool) else None
