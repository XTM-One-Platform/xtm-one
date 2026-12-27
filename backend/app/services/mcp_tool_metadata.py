# SPDX-License-Identifier: Apache-2.0

"""What an MCP client is told about a tool of XTM One's MCP servers.

Every tool listed by ``/mcp/user``, ``/mcp/global``, ``/mcp/opencti``,
``/mcp/openaev``, ``/mcp/opencrq`` and ``/mcp/xtm`` is serialized here, with a
``title`` and the MCP tool ``annotations``. A client reads them to decide which
calls need the user's confirmation, and a catalog review checks them: the Claude
Connectors Directory refuses a tool that has no title or carries the wrong
read-only / destructive hint.

The annotations are the effects the tool declares (``ToolDefinition.effects``,
read through ``services/tool_classification.py``, as the integration catalog's
"Read" badge and the agent loop's dedup cache and loop breaker read them). They
are hints, as the specification says: the tool's own permission gates are what
enforce anything. A tool that declares nothing keeps the specification's
defaults - not read-only, destructive - and ``tests/test_mcp_tool_metadata.py``
fails on such a tool on any MCP surface.

An agent exposed as a tool is a run of the agentic loop, which can do whatever
the agent's tools do: it is never read-only, may be destructive, and reaches an
open world.
"""

from __future__ import annotations

import functools
import hashlib
from typing import Any

from app.services.tool_classification import effects_of
from app.tools.base import ToolDefinition, fit_descriptions_to_surface
from app.tools.effects import ToolEffects

#: The longest tool name the hosted clients accept: Claude's tool names match
#: ``^[a-zA-Z0-9_-]{1,64}$``, and the Claude Connectors Directory applies the
#: same bound. A longer name is a tool the model can never call.
MAX_TOOL_NAME_LENGTH = 64

#: Hex digits of the slug digest that keep two shortened agent names apart:
#: 64 bits, so no one can craft a second slug that shortens to the same name.
_SLUG_DIGEST_LENGTH = 16

#: Opens the digest of a shortened agent name. A slug is always lowercase
#: (``slugify`` and ``validate_slug`` both lower it), so no agent's slug can
#: ever BE another agent's shortened name.
_SHORTENED_MARKER = "X"

#: How a word of a tool name is written in its title.
_TITLE_WORDS = {
    "api": "API",
    "crq": "CRQ",
    "cve": "CVE",
    "cves": "CVEs",
    "id": "ID",
    "ids": "IDs",
    "json": "JSON",
    "kb": "KB",
    "llm": "LLM",
    "mcp": "MCP",
    "mitre": "MITRE",
    "nlq": "NLQ",
    "stix": "STIX",
    "tef": "TEF",
    "url": "URL",
    "xtm": "XTM",
}


@functools.cache
def _product_names() -> dict[str, str]:
    """How the Suite products are written, from the integration catalog."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.hitl_whitelist_platform import PLATFORM_PROVIDERS

    return {key: str(PROVIDER_CATALOG[key]["name"]) for key in PLATFORM_PROVIDERS if key in PROVIDER_CATALOG}


def tool_title(name: str) -> str:
    """The human title of a tool, read from its snake_case name."""
    words = [word for word in name.split("_") if word]
    if not words:
        return name
    products = _product_names()
    titled = [_TITLE_WORDS.get(word.lower()) or products.get(word.lower()) or word for word in words]
    first = titled[0]
    if first == words[0]:
        titled[0] = first[:1].upper() + first[1:]
    return " ".join(titled)


def tool_annotations(effects: ToolEffects, *, title: str) -> dict[str, Any]:
    """The MCP ``ToolAnnotations`` of a tool that does *effects*.

    ``openWorldHint`` is ``False``: the platform servers and XTM One's own act
    on one platform's data, a closed domain - except a tool that starts an
    agent run, which reaches whatever the agent's tools reach."""
    annotations: dict[str, Any] = {
        "title": title,
        "readOnlyHint": effects.only_looks,
        "destructiveHint": effects.destructive,
    }
    if not effects.only_looks:
        annotations["idempotentHint"] = effects.idempotent
    annotations["openWorldHint"] = effects.runs_agent
    return annotations


def tool_to_mcp(defn: ToolDefinition) -> dict[str, Any]:
    """A tool definition in the MCP ``tools/list`` wire format."""
    title = tool_title(defn.name)
    return {
        "name": defn.name,
        "title": title,
        "description": defn.description,
        "inputSchema": defn.input_schema or {"type": "object", "properties": {}},
        "annotations": tool_annotations(effects_of(defn), title=title),
    }


def tools_to_mcp(definitions: list[ToolDefinition]) -> list[dict[str, Any]]:
    """The ``tools/list`` result of a server that serves exactly *definitions*.

    Each description is resolved against that same list
    (``fit_descriptions_to_surface``), as the agent loop resolves it,
    so a tool names another tool only when this server serves it.
    """
    return [tool_to_mcp(d) for d in fit_descriptions_to_surface(definitions) or ()]


def agent_tool_name(slug: str) -> str:
    """The MCP tool name of the agent whose slug is *slug*.

    The slug itself when it fits :data:`MAX_TOOL_NAME_LENGTH`; otherwise its
    head, ``-X`` and a 64-bit digest of the whole slug: stable from one
    request to the next, two long slugs sharing a head stay apart, and the
    uppercase marker keeps any slug from naming a shortened agent.
    """
    if len(slug) <= MAX_TOOL_NAME_LENGTH:
        return slug
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:_SLUG_DIGEST_LENGTH]
    suffix = f"-{_SHORTENED_MARKER}{digest}"
    head = slug[: MAX_TOOL_NAME_LENGTH - len(suffix)].rstrip("-")
    return f"{head}{suffix}"


def agent_tool_annotations(title: str) -> dict[str, Any]:
    """The annotations of an agent exposed as a tool: a run of the agentic loop."""
    return {
        "title": title,
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    }
