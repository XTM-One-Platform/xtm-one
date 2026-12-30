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

# SPDX-License-Identifier: Apache-2.0

"""What a run may do, held at the dispatch of its tool calls and carried to the tasks it delegates.

A trigger can start a run that is allowed less than its agent (a check of one CTEM case reads and records,
and changes nothing else, #7377). The limit is bound by the server from the event that started the run, never
from an argument or a prompt. It is read where every tool call is dispatched
(``CompositeToolExecutor.execute_tool``), and a background task the run spawns stores it in its payload, so the
worker that runs the task binds it again.

Each kind of limit names the function that answers a call: ``None`` when it may run, else the refusal. A
function that fails refuses the call.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
from collections.abc import Iterator, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.tools.base import ToolCall, ToolDefinition

logger = logging.getLogger(__name__)

#: The key a queued background task stores its limit under.
RUN_LIMIT_PAYLOAD_KEY = "run_limit"

#: The function that answers the calls of each kind of limit: ``module:function``.
POLICIES: dict[str, str] = {"ctem_case_check": "app.services.ctem.cases.case_check_limit:refusal"}


@dataclass(frozen=True)
class RunLimit:
    """A limit and the object it is about (a case id)."""

    kind: str
    subject: str


_limit: ContextVar[RunLimit | None] = ContextVar("run_limit", default=None)


def current_limit() -> RunLimit | None:
    """The limit of the running turn, ``None`` when it has none."""
    return _limit.get()


def bind_limit(limit: RunLimit | None) -> Token[RunLimit | None]:
    """Bind *limit* to the running context; :func:`reset_limit` takes the token."""
    return _limit.set(limit)


def reset_limit(token: Token[RunLimit | None]) -> None:
    _limit.reset(token)


def limit_payload() -> dict[str, str] | None:
    """The limit of the running turn as a queued task stores it."""
    limit = _limit.get()
    return None if limit is None else {"kind": limit.kind, "subject": limit.subject}


@contextlib.contextmanager
def reopened_limit(payload: Any) -> Iterator[None]:
    """The limit a queued task's *payload* stores, bound around the task.

    A stored limit that cannot be read keeps its place with an unknown kind, which refuses every call.
    """
    stored = payload.get(RUN_LIMIT_PAYLOAD_KEY) if isinstance(payload, Mapping) else None
    limit = None
    if stored is not None:
        value = stored if isinstance(stored, Mapping) else {}
        limit = RunLimit(str(value.get("kind") or ""), str(value.get("subject") or ""))
    token = _limit.set(limit)
    try:
        yield
    finally:
        _limit.reset(token)


async def call_refusal(definition: ToolDefinition | None, call: ToolCall) -> str | None:
    """Why the running turn's limit refuses *call*, ``None`` when it may run."""
    limit = _limit.get()
    if limit is None:
        return None
    try:
        module, _, name = POLICIES[limit.kind].partition(":")
        refused: str | None = await getattr(importlib.import_module(module), name)(limit.subject, definition, call)
        return refused
    except Exception:
        logger.warning("Run limit %r could not answer a call of %s: refused", limit.kind, call.name, exc_info=True)
        return f"Refused, nothing was run: what this run may do could not be read, so {call.name} is not allowed."
