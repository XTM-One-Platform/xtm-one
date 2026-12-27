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

"""What a work item's ``payload.notify`` reads of the channel it names, whichever vendor sends it.

A channel of a notify ask is one module of ``channels/notify_channels``, named as the
ask names it. ``services/work_item_notify.py`` keeps the ask, its delivery state and its
retries; the channel checks its target, names it and sends.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.adapter_package import AdapterPackage


def _claims_nothing(_spec: Mapping[str, Any]) -> bool:
    return False


@dataclass(frozen=True, kw_only=True)
class NotifyChannel:
    """One channel a notify ask may name."""

    #: Its place where the channels are listed; the first one is the channel of an ask that names none.
    position: int
    #: The recipient fields of an ask, checked; raises ``NotifyError`` for a target that cannot be sent to.
    clean_target: Callable[[Mapping[str, Any]], dict[str, str]]
    #: Who or where an ask sends to, as a person reads it.
    label: Callable[[Mapping[str, Any]], str]
    #: The target as ``WORK_ITEM_NOTIFY_TEST_RECIPIENTS`` lists it.
    target_key: Callable[[Mapping[str, Any]], str]
    #: ``(item, ask, text)``: sends the text, raises when it was not sent.
    send: Callable[[Any, Mapping[str, Any], str], Awaitable[None]]
    #: Why an ask without an integration is refused; ``None``: the channel sends without one.
    integration_missing: str | None = None
    #: Other names an ask may give it.
    aliases: tuple[str, ...] = ()
    #: Whether an ask that names no channel is for this one, read from its fields.
    claims: Callable[[Mapping[str, Any]], bool] = _claims_nothing


_CHANNELS = AdapterPackage("app.channels.notify_channels", NotifyChannel)


def notify_channels() -> dict[str, NotifyChannel]:
    """Every channel a notify ask may name, in their listed order."""
    return dict(sorted(_CHANNELS.items(), key=lambda item: item[1].position))
