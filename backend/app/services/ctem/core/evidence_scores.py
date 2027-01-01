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


#: #7563: when a score a later sighting no longer states was read, by kind (``{"kev": ISO, "epss": ISO}``).
KEPT_SCORES_KEY = "scores_read_at"


def carry(before: Mapping[str, Any], merged: dict[str, Any], *, read_at: str = "") -> None:
    """#7563: put back in *merged* the KEV flag and the EPSS *before* holds and the new sighting does not state.

    A source that stops giving a score says nothing about it: an unknown never erases a known one. *read_at* is
    when the stored evidence was last seen; the first date a kept score was given stays. In place, pure otherwise.
    """
    dates = before.get(KEPT_SCORES_KEY)
    dates = dates if isinstance(dates, Mapping) else {}
    kept: dict[str, str] = {}
    for name, keys in (("kev", KEV_KEYS), ("epss", EPSS_KEYS)):
        if any(merged.get(key) is not None for key in keys):
            continue
        held = {key: before[key] for key in keys if before.get(key) is not None}
        if not held:
            continue
        merged.update(held)
        if at := str(dates.get(name) or read_at):
            kept[name] = at
    if kept:
        merged[KEPT_SCORES_KEY] = kept
    else:
        merged.pop(KEPT_SCORES_KEY, None)


def known_exploited(evidence: Any) -> bool:
    """Whether *evidence* flags the vulnerability in CISA KEV under any key (a ``"true"`` text read too).

    ``False`` means no flag was found, never that the vulnerability was checked.
    """
    if not isinstance(evidence, Mapping):
        return False
    values = [evidence.get(key) for key in KEV_KEYS]
    return any(v is True or (isinstance(v, str) and v.strip().lower() == "true") for v in values)
