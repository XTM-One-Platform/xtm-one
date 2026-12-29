# SPDX-License-Identifier: Apache-2.0

"""The keys two spellings of a product name share."""

from __future__ import annotations

from functools import lru_cache

from app.services.inventory import systems


def folded_key(value: str | None) -> str:
    return _folded(str(value or ""))


@lru_cache(maxsize=65536)
def _folded(text: str) -> str:
    return " ".join(text.split()).casefold()


def product_keys(product_label: str | None) -> tuple[str, ...]:
    """The product keys a case label may stand for: the whole label, then every word suffix of it.

    ``Microsoft Windows`` matches software stored as product ``Microsoft Windows``
    or as vendor ``Microsoft`` and product ``Windows``; ``Node.js Foundation Node.js``
    matches vendor ``Node.js Foundation`` and product ``Node.js`` (#2450): a vendor of
    several words is stripped too. The whole label stays first (the publisher-prefixed
    pattern of :func:`product_filter` reads it), so the read covers every row
    :func:`matches_case` accepts, which still decides. #6694: a name of a system stands for every name of it.
    """
    label = folded_key(product_label)
    if not label:
        return ()
    words = label.split(" ")
    keys = tuple(" ".join(words[start:]) for start in range(len(words)))
    if family := systems.bare(label):
        return tuple(dict.fromkeys((label, *systems.names_of(family))))
    return keys


def os_family_of(product_label: str | None) -> str | None:
    """The ``os_family`` an operating system case's product stands for, else ``None`` (#1430).

    #6302: a CPE-style label (``windows_11``, ``apple_macos``) and a per-release product name of a CVE
    case (``Windows 11 Version 25H2``, ``Windows Server 2025 (Server Core installation)``) name their
    family too (:func:`~app.services.inventory.systems.named`).
    """
    return systems.family_of(product_label)
