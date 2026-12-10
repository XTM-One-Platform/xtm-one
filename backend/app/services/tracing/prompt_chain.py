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

"""Model-call span inputs that store only what changed (format 2).

A loop of N model calls used to store N full prompts. A format-2 input holds
the messages from the first one that differs from the previous call of its
chain, the count of identical leading messages, and the span it continues.
System prompts and tool lists are stored once per trace, in the trace input's
``prompt_registry``, and referenced by hash. :func:`rebuild_input` is the one
way back to the prompt the model received.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

FORMAT = 2
#: The chain of the agent loop's own calls (main call, continuation, empty
#: retry, forced answer). One-shot side calls are not chained.
AGENT_LOOP_CHAIN = "agent_loop"
REGISTRY_KEY = "prompt_registry"

_INTERNAL_KEYS = frozenset(
    {"format", "messages", "prior_message_count", "base_span_id", "tools_ref", "system_prompt_ref"}
)

Resolver = Callable[[Any], Awaitable[Any]]


def is_format2(value: Any) -> bool:
    return isinstance(value, dict) and value.get("format") == FORMAT


def _register(registry: dict, kind: str, value: Any) -> str:
    canonical = json.dumps([kind, value], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    ref = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    registry.setdefault(ref, {"kind": kind, "value": value})
    return ref


def _normalise(messages: list, registry: dict) -> list:
    out: list = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system" and isinstance(message.get("content"), str):
            ref = _register(registry, "system_prompt", message["content"])
            message = {k: v for k, v in message.items() if k != "content"} | {"content_ref": ref}
        out.append(message)
    return out


def _common_prefix(previous: list, current: list) -> int:
    k = 0
    for before, now in zip(previous, current, strict=False):
        if before != now:
            break
        k += 1
    return k


def encode_generation_input(
    payload: dict,
    *,
    registry: dict,
    chains: dict | None,
    chain: str | None,
    span_id: str,
) -> dict:
    """The format-2 form of a ``build_trace_input`` payload (already JSON-able).

    *registry* and *chains* live on the trace root and are mutated. With a
    *chain*, the messages are encoded against that chain's previous call and
    the chain then points at this span.
    """
    encoded: dict = {k: v for k, v in payload.items() if k not in {"messages", "tools", "system_prompt"}}
    encoded["format"] = FORMAT
    if isinstance(payload.get("system_prompt"), str) and payload["system_prompt"]:
        encoded["system_prompt_ref"] = _register(registry, "system_prompt", payload["system_prompt"])
    if payload.get("tools"):
        encoded["tools_ref"] = _register(registry, "tool_list", payload["tools"])

    messages = _normalise(list(payload.get("messages") or []), registry)
    previous = chains.get(chain) if chain and chains is not None else None
    # Longest common prefix rather than "strict extension": the loop prunes,
    # compacts and edits its history in place between calls, and a
    # strict-prefix rule would store most of those calls in full.
    k = _common_prefix(previous["messages"], messages) if previous else 0
    if k:
        encoded["prior_message_count"] = k
        encoded["base_span_id"] = previous["span_id"]
    encoded["messages"] = messages[k:]
    if chain and chains is not None:
        chains[chain] = {"span_id": span_id, "messages": messages}
    return encoded


async def _identity(value: Any) -> Any:
    return value


def _loader(span_inputs: dict[str, Any], resolve: Resolver | None, cache: dict[str, Any]) -> Resolver:
    """Each stored span input resolved at most once (a chain shares its bases)."""
    resolve = resolve or _identity

    async def load(span_id: str) -> Any:
        if span_id not in cache:
            cache[span_id] = await resolve(span_inputs.get(span_id))
        return cache[span_id]

    return load


async def rebuild_input(
    trace_input: Any,
    span_inputs: dict[str, Any],
    span_id: str,
    *,
    resolve: Resolver | None = None,
    _cache: dict[str, Any] | None = None,
) -> dict | None:
    """The full input of format-2 span *span_id*, or ``None`` for any other span.

    *span_inputs* maps span id → stored input (an offload envelope is passed
    to *resolve*); *trace_input* must already be resolved. A missing base span
    or registry entry sets ``earlier_context_unavailable`` instead of raising.
    """
    load = _loader(span_inputs, resolve, _cache if _cache is not None else {})
    target = await load(span_id)
    if not is_format2(target):
        return None
    registry = trace_input.get(REGISTRY_KEY) if isinstance(trace_input, dict) else None
    registry = registry if isinstance(registry, dict) else {}

    unavailable = False
    chain = [target]
    seen = {span_id}
    current = target
    while int(current.get("prior_message_count") or 0) > 0:
        base_id = str(current.get("base_span_id") or "")
        if not base_id or base_id in seen or base_id not in span_inputs:
            unavailable = True
            break
        seen.add(base_id)
        base = await load(base_id)
        if not is_format2(base):
            unavailable = True
            break
        chain.append(base)
        current = base

    messages = list(chain[-1].get("messages") or [])
    for item in reversed(chain[:-1]):
        messages = messages[: int(item.get("prior_message_count") or 0)] + list(item.get("messages") or [])

    def _value(ref: Any) -> Any:
        nonlocal unavailable
        entry = registry.get(ref) if isinstance(ref, str) else None
        if not isinstance(entry, dict):
            unavailable = True
            return None
        return entry.get("value")

    inlined: list = []
    for message in messages:
        if isinstance(message, dict) and "content_ref" in message:
            value = _value(message["content_ref"])
            if value is not None:
                message = {k: v for k, v in message.items() if k != "content_ref"} | {"content": value}
        inlined.append(message)

    result: dict = {k: v for k, v in target.items() if k not in _INTERNAL_KEYS}
    if "system_prompt_ref" in target:
        result["system_prompt"] = _value(target["system_prompt_ref"])
    result["messages"] = inlined
    if "tools_ref" in target:
        result["tools"] = _value(target["tools_ref"])
    result["rebuilt"] = True
    result["earlier_context_unavailable"] = unavailable
    return result


async def rebuild_inputs(
    trace_input: Any,
    span_inputs: dict[str, Any],
    span_ids: list[str],
    *,
    resolve: Resolver | None = None,
) -> dict[str, dict]:
    """The rebuilt input of each format-2 span among *span_ids*, each stored input resolved once."""
    cache: dict[str, Any] = {}
    out: dict[str, dict] = {}
    for span_id in span_ids:
        rebuilt = await rebuild_input(trace_input, span_inputs, span_id, resolve=resolve, _cache=cache)
        if rebuilt is not None:
            out[span_id] = rebuilt
    return out


async def resolve_stored(value: Any) -> Any:
    """A stored payload, fetched from object storage when offloaded; the envelope when the fetch fails."""
    from app.services.tracing.payload_offload import resolve_payload

    try:
        return await resolve_payload(value)
    except Exception:
        return value


async def rebuild_stored_span(
    stored: Any,
    trace_input: Any,
    span_id: str,
    load_inputs: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[Any, dict | None]:
    """One stored span input, resolved, and its full prompt (``None`` when not format 2).

    The resolved value comes back so an offloaded input is fetched once.
    *load_inputs* returns the trace's model-call inputs by span id, read only
    for a format-2 span.
    """
    resolved = await resolve_stored(stored)
    if not is_format2(resolved):
        return resolved, None
    inputs = dict(await load_inputs())
    inputs[span_id] = resolved
    rebuilt = await rebuild_input(await resolve_stored(trace_input), inputs, span_id, resolve=resolve_stored)
    return resolved, rebuilt
