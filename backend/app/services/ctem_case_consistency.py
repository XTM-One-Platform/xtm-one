# SPDX-License-Identifier: Apache-2.0

"""Read-only consistency report of CTEM case asset tables (#6338 S4).

:func:`row_contradictions` and :func:`table_contradictions` (pure) check a folded asset table
(``ctem_case_asset_table.fold``) against its own inputs, independently of the rule that built it:
a row whose state contradicts its sources, versions or retest, a row that rests on a check a newer reading
contradicts (#6749), a row counted affected while its state says it is not, a head count that is not the rows'
count, a closing line that says "every device is fixed" over an exposed row, and a case resolved while a source
still reports the finding open. #6581: on a
case its checks close (an exposed port, a control to restore), a row that contradicts the newest check that
speaks for its asset (:func:`contradicts_check`), or still to check while the case closed its every issue
(:func:`to_check_over_closed`, #7240). #6839: a patch or upgrade case resolved as fixed whose own device
reads exposed with no newer evidence (:func:`fixed_over_exposed`).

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

from app.models.ctem_case import REMEDIATION_KINDS
from app.services.ctem_case_check_evidence import CHECK_KINDS

logger = logging.getLogger(__name__)

#: Every contradiction a row can carry, as the report names them.
ROW_CONTRADICTIONS = (
    "unknown_state",
    "no_reason",
    "exposed_without_input",
    "closed_over_open_source",
    "fixed_over_unproven",
    "old_reading_without_input",
    "counted_affected_when_not",
    "not_read_beside_version",
    "fix_not_a_version",
    "contradicts_check",
    "rests_on_old_check",
    "closed_over_open_issue",
    "to_check_over_closed",
)
#: Every contradiction a table (a case) can carry.
TABLE_CONTRADICTIONS = (
    "open_count_mismatch",
    "state_counts_mismatch",
    "closing_says_fixed_over_open",
    "resolved_over_open",
    "fixed_over_exposed",
)
#: The states that say the device needs nothing more.
_DONE = frozenset({"fixed", "closed", "not_exposed", "not_affected", "accepted"})
#: #6581: the state a row whose state rests on its check must show, per what that check says.
_STATE_OF_CHECK = {
    "failed": "exposed",
    "passed": "fixed",
    "not_exposed": "not_exposed",
    "mitigated": "mitigated",
    "unnamed": "to_check",
    "test_failed": "to_check",
}
#: The most cases one report reads by default.
DEFAULT_LIMIT = 500
#: The case ids named per contradiction in a report.
EXAMPLES = 5
#: The remediation kinds a version closes: their rows come from the findings the case's signals name.
VERSION_KINDS = ("patch", "upgrade")
#: The remediation kinds of the cases a report reads: every one since #6581, the cases their checks close included.
CASE_KINDS = REMEDIATION_KINDS


def _open(sources: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [s for s in sources or () if s.get("state") == "open"]


def _sub_open(row: Mapping[str, Any]) -> bool:
    return any(_open(o.get("sources") or ()) for o in row.get("other_products") or ())


def rests_on_old_check(row: Mapping[str, Any]) -> bool:
    """Whether the state of *row* rests on a check that a newer reading of the same product contradicts (pure, #6749).

    Read from the dates and versions the row shows, in both directions: ``exposed`` on a check below the fix alone,
    ``fixed`` on one at the fix. A device last seen before its check contradicts nothing: it sent no newer reading.
    """
    from app.services import ctem_version_verdict as verdicts
    from app.services.ctem_case_asset_table import _device_build

    check, state = row.get("validated") or {}, row.get("state")
    said, at = check.get("status"), str(check.get("at") or "")
    if (state, said) not in {("exposed", "below_fixed"), ("fixed", "fixed")} or not at:
        return False
    if str(row.get("state_at") or "") != at or not str(row.get("reading_at") or "") > at:
        return False
    if row.get("last_seen") and str(row["last_seen"]) < at:
        return False
    labels = [str(v) for v in row.get("running_versions") or ()]
    build = _device_build(check.get("version"), check.get("product"))
    if build:
        lines = {line for v in labels if (line := verdicts.build_line(v))}
        if not lines:
            return False
        elsewhere = verdicts.build_line(build) not in lines
    else:
        product = " ".join(str(check.get("product") or "").replace("_", " ").split()).casefold()
        if not any(product in v.casefold() for v in labels):
            return False
        elsewhere = False
    read = row.get("version_status")
    return (read in {"below_fixed", "fixed"} and read != said) or (read == "not_comparable" and elsewhere)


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
        # #6581: a failed check of the case is an input of its own.
        or (row.get("check") or {}).get("result") == "failed"
    ):
        out.append("exposed_without_input")
    if state == "closed" and (open_sources or row.get("open_issue_count")):
        # #7240: a device is closed on the case only with none of its issues open and no source reporting it.
        out.append("closed_over_open_issue")
    if state in {"fixed", "not_affected"} and open_sources:
        # A source open after the reading the state rests on contradicts it; an older one was overruled.
        at = str(row.get("state_at") or "")
        if not at or any(str(s.get("last_seen") or "") > at for s in open_sources):
            out.append("closed_over_open_source")
    held = [s for s in row.get("sources") or () if s.get("state") == "not_proven"]
    if state in {"fixed", "not_affected"} and held:
        # #6632: only a reading after the source's last listing proves a fix of a finding it stopped listing.
        at = str(row.get("state_at") or "")
        if not at or any(str(s.get("last_seen") or "") > at for s in held):
            out.append("fixed_over_unproven")
    if state == "old_reading" and (
        # #6723: it rests on a dated reading below the fix, and a finding still open at a source wins over it.
        not row.get("old_reading") or row.get("version_status") != "below_fixed" or open_sources or _sub_open(row)
    ):
        out.append("old_reading_without_input")
    if rests_on_old_check(row):
        out.append("rests_on_old_check")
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


def contradicts_check(row: Mapping[str, Any], check: Mapping[str, Any] | None) -> bool:
    """Whether *row* contradicts *check*, the newest check of the case that speaks for its asset (pure, #6581).

    A risk accepted, an open source, a finding not proven fixed (#6632), another product still open or a version
    read has its own rule and is left to it, except that a proven exposure is never shown as anything but exposed
    by a row nothing else speaks for. A row no check settles never reads exposed, mitigated or cleared on its own.
    #7240: a device closed on the case is contradicted by a check that is not older than the close.
    """
    from app.services import ctem_case_check_evidence as evidence

    state = row.get("state")
    if state == "closed":
        return bool(check) and not evidence.is_before((check or {}).get("at"), row.get("state_at"))
    version_told = row.get("version_status") in {"below_fixed", "fixed", "not_affected"}
    if (
        state in {"accepted", "not_proven"}
        or _open(row.get("sources") or ())
        or _sub_open(row)
        or version_told
        or (row.get("validated") or {}).get("status")
    ):
        return False
    if check:
        return state != _STATE_OF_CHECK[check["result"]]
    return state in {"exposed", "mitigated", "not_exposed"} or (state == "fixed" and not row.get("sources"))


def _still_cleared(row: Mapping[str, Any], check: Mapping[str, Any] | None) -> bool:
    """Whether *check*, read again from the case, gives *row* its state with no newer reading below the fix (pure, #6839)."""
    if not check or row.get("state") != _STATE_OF_CHECK[check["result"]]:
        return False
    at, seen = str(check["at"] or ""), row.get("last_seen")
    newer = row.get("version_status") == "below_fixed" and str(row.get("reading_at") or "") > at
    # A device last seen before its check sent no newer reading: the date is the one of the inventory's sync.
    return not newer or bool(seen and str(seen) < at)


def fixed_over_exposed(answer: Mapping[str, Any], validations: Any) -> bool:
    """Whether a device of a case resolved as fixed reads exposed on evidence no newer than its last pass (pure, #6839).

    A finding still open at a source is ``resolved_over_open``. An exposure with no date is not said older.
    """
    from app.services import ctem_case_asset_table as table
    from app.services import ctem_case_check_evidence as evidence
    from app.services.ctem.core.check_results import passing

    entries = [dict(v) for v in validations or () if isinstance(v, Mapping)]
    fixed_at: Any = None
    for at in (evidence.own_date(v) for v in entries if passing(v) and not v.get("mitigation_only")):
        fixed_at = at if fixed_at is None or evidence.is_before(fixed_at, at) else fixed_at
    if fixed_at is None:
        return False
    # A row that rests on a version a check read is dated by its recording: the observation is what orders it.
    observed = {str(v.get("at")): evidence.own_date(v) for v in entries}
    return any(
        r.get("state") == "exposed"
        and table.on_case(r)
        and r.get("state_at")
        and not _open(r.get("sources") or ())
        and not _sub_open(r)
        and not evidence.is_before(fixed_at, observed.get(str(r["state_at"]), r["state_at"]))
        for r in answer.get("rows") or []
    )


def _check_contradictions(answer: Mapping[str, Any], validations: Any, kind: str | None) -> set[int]:
    """The positions of the rows of *answer* that contradict the case's *validations* (pure, #6581).

    The checks are read again from the case, never from the ``check`` the row carries.
    """
    from app.services import ctem_case_check_evidence as evidence

    rows = list(answer.get("rows") or [])
    total = evidence.assets_of_table(answer)
    names = {evidence.name_key(n) for r in rows for n in (r.get("name"), *(r.get("aliases") or ()))}
    if not (answer.get("led_by_checks") or kind in CHECK_KINDS):
        # #6839: a patch or upgrade case rests a row on a check only when that check read no version on it.
        return {
            i
            for i, r in enumerate(rows)
            if r.get("by_check")
            and not _still_cleared(r, evidence.clearing_check(validations, r, total=total, case_names=names))
        }
    return {
        i
        for i, r in enumerate(rows)
        if contradicts_check(r, evidence.check_of(validations, r, kind=kind, total=total, case_names=names))
    }


def to_check_over_closed(answer: Mapping[str, Any], row: Mapping[str, Any], case_state: str | None) -> bool:
    """Whether *row* asks for a check while every issue of its open case on it is closed (pure, #7240).

    A newer check that settles nothing asks for one all the same. Hidden issues prove nothing.
    """
    from app.services.ctem_case_asset_table import works_devices

    return bool(
        answer.get("led_by_checks")
        and not answer.get("issues_hidden")
        and works_devices(case_state)
        and row.get("state") == "to_check"
        and not row.get("by_check")
        and row.get("issue_count")
        and not row.get("open_issue_count")
    )


def table_contradictions(
    answer: Mapping[str, Any],
    *,
    case_state: str | None = None,
    resolution_kind: str | None = None,
    validations: Any = None,
    remediation_kind: str | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """``(table codes, row codes per row name)`` of one folded table (pure).

    A table over :data:`ctem_case_asset_table.MAX_ROWS` rows is checked on the rows it answers; its counts
    are then only checked when ``more`` is 0. *validations* and *remediation_kind* (the case's, #6581) add
    the rows that contradict the case's own checks.
    """
    from app.services import ctem_case_asset_table as table

    rows = list(answer.get("rows") or [])
    against = _check_contradictions(answer, validations, remediation_kind)
    per_row = {
        str(r.get("name")): codes
        for i, r in enumerate(rows)
        if (
            codes := [
                *row_contradictions(r),
                *(["contradicts_check"] if i in against else []),
                *(["to_check_over_closed"] if to_check_over_closed(answer, r, case_state) else []),
            ]
        )
    }
    out: list[str] = []
    whole = not answer.get("more") and not (answer.get("added") or {}).get("more")
    if whole and int(answer.get("open_at_source") or 0) != open_at_source_of(rows):
        out.append("open_count_mismatch")
    counts = answer.get("state_counts")
    if whole and isinstance(counts, Mapping):
        recount: dict[str, int] = {}
        # #6724: the counts are about the devices of the case, the others are counted in ``added``.
        for r in filter(table.on_case, rows):
            recount[str(r.get("state"))] = recount.get(str(r.get("state")), 0) + 1
        if any(int(counts.get(s) or 0) != recount.get(s, 0) for s in set(counts) | set(recount)):
            out.append("state_counts_mismatch")
    text = str((answer.get("closing") or {}).get("text") or "")
    # #6723: "every other device" leaves out the devices no source can read again, and those alone.
    aside = text.startswith("Every other device is fixed")
    # #6724: "every device of the case" says nothing of the devices listed beside it.
    of_case = text.startswith("Every device of the case is fixed")
    left = [
        r
        for r in rows
        if r.get("state") not in _DONE
        and not (of_case and not table.on_case(r))
        and not (
            aside and r.get("state") == "old_reading" and not (r.get("old_reading") or {}).get("holds_close", True)
        )
    ]
    if (aside or of_case or text.startswith("Every device is fixed")) and left:
        out.append("closing_says_fixed_over_open")
    if case_state == "resolved" and int(answer.get("open_at_source") or 0) > 0:
        out.append("resolved_over_open")
    if (
        case_state == "resolved"
        and resolution_kind == "fixed"
        and remediation_kind in VERSION_KINDS
        and fixed_over_exposed(answer, validations)
    ):
        out.append("fixed_over_exposed")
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
    validations: Any = None,
    remediation_kind: str | None = None,
) -> None:
    """Count one case's table in *report* (pure, in place)."""
    codes, per_row = table_contradictions(
        answer,
        case_state=case_state,
        resolution_kind=resolution_kind,
        validations=validations,
        remediation_kind=remediation_kind,
    )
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


async def _assets_of(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The assets of a case, with no viewer (#6581): the ones its signals name.

    A case its checks close holds no finding, so its table read with no inventory input has no row and the report
    would check nothing. #6839: the same is true of a patch or upgrade case whose devices have no finding attached,
    but each read costs several inventory statements: only the ones resolved as fixed, whose devices must agree,
    are read; any other answers ``None`` and its rows come from its findings, as before.
    """
    if case.remediation_kind in VERSION_KINDS and (case.state, case.resolution_kind) != ("resolved", "fixed"):
        return None
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_asset_table as table
    from app.services import ctem_case_assets as case_assets
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.ctem_case_signal_devices import signal_names

    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    named = await signal_names(db, case.organization_id, signals)
    member = select(CtemCaseIssue.external_id).where(
        CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE, CtemCaseIssue.open.is_(False)
    )
    closed = set((await db.execute(member)).scalars().all())
    issues = [{**issue, "source": SIGNAL_SOURCE} for issue in named.issues(closed)]
    # #7276: the hosts its pending evidence requests ask about, as the case read gives them to the page's table.
    asked = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "evidence_request")
    events = (await db.execute(asked)).scalars().all()
    rendered = {
        "issues": issues,
        "assets": case_assets.merged_assets(
            issues, case_assets.attached_assets(case.validations), case_assets.decision_hosts(events)
        ),
        "more_assets_asked": case_assets.more_decision_hosts(events),
    }
    return await table.affected_for_case(db, case, rendered)


async def report(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None = None,
    limit: int = DEFAULT_LIMIT,
    case_ids: Iterable[uuid.UUID] = (),
) -> dict[str, Any]:
    """The consistency report of the newest *limit* cases of :data:`CASE_KINDS` (read only, never a write).

    Each case is read with ``ctem_case_asset_table.read`` (its signals, their findings, the accepted
    copies); the inventory input is the one the case page builds from the viewer's issues, which a
    report has no viewer for, so a row the inventory alone names is not read here on a patch or upgrade
    case, unless it is resolved as fixed (#6839); that one and any other case are read with the assets their
    signals name (:func:`_assets_of`). A case whose read fails is counted in ``cases_unread``, never as consistent.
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
            answer = (await table.read(db, case, await _assets_of(db, case)))["asset_table"]
        except Exception:  # one case never stops the report: it is counted unread
            logger.warning("CTEM consistency report: case %s unread", case.id, exc_info=True)
            out["cases_unread"] += 1
            continue
        if answer.get("findings_unread"):
            out["cases_unread"] += 1
            continue
        add_to_report(
            out,
            case.id,
            answer,
            case_state=case.state,
            resolution_kind=case.resolution_kind,
            validations=case.validations,
            remediation_kind=case.remediation_kind,
        )
    return out
