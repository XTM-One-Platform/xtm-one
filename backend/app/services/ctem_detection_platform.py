# SPDX-License-Identifier: Apache-2.0

"""The one provider key a deployed detection change is recorded and compared under (#6381).

The ``integration`` of an ``applied_change`` is written by an agent in its own words: ``defender (Microsoft
Defender XDR custom detection rules)`` in one run, ``Microsoft Defender XDR custom detection rules`` in the
next. Compared as written, a rule replaced under another spelling still read as deployed.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, cast

_WORD_BREAK = re.compile(r"[^a-z0-9]+")
#: One-word catalog keys that name a class of product or a common word, never one detection platform by themselves.
_GENERIC_KEYS: frozenset[str] = frozenset({"xdr", "x", "flow"})


def _words(text: str) -> tuple[str, ...]:
    return tuple(w for w in _WORD_BREAK.split(text.lower()) if w)


def _catalog() -> Mapping[str, Mapping[str, Any]]:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    return cast("Mapping[str, Mapping[str, Any]]", PROVIDER_CATALOG)


@lru_cache(maxsize=1)
def _catalog_names() -> dict[tuple[str, ...], str]:
    """The words of each catalog key and product name, to the provider key.

    One word that opens the names of two other entries is a vendor of several products, never one platform.
    """
    written = {key: {_words(key), _words(str(entry.get("name") or ""))} - {()} for key, entry in _catalog().items()}
    opened = Counter(word for said in written.values() for word in {words[0] for words in said if len(words) > 1})
    names: dict[tuple[str, ...], str] = {}
    for key, said in written.items():
        for words in sorted(said, key=lambda w: w != _words(key)):
            others = opened[words[0]] - any(len(w) > 1 and w[0] == words[0] for w in said)
            if len(words) > 1 or (words[0] not in _GENERIC_KEYS and others < 2):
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


__all__ = ["detection_platform"]
