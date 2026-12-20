# SPDX-License-Identifier: Apache-2.0

"""Read-only consistency report of CTEM case asset tables (#6338 S4).

:func:`row_contradictions` and :func:`table_contradictions` (pure) check a folded asset table
(``ctem_case_asset_table.fold``) against its own inputs, independently of the rule that built it:
a row whose state contradicts its sources, versions or retest, a row counted affected while its state
says it is not, a head count that is not the rows' count, a closing line that says "every device is
fixed" over an exposed row, and a case resolved while a source still reports the finding open.

:func:`report` runs them over the cases of a live platform, read only (no write, no commit), and
answers the counts with the breakdown per contradiction, so the counts before and after a deploy can
be compared. ``backend/scripts/ctem_consistency_report.py`` prints it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Every contradiction a row can carry, as the report names them.
ROW_CONTRADICTIONS = (
    "unknown_state",
    "no_reason",
    "exposed_without_input",
    "closed_over_open_source",
    "counted_affected_when_not",
    "not_read_beside_version",
    "fix_not_a_version",
)
#: Every contradiction a table (a case) can carry.
TABLE_CONTRADICTIONS = (
    "open_count_mismatch",
    "state_counts_mismatch",
    "closing_says_fixed_over_open",
    "resolved_over_open",
)
#: The states that say the device needs nothing more.
_DONE = frozenset({"fixed", "not_affected", "accepted"})
#: The most cases one report reads by default.
DEFAULT_LIMIT = 500
#: The case ids named per contradiction in a report.
EXAMPLES = 5
#: The remediation kinds of the cases a report reads: the vulnerability cases (a manual CVE case included).
CASE_KINDS = ("patch", "upgrade", "manual")


def _open(sources: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [s for s in sources or () if s.get("state") == "open"]


def _sub_open(row: Mapping[str, Any]) -> bool:
    return any(_open(o.get("sources") or ()) for o in row.get("other_products") or ())


def row_contradictions(row: Mapping[str, Any]) -> list[str]:
    """The contradictions of one asset row between its state and its own inputs (pure)."""
    from app.services import ctem_case_asset_table as table
    from app.services import ctem_fixed_version as fixed_versions

    out: list[str] = []
    state = row.get("state")
    if state not in table.STATES:
        out.append("unknown_state")
    if not row.get("state_reason"):
        out.append("no_reason")
    open_sources = _open(row.get("sources") or ())
    validated = row.get("validated") or {}
    if state == "exposed" and not (
        open_sources
        or _sub_open(row)
        or row.get("version_status") == "below_fixed"
        or validated.get("status") == "below_fixed"
    ):
        out.append("exposed_without_input")
    if state in {"fixed", "not_affected"} and open_sources:
        # A source open after the reading the state rests on contradicts it; an older one was overruled.
        at = str(row.get("state_at") or "")
        if not at or any(str(s.get("last_seen") or "") > at for s in open_sources):
            out.append("closed_over_open_source")
    if state in _DONE and row.get("affected"):
        out.append("counted_affected_when_not")
    if row.get("version_status") == "not_read" and row.get("running_versions"):
        out.append("not_read_beside_version")
    fixed = row.get("fixed_version")
    if fixed and fixed_versions.parse_version(str(fixed)) is None:
        out.append("fix_not_a_version")
    return out


def open_at_source_of(rows: Iterable[Mapping[str, Any]]) -> int:
    """The devices a source still reports open, recounted from the rows (pure): accepted rows apart."""
    return sum(
        1
        for r in rows
        if r.get("state") != "accepted"
        and ((r.get("state") == "exposed" and _open(r.get("sources") or ())) or _sub_open(r))
    )


def table_contradictions(
    answer: Mapping[str, Any], *, case_state: str | None = None
) -> tuple[list[str], dict[str, list[str]]]:
    """``(table codes, row codes per row name)`` of one folded table (pure).

    A table over :data:`ctem_case_asset_table.MAX_ROWS` rows is checked on the rows it answers; its counts
    are then only checked when ``more`` is 0.
    """
    rows = list(answer.get("rows") or [])
    per_row = {str(r.get("name")): codes for r in rows if (codes := row_contradictions(r))}
    out: list[str] = []
    whole = not answer.get("more")
    if whole and int(answer.get("open_at_source") or 0) != open_at_source_of(rows):
        out.append("open_count_mismatch")
    counts = answer.get("state_counts")
    if whole and isinstance(counts, Mapping):
        recount: dict[str, int] = {}
        for r in rows:
            recount[str(r.get("state"))] = recount.get(str(r.get("state")), 0) + 1
        if any(int(counts.get(s) or 0) != recount.get(s, 0) for s in set(counts) | set(recount)):
            out.append("state_counts_mismatch")
    text = str((answer.get("closing") or {}).get("text") or "")
    if text.startswith("Every device is fixed") and any(r.get("state") not in _DONE for r in rows):
        out.append("closing_says_fixed_over_open")
    if case_state == "resolved" and int(answer.get("open_at_source") or 0) > 0:
        out.append("resolved_over_open")
    return out, per_row


def empty_report() -> dict[str, Any]:
    """The report with nothing read (pure): every contradiction at 0."""
    return {
        "cases_read": 0,
        "cases_unread": 0,
        "cases_with_contradictions": 0,
        "rows_read": 0,
        "rows_with_contradictions": 0,
        "by_contradiction": {c: 0 for c in (*TABLE_CONTRADICTIONS, *ROW_CONTRADICTIONS)},
        "resolved_over_open_by_resolution": {},
        "examples": {},
    }


def add_to_report(
    report: dict[str, Any],
    case_id: Any,
    answer: Mapping[str, Any],
    *,
    case_state: str | None,
    resolution_kind: str | None = None,
) -> None:
    """Count one case's table in *report* (pure, in place)."""
    codes, per_row = table_contradictions(answer, case_state=case_state)
    report["cases_read"] += 1
    report["rows_read"] += len(answer.get("rows") or [])
    report["rows_with_contradictions"] += len(per_row)
    found = set(codes)
    for row_codes in per_row.values():
        found.update(row_codes)
        for code in row_codes:
            report["by_contradiction"][code] += 1
    for code in codes:
        report["by_contradiction"][code] += 1
    if "resolved_over_open" in codes:
        kind = str(resolution_kind or "none")
        report["resolved_over_open_by_resolution"][kind] = report["resolved_over_open_by_resolution"].get(kind, 0) + 1
    if found:
        report["cases_with_contradictions"] += 1
        for code in sorted(found):
            named = report["examples"].setdefault(code, [])
            if len(named) < EXAMPLES:
                named.append(str(case_id))


