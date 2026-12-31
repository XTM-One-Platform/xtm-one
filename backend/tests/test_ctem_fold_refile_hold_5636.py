"""A device fold is a fact change for the #4312 hold, so the re-file it asks is filed (#5636).

``supersede_after_fold`` (#5572) cancels the survivor's open remediation card and asks the loop to
file one decision naming every member device. An earlier card a person cancelled or answered held
that re-file: ``merge_cases`` keeps the moved events' own times and its ``merge`` event was not a
fact change, so ``set_ctem_case_decision`` refused and the case stayed ``waiting_decision`` with no
card. A ``merge`` event now moves the facts: the re-file passes, the stall sweep no longer counts the
old cancel as waiting on that person, and a decision a person cancels or answers after the fold still
holds until the next fact change.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_fold, risk_facts
from app.services.ctem.cases import case_stall as stall

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
CVE = "CVE-2026-56360"


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=[f"patch:vulnerability/{CVE.lower()}", "device:laptop-a"],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW - timedelta(days=1),
        trigger_path="new_vulnerability",
        risk_scenario_ids=[],
        severity="P1",
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
    )


def _event(case: CtemCase, kind: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind=kind, at=at, **kw)


class _HeldSession:
    """Answers the held-decision read with the newest finished remediation decision."""

    def __init__(self, row: tuple[str, datetime] | None) -> None:
        self.row = row

    async def execute(self, _statement: object) -> SimpleNamespace:
        return SimpleNamespace(first=lambda: self.row)


def _fold_history(case: CtemCase) -> list[CtemCaseEvent]:
    """The survivor's history after a fold: the folded case's events keep their own (old) times."""
    return [
        _event(case, "signal", NOW - timedelta(days=2)),
        _event(case, "issue_added", NOW - timedelta(days=2)),
        # Moved from the folded per-device case by merge_cases: older than the person's cancel.
        _event(case, "signal", NOW - timedelta(days=1, hours=6)),
        # The only new event of the fold.
        _event(case, "merge", NOW, from_value=str(uuid.uuid4()), to_value="device:laptop-b"),
        # supersede_after_fold's note, never a fact change.
        _event(case, "note", NOW),
    ]


@pytest.mark.asyncio
async def test_a_fold_releases_an_earlier_person_cancel_so_the_refile_passes() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    cancelled_at = NOW - timedelta(hours=3)
    db = cast("AsyncSession", _HeldSession(("cancelled", cancelled_at)))
    before_fold = [e for e in _fold_history(case) if e.kind != "merge"]
    # Before the fold the person's cancel holds (#4312).
    held = await risk_facts.held_decision(db, case, key, before_fold)
    assert held is not None and held[:2] == ("cancelled", cancelled_at)
    # The fold adds a member device: the facts changed, the re-file asked by supersede_after_fold passes.
    assert risk_facts.last_fact_change(_fold_history(case)) == NOW
    assert await risk_facts.held_decision(db, case, key, _fold_history(case)) is None


@pytest.mark.asyncio
async def test_an_answer_before_the_fold_does_not_hold_the_refile_either() -> None:
    case = _case()
    db = cast("AsyncSession", _HeldSession(("done", NOW - timedelta(hours=1))))
    assert await risk_facts.held_decision(db, case, f"ctem:remediation:{case.id}", _fold_history(case)) is None


@pytest.mark.asyncio
async def test_a_decision_a_person_cancels_or_answers_after_the_fold_still_holds() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    for status in ("cancelled", "done"):
        after = NOW + timedelta(minutes=30)
        db = cast("AsyncSession", _HeldSession((status, after)))
        held = await risk_facts.held_decision(db, case, key, _fold_history(case))
        assert held is not None and held[:2] == (status, after)
        # Until the next fact change: a later fold, or a new validation result.
        later = [*_fold_history(case), _event(case, "merge", after + timedelta(hours=1))]
        assert await risk_facts.held_decision(db, case, key, later) is None
        validated = [*_fold_history(case), _event(case, "validation", after + timedelta(hours=1))]
        assert await risk_facts.held_decision(db, case, key, validated) is None


def test_the_stall_sweep_reads_a_merge_as_a_fact_change() -> None:
    """The stall SQL reads the same kinds: a cancel older than the fold is no wait on that person."""
    from sqlalchemy import String
    from sqlalchemy import cast as sql_cast
    from sqlalchemy.dialects import postgresql

    clause = stall._cancel_holds(sql_cast(CtemCase.id, String))
    sql = str(
        clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})  # type: ignore[no-untyped-call]
    )
    assert "ctem_case_events.at >= work_items.completed_at" in sql
    assert "'merge'" in sql
    assert stall.REMEDIATION_KEY_PREFIX == case_fold.REMEDIATION_DECISION_PREFIX
