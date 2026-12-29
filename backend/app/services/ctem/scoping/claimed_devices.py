# SPDX-License-Identifier: Apache-2.0

"""The number of devices a title claims."""

from __future__ import annotations

import re

from app.services.inventory import systems

_CLAIM = re.compile(r"\b(?:on|across|for)\s+(\d{1,3}(?:,\d{3})+|\d{1,9})\s+(\S+(?:\s+\S+){0,2})", re.IGNORECASE)


_DEVICE_NOUNS = frozenset(
    {
        "devices",
        "laptops",
        "servers",
        "workstations",
        "computers",
        "hosts",
        "endpoints",
        "machines",
        "repositories",
    }
)


#: A word that ends the reach of the number: the noun after it is not what the number counts.
_BREAKS = frozenset(
    {
        "a",
        "across",
        "affecting",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "via",
        "with",
    }
)


#: The words in ``s`` that qualify a device: the systems it runs and ``wireless``. Any other plural is what the number
#: counts (``30 days``, ``4 CVEs``).
_QUALIFIERS = frozenset((*systems.PLATFORM_WORDS, "wireless"))


def claimed_devices(title: str) -> int:
    """The most devices *title* says it is about, 0 when it gives no such number (pure).

    A number right after ``on``, ``across`` or ``for``, with a device noun within three words: ``on 19 Windows
    laptops`` is 19; ``on Windows 11 laptops`` and ``26 Windows flaws`` are no device count.
    """
    claims = [0]
    for start in re.finditer(r"\b(?:on|across|for)\s", title, re.IGNORECASE):
        found = _CLAIM.match(title, start.start())
        if found is None:
            continue
        for raw in found[2].lower().split():
            word = raw.strip(".,;:()[]\"'")
            if word in _DEVICE_NOUNS:
                claims.append(int(found[1].replace(",", "")))
                break
            if word in _BREAKS or word != raw or (word.endswith("s") and word not in _QUALIFIERS):
                break
    return max(claims)
