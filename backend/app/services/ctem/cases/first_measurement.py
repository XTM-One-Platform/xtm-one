# SPDX-License-Identifier: Apache-2.0

"""The case that asks for the first measure of a control."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import control_signals

_FIRST_MEASUREMENT_TITLE = re.compile(
    r"^Measure \d+ assets? of (?P<group>.+) for the first time \(no test evidence yet\)$", re.DOTALL
)


#: The validation kind written when every asset of a first-measurement case was measured (#3202).
FIRST_MEASUREMENT_KIND = "first_measurement"


def is_first_measurement_case(case: Any) -> bool:
    """Whether *case* is a first-measurement case, per asset (before #3202) or rolled up (pure)."""
    if getattr(case, "trigger_path", None) != "control_decay":
        return False
    return str(getattr(case, "title", "") or "").strip().endswith(control_signals.FIRST_MEASUREMENT_TAIL)


async def retitle_first_measurement(db: AsyncSession, case: CtemCase, group: str | None = None) -> None:
    """Count the assets a first-measurement roll-up still waits on in its title (#3202).

    *group* names the group of a case whose title does not carry it yet (a per-asset case
    turned into its group's case); any other case keeps the group its title names, and a
    case that is not a roll-up is left as is. The count is the case's open members.
    A changed title is carried onto the case's open decisions, their title and ask (#4227):
    an answered or finished decision keeps what it asked.
    """
    found = _FIRST_MEASUREMENT_TITLE.match(case.title or "")
    label = group or (found.group("group") if found else None)
    if not label:
        return

    await db.flush()
    count = (
        await db.execute(
            select(func.count())
            .select_from(CtemCaseIssue)
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
        )
    ).scalar_one()
    title = control_signals.first_measurement_title(label, int(count or 0))
    if title != case.title:
        old = case.title or ""
        case.title = title
        from app.services.ctem.cases.decision_titles import refresh_open_decisions

        await refresh_open_decisions(db, case.id, old, title)


def first_measured_asset_ids(signal: CtemSignal) -> list[str]:
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    return [str(i) for i in evidence.get("opencrq_asset_ids") or () if str(i or "").strip()]
