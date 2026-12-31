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

"""Who started the agentic work of the current context, for its quota (#7490).

``quota.quota_payer`` decides on how a run was started, never on the presence
of a user id: a scheduled run acts as somebody too. Three states:

* **nothing bound**: a request of the person it acts for (a chat turn, an API
  call). They pay.
* **nobody** (:func:`started_by_nobody`): a schedule, a webhook, an event, a
  work item inbox, a sender the platform did not verify. The agent's owner pays.
* **a payer** (:func:`bind_payer`): part of a request whose payer is settled.
  What it consults, transfers to, delegates or triggers has the same payer.

Work that runs in another process carries its origin under
:data:`QUOTA_ORIGIN_KEY` (:func:`origin_record`), read back by
:func:`queued_origin`. Queued work with no record was started by nobody, or
queued by a release that charged the owner: the owner pays.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from app.core.utils import is_valid_uuid

#: Where queued work keeps its origin: a sub-agent execution's payload, an
#: assignment run's or a flow run's ``trigger_context``.
QUOTA_ORIGIN_KEY = "quota_origin"


@dataclass(frozen=True, slots=True)
class RunOrigin:
    """Started by nobody (``payer_id`` ``None``), or part of a request *payer_id* pays."""

    payer_id: str | None = None


NOBODY = RunOrigin()

_origin: ContextVar[RunOrigin | None] = ContextVar("agentic_run_origin", default=None)


def _register_listener_reset() -> None:
    """An event-bus listener reacts to the work that raised the event: nobody started what it starts."""
    from app.services.event_bus import reset_for_listeners

    reset_for_listeners(_origin, NOBODY)


_register_listener_reset()


def current_origin() -> RunOrigin | None:
    """The origin bound to the current work, ``None`` for a request of the person it acts for."""
    return _origin.get()


@contextmanager
def with_origin(origin: RunOrigin | None) -> Iterator[None]:
    """Run the enclosed work with *origin*, then restore the caller's."""
    token = _origin.set(origin)
    try:
        yield
    finally:
        _origin.reset(token)


def started_by_nobody() -> Any:
    """Run the enclosed work as work no identified person started."""
    return with_origin(NOBODY)


def origin_scoped[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Run *fn* in a scope of its own: the payer it binds never reaches its caller."""

    @functools.wraps(fn)
    async def scoped(*args: P.args, **kwargs: P.kwargs) -> R:
        with with_origin(_origin.get()):
            return await fn(*args, **kwargs)

    return scoped


def bind_payer(payer: object) -> None:
    """Settle the payer of the current request, inside an :func:`origin_scoped` function.

    A payer that names no account (a built-in agent used with none) leaves the
    work started by nobody.
    """
    _origin.set(RunOrigin(str(payer)) if is_valid_uuid(str(payer)) else NOBODY)


def origin_record(person: object) -> dict[str, str]:
    """What work queued now for *person* carries: ``{}`` when nobody started it.

    The payer of the request it is part of, else *person*, whose request it is.
    """
    origin = _origin.get()
    payer = person if origin is None else origin.payer_id
    return {QUOTA_ORIGIN_KEY: str(payer)} if payer is not None and is_valid_uuid(str(payer)) else {}


def with_origin_record(context: dict[str, Any] | None, person: object) -> dict[str, Any] | None:
    """*context* carrying :func:`origin_record` of *person*, a record it already held replaced.

    *person* ``None``: nobody started the work, whatever the current context is.
    """
    record = origin_record(person) if person is not None else {}
    if not record and QUOTA_ORIGIN_KEY not in (context or {}):
        return context
    return {**{k: v for k, v in (context or {}).items() if k != QUOTA_ORIGIN_KEY}, **record}


def cut_origin_record() -> dict[str, str] | None:
    """What a cut turn's resume carries: ``None`` for a person's own request, ``{}`` when nobody started it."""
    return None if _origin.get() is None else origin_record(None)


def queued_origin(record: object) -> RunOrigin:
    """The origin of queued work, read from its payload or ``trigger_context``."""
    payer = record.get(QUOTA_ORIGIN_KEY) if isinstance(record, Mapping) else None
    return RunOrigin(payer) if isinstance(payer, str) and is_valid_uuid(payer) else NOBODY