async def report(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None = None,
    limit: int = DEFAULT_LIMIT,
    case_ids: Iterable[uuid.UUID] = (),
) -> dict[str, Any]:
    """The consistency report of the newest *limit* vulnerability cases (read only, never a write).

    Each case is read with ``ctem_case_asset_table.read`` (its signals, their findings, the accepted
    copies); the inventory input is the one the case page builds from the viewer's issues, which a
    report has no viewer for, so a row the inventory alone names is not read here. A case whose read
    fails is counted in ``cases_unread``, never as consistent.
    """
    from app.models.ctem_case import CtemCase
    from app.services import ctem_case_asset_table as table

    query = select(CtemCase).where(CtemCase.demo.is_(False), CtemCase.remediation_kind.in_(CASE_KINDS))
    if organization_id is not None:
        query = query.where(CtemCase.organization_id == organization_id)
    wanted = [c for c in case_ids if c]
    if wanted:
        query = query.where(CtemCase.id.in_(wanted))
    cases = (await db.execute(query.order_by(CtemCase.created_at.desc()).limit(max(1, limit)))).scalars().all()
    out = empty_report()
    for case in cases:
        try:
            answer = (await table.read(db, case, None))["asset_table"]
        except Exception:  # one case never stops the report: it is counted unread
            logger.warning("CTEM consistency report: case %s unread", case.id, exc_info=True)
            out["cases_unread"] += 1
            continue
        if answer.get("findings_unread"):
            out["cases_unread"] += 1
            continue
        add_to_report(out, case.id, answer, case_state=case.state, resolution_kind=case.resolution_kind)
    return out
