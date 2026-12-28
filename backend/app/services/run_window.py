# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The time window and the counts per status of ``list_runs`` (#7073).

Shared by the three listings behind the tool: the caller's runs
(``builtin_tools/agent_builder.py``), a partner task's own runs
(``a2a/partner_runs.py``) and the owner's runs lent to a partner task
(``a2a/partner_owner_reads.py``), so none of them drops a date or counts
differently.

The window is on ``AssignmentRun.created_at``, start included and end excluded;
the counts are the runs created in it by the status they have now.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Select, func, select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

#: The longest part of a refused date the refusal quotes back.
_QUOTED_CAP = 60


def run_status_vocabulary() -> tuple[str, ...]:
    """Canonical run status vocabulary for the run tools.

    Single source of truth: the engine's ``ACTIVE_RUN_STATUSES``, its
    ``QUEUED_RUN_STATUS`` (a delivery waiting for a busy assignment, neither
    active nor terminal, so a filter without it answered a silent zero) and
    ``TERMINAL_RUN_STATUSES`` (includes the reserved "skipped" /
    "cancelled" states), imported lazily because ``assignment_engine``
    imports ``builtin_tools`` at module level. Shared by the ``list_runs``
    status validation, its tool-schema description and its counts so they can
    never drift.
    """
    from app.services.assignment_engine import (
        ACTIVE_RUN_STATUSES,
        QUEUED_RUN_STATUS,
        TERMINAL_RUN_STATUSES,
    )

    return (*ACTIVE_RUN_STATUSES, QUEUED_RUN_STATUS, *TERMINAL_RUN_STATUSES)


@dataclass(frozen=True)
class RunWindow:
    """A window on the creation of runs; without a bound it filters and says nothing."""

    start: datetime | None = None
    end: datetime | None = None
    #: Why runs of this window may be missing, empty when none is.
    note: str = ""

    def clauses(self) -> list[ColumnElement[bool]]:
        """The WHERE clauses of the window: start included, end excluded."""
        from app.models.assignment import AssignmentRun

        bounds = []
        if self.start is not None:
            bounds.append(AssignmentRun.created_at >= self.start)
        if self.end is not None:
            bounds.append(AssignmentRun.created_at < self.end)
        return bounds

    @property
    def label(self) -> str:
        """The window in words, with a leading space, empty without a bound."""
        bounds = []
        if self.start is not None:
            bounds.append(f"from {self.start.isoformat()} (included)")
        if self.end is not None:
            bounds.append(f"to {self.end.isoformat()} (excluded)")
        return f" created {' '.join(bounds)}" if bounds else ""

    @property
    def note_line(self) -> str:
        """``note`` on a line of its own, empty without one."""
        return f"\n{self.note}" if self.note else ""


async def read_run_window(created_from: Any, created_to: Any) -> tuple[RunWindow, str]:
    """``(window, refusal)`` of the two date arguments; the refusal is empty when they are usable."""
    from app.services.platform_insights.scope import InsightRefusedError, parse_instant

    bounds: list[datetime | None] = []
    for label, value in (("created_from", created_from), ("created_to", created_to)):
        try:
            bounds.append(parse_instant(value, label=label))
        except (InsightRefusedError, OverflowError):
            return RunWindow(), (
                f"Invalid {label} {str(value)[:_QUOTED_CAP]!r}. Use an ISO 8601 date or datetime, for example "
                "2026-12-21 or 2026-12-21T09:00:00+01:00 (no time zone means UTC, a bare date means midnight)."
            )
    start, end = bounds
    if start is not None and end is not None and end <= start:
        return RunWindow(), (
            f"created_to ({end.isoformat()}) must be after created_from ({start.isoformat()}): "
            "the start is included and the end is excluded."
        )
    if start is None and end is None:
        return RunWindow(), ""
    return RunWindow(start, end, await _retention_note(start)), ""


async def _retention_note(start: datetime | None) -> str:
    """Says that the retention may have deleted runs of a window opening at *start* (``None``: at the first run)."""
    from app.services.coordination_retention import effective_coordination_retention

    days = (await effective_coordination_retention())["assignment_run_days"]
    if days <= 0 or (start is not None and start >= datetime.now(UTC) - timedelta(days=days)):
        return ""
    return (
        f"Older runs may be missing: finished runs are deleted {days} day(s) after their last activity, "
        "and this window starts before that limit."
    )


async def count_runs_by_status(db: AsyncSession, query: Select[Any]) -> dict[str, int]:
    """The rows of *query* per run status, in one statement: the total is their sum."""
    rows = query.subquery()
    counted = await db.execute(select(rows.c.status, func.count()).group_by(rows.c.status))
    return {status: count for status, count in counted.all()}


def status_counts_line(counts: Mapping[str, int]) -> str:
    """``By status now: completed 3, failed 1.``, the statuses present in the vocabulary's order."""
    known = run_status_vocabulary()
    # A status the vocabulary does not know still shows, so the parts add up to the total.
    order = [*(s for s in known if counts.get(s)), *sorted(s for s in counts if s not in known)]
    return "By status now: " + ", ".join(f"{status} {counts[status]}" for status in order) + "."
