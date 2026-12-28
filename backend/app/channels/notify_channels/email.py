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

"""The ``email`` channel of a notify ask: an Outlook email to one address."""

from __future__ import annotations

from app.channels import microsoft_notify as microsoft
from app.channels.notify_channel import NotifyChannel

ADAPTER = NotifyChannel(
    position=3,
    clean_target=microsoft.clean_email,
    label=lambda spec: f"the email address {spec.get('user') or ''}",
    target_key=microsoft.recipient_key,
    send=microsoft.send,
    integration_missing=microsoft.INTEGRATION_MISSING,
)
