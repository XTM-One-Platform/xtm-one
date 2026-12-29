# SPDX-License-Identifier: Apache-2.0

"""The CVSS, EPSS and CISA KEV a signal's evidence holds, under every key a source writes them (#2631, #7278).

The scope gate, the routing facts, the cases and the exposure findings all read them here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The evidence keys of each value, in the order they are read.
CVSS_KEYS: tuple[str, ...] = ("cvss", "cvss_base_score", "cvss_score")
EPSS_KEYS: tuple[str, ...] = ("epss", "epss_score")
KEV_KEYS: tuple[str, ...] = ("kev", "cisa_kev")


def score(evidence: Any, keys: tuple[str, ...]) -> float | None:
    """The first number *evidence* holds under *keys*, ``None`` when none (pure).

    A ``{"score": x}`` object and a number written as text are read; a boolean or NaN is no score.
    """
    if not isinstance(evidence, Mapping):
        return None
    for key in keys:
        value = evidence.get(key)
        if isinstance(value, Mapping):
            value = value.get("score")
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number == number:
            return number
    return None


def known_exploited(evidence: Any) -> bool:
    """Whether *evidence* flags the vulnerability in CISA KEV under any key (a ``"true"`` text read too).

    ``False`` means no flag was found, never that the vulnerability was checked.
    """
    if not isinstance(evidence, Mapping):
        return False
    values = [evidence.get(key) for key in KEV_KEYS]
    return any(v is True or (isinstance(v, str) and v.strip().lower() == "true") for v in values)
