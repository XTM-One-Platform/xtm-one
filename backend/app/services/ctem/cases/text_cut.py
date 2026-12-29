# SPDX-License-Identifier: Apache-2.0

"""Cutting a text, or a pass, at a bound."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun


def cut_whole(text: str, limit: int) -> str:
    """*text* within *limit* characters, cut at a whitespace and never inside a token (pure, #5154)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = text[: limit + 1]
    space = max(head.rfind(" "), head.rfind("\n"))
    cut = head[:space] if space > 0 else text[:limit]
    return cut.rstrip(" ,;:-\n")


def part_within(prefix: str, ids: list[str], budget: int) -> str:
    """``prefix: ids`` within *budget*, the ids that fit then "and N more"; empty when nothing fits (pure, #5154)."""
    if not ids:
        return prefix if len(prefix) <= budget else ""
    for shown in range(len(ids), -1, -1):
        more = len(ids) - shown
        listed = ", ".join(ids[:shown])
        tail = f" and {more} more" if more and shown else (f" {more} techniques" if more else "")
        text = f"{prefix}: {listed}{tail}" if shown else f"{prefix}:{tail}"
        if len(text) <= budget:
            return text
    return ""


def mark_cut(run: PassRun | None) -> None:
    """#6914: tell the sweep, when it runs the pass, that the pass stopped at its deadline with work left."""
    if run is not None:
        run.cut = True
