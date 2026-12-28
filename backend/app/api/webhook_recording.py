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

"""The route classes of the inbound webhook receivers: every call leaves one record.

The record (``services/webhook_deliveries.py``) is opened by the route class, so
a new receiver on such a router is recorded without a line of its own. It never
changes what the receiver does or answers.
"""

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from fastapi.routing import APIRoute

from app.services import webhook_deliveries

_RECORDED = "__records_the_call__"


def _recording(endpoint: Callable[..., Awaitable[Any]], *, default_outcome: str) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(endpoint)
    async def record(*args: Any, **kwargs: Any) -> Any:
        request = next((value for value in (*args, *kwargs.values()) if isinstance(value, Request)), None)
        if request is None:
            return await endpoint(*args, **kwargs)
        return await webhook_deliveries.observed(
            request, lambda: endpoint(*args, **kwargs), default_outcome=default_outcome
        )

    setattr(record, _RECORDED, True)
    return record


class RecordedRoute(APIRoute):
    """A receiver that hands the calls it takes to a conversation or an inbox."""

    default_outcome = webhook_deliveries.HANDLED

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        # ``include_router`` builds each route again from the endpoint of the first: recorded once.
        if not getattr(endpoint, _RECORDED, False):
            endpoint = _recording(endpoint, default_outcome=self.default_outcome)
        super().__init__(path, endpoint, **kwargs)


class RecordedEventRoute(RecordedRoute):
    """A receiver of events: one that started nothing matched nothing."""

    default_outcome = webhook_deliveries.NO_MATCH
