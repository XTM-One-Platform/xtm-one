# SPDX-License-Identifier: Apache-2.0

"""A text on one line."""

from __future__ import annotations


def one_line(value: object) -> str:
    return " ".join(str(value or "").split())
