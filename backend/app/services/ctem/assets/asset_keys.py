# SPDX-License-Identifier: Apache-2.0

"""The key two spellings of an asset name share."""

from __future__ import annotations


def asset_key(value: object) -> str:
    """A name folded as ``organization_assets.name_key`` stores it (pure).

    The one identity of an asset name: the case's ``assets`` list and its counts
    (``ctem_cases.aggregates``) both fold with it, so they never disagree (#2860).
    """
    return " ".join(str(value or "").split()).casefold()


#: #5928: the characters a loose name match drops: apostrophes (straight and curly), hyphens, spaces.
LOOSE_DROPPED: tuple[str, ...] = (" ", "'", "\u2019", "\u2018", "`", "-", "\u2010", "\u2011")


def loose_key(value: object) -> str:
    """*value* folded as :func:`asset_key`, without apostrophes, hyphens or spaces (pure, #5928).

    ``X\u2019s Laptop`` and ``Xs-Laptop`` are one host written two ways (a free-text display name
    against a hostname): both fold to ``xslaptop``. Used only when the exact name matches nothing.
    """
    folded = asset_key(value)
    for char in LOOSE_DROPPED:
        folded = folded.replace(char, "")
    return folded
