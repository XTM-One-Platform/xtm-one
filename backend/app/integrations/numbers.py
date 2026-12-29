# SPDX-License-Identifier: Apache-2.0

"""The number of a provider's answer."""

from __future__ import annotations

from typing import Any


def to_int(value: Any, default: int = 0) -> int:
    """Coerce a possibly-None / non-numeric value to ``int``."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
