# SPDX-License-Identifier: Apache-2.0

"""The one provider key a deployed detection change is recorded and compared under (#6381).

The ``integration`` of an ``applied_change`` is written by an agent in its own words: ``defender (Microsoft
Defender XDR custom detection rules)`` in one run, ``Microsoft Defender XDR custom detection rules`` in the
next. Compared as written, one deployment read as two on two platforms, and the second was offered for removal.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, cast

_WORD_BREAK = re.compile(r"[^a-z0-9]+")
#: One-word catalog keys that name a vendor or a product class, never one detection platform by themselves.
_GENERIC_KEYS: frozenset[str] = frozenset({"microsoft", "google", "xdr", "x", "flow"})


def _words(text: str) -> tuple[str, ...]:
    return tuple(w for w in _WORD_BREAK.split(text.lower()) if w)


def _catalog() -> Mapping[str, Mapping[str, Any]]:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    return cast("Mapping[str, Mapping[str, Any]]", PROVIDER_CATALOG)


@lru_cache(maxsize=1)
def _catalog_names() -> dict[tuple[str, ...], str]:
    """The words of each catalog key and product name, to the provider key."""
    names: dict[tuple[str, ...], str] = {}
    for key, entry in _catalog().items():
        for text in (key, str(entry.get("name") or "")):
            words = _words(text)
            if words and not (len(words) == 1 and words[0] in _GENERIC_KEYS):
                names.setdefault(words, key)
    return names


def _named(words: tuple[str, ...], size: int, names: dict[tuple[str, ...], str]) -> set[str]:
    return {names[run] for n in range(len(words) - size + 1) if (run := words[n : n + size]) in names}


@lru_cache(maxsize=1024)
def detection_platform(integration: str) -> str:
    """The provider key the free text *integration* names, ``""`` when it names none or several. Pure.

    The longest product name of the catalog it holds wins ("Microsoft Sentinel analytics rules" is
    ``sentinel``), then the vendor forms a signal source is read by ("ms-defender", "mde"), then a single
    word of the catalog. Two platforms named at the same length are ambiguous: unknown, never a guess.
    """
    from app.services.ctem_signal_sources import signal_provider_key

    words = _words(integration)
    names = _catalog_names()
    for size in range(min(len(words), max(map(len, names))), 1, -1):
        found = _named(words, size, names)
        if found:
            return found.pop() if len(found) == 1 else ""
    source = signal_provider_key(integration)
    if source:
        return source
    single = _named(words, 1, names)
    return single.pop() if len(single) == 1 else ""


def platform_name(integration: str) -> str:
    """The product name a card shows for *integration*, the text as written when it names no provider. Pure."""
    entry = _catalog().get(detection_platform(integration)) or {}
    return str(entry.get("name") or integration).strip()


__all__ = ["detection_platform", "platform_name"]
