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

"""The ``teams_channel`` channel of a notify ask: a Teams channel."""

from __future__ import annotations

from app.channels import microsoft_notify as microsoft
from app.channels.notify_channel import NotifyChannel

ADAPTER = NotifyChannel(
    position=2,
    clean_target=microsoft.clean_channel,
    label=lambda _spec: "a Teams channel",
    target_key=lambda spec: f"{spec.get('team_id') or ''}/{spec.get('channel_id') or ''}",
    send=microsoft.send,
    integration_missing=microsoft.INTEGRATION_MISSING,
    claims=microsoft.names_a_channel,
)
