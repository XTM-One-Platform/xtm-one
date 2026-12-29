# SPDX-License-Identifier: Apache-2.0

"""One spelling of a text, to compare two of them."""

from __future__ import annotations


def fold(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()
