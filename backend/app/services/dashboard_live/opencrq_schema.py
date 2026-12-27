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

"""What the source editor asks about OpenCRQ (``dashboard_platform_schema``): its metric catalog."""

from __future__ import annotations

from . import LiveError


async def read(client, kind: str, params: dict) -> list[dict]:
    """OpenCRQ widgets are metrics of a closed catalog (``dashboard_platform.opencrq.METRICS``): nothing to ask it."""
    from app.services.dashboard_platform.opencrq import METRICS

    if kind != "entity_types":
        raise LiveError("unsupported")
    return [
        {"value": name, "label": metric.label, "group": metric.shape, "window": metric.window}
        for name, metric in METRICS.items()
    ]
