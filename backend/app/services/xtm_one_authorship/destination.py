# SPDX-License-Identifier: Apache-2.0

"""What a loop guard needs to know of a destination XTM One writes to (#6761).

Each destination states its own field names in its module of this package; the rule that
reads them is :func:`app.services.xtm_one_authorship.is_xtm_one_authored`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.suite_products import ProductId


def fold(value: Any) -> str:
    """*value* as it is compared: one space between words, case ignored; ``""`` for no text or number."""
    return " ".join(str(value or "").split()).casefold() if isinstance(value, str | int) else ""


def _no_author(_obj: Mapping[str, Any]) -> set[str]:
    return set()


def _never(_obj: Mapping[str, Any]) -> bool:
    return False


def _not_ours(_obj: Mapping[str, Any], _authors: set[str]) -> bool:
    return False


@dataclass(frozen=True, slots=True)
class Destination:
    """The fields of a destination's objects that say who wrote them."""

    id: ProductId
    #: External references: ``source_name`` names the writer.
    references: tuple[str, ...]
    tags: tuple[str, ...]
    origins: tuple[str, ...]
    #: Ids the writer gave the object, prefixed with its name.
    external_ids: tuple[str, ...]
    author_ids: tuple[str, ...]
    #: The author ids its objects hold anywhere else (folded).
    more_authors: Callable[[Mapping[str, Any]], set[str]] = _no_author
    #: What else marks an object as XTM One's own, given its (folded) author ids.
    also_ours: Callable[[Mapping[str, Any], set[str]], bool] = _not_ours
    #: Whether the destination has since proved the object itself: its origin field no longer makes it XTM One's.
    proved_there: Callable[[Mapping[str, Any]], bool] = _never
