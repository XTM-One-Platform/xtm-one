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

"""The closed lists a platform's schema reader answers in (``dashboard_platform_schema``).

Each platform's reader is a module named by its id, ``<id>_schema``, whose
``read(client, kind, params)`` answers one question of the source editor.
"""

from __future__ import annotations

from collections.abc import Iterable

from . import text

MAX_ITEMS = 500
MAX_VALUES = 100


def option(value: object, label: object = None, group: object = None) -> dict | None:
    key = text(value, 200)
    if not key:
        return None
    found = {"value": key, "label": text(label, 200) or key}
    if group:
        found["group"] = text(group, 60)
    return found


def options(items: Iterable[dict | None], limit: int = MAX_ITEMS) -> list[dict]:
    """*items* once each, at most *limit*."""
    seen: set[str] = set()
    out = []
    for item in items:
        if item and item["value"] not in seen:
            seen.add(item["value"])
            out.append(item)
        if len(out) >= limit:
            break
    return out
