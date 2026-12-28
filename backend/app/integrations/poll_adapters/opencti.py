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

"""The OpenCTI events, delivered by the notifier and trigger XTM One creates there."""

from __future__ import annotations

from app.integrations.poll_adapter import PollAdapter

ADAPTER = PollAdapter(label="OpenCTI", provisioner="app.services.opencti_trigger_provisioning")
