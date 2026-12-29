# SPDX-License-Identifier: Apache-2.0

"""#6869: the due date of a case follows its SLA unless someone chose it, and every reader uses one rule."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.models.ctem_case import CtemCase
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_due, case_merge, case_severity
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_list_query as lq

OPENED = datetime(2026, 11, 30, 11, 16, 3, tzinfo=UTC)
FIRST_SLA = OPENED + timedelta(hours=72)
MOVED = datetime(2026, 12, 21, 15, 36, 15, tzinfo=UTC)
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
CHOSEN = datetime(2027, 2, 1, 9, 0, tzinfo=UTC)


def _case(severity: str = "P2", sla: datetime | None = FIRST_SLA, due: datetime | None = None, **kw: Any) -> CtemCase:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "state": "analyzing",
        "severity": severity,
        "sla_due_at": sla,
        "due_at": due if due is not None else sla,
        "sla_provisional": False,
        "demo": False,
        "created_at": OPENED,
    }
    return CtemCase(**{**values, **kw})


def _issue(cvss: float, *, kev: bool = False) -> SourceIssue:
    return SourceIssue(source="opencti", external_id="v1", name="CVE-1", cve="CVE-1", cvss=cvss, kev=kev)


def _row(case: CtemCase) -> dict[str, Any]:
    """The dates of *case* as the view serves them."""
    due, sla, mark = case_due.due_of(case), case.sla_due_at, case.sla_breached_at
    return {
        "state": case.state,
        "due_at": due.isoformat() if due else None,
        "due_source": case_due.due_source_of(case),
        "sla_due_at": sla.isoformat() if sla else None,
        "sla_breached_at": mark.isoformat() if mark else None,
        "sla_provisional": case.sla_provisional,
    }


def test_a_relaxed_case_takes_its_new_sla_and_can_breach_again() -> None:
    case = _case(sla_breached_at=FIRST_SLA + timedelta(minutes=5))
    assert store._rerank(case, [_issue(2.0)], MOVED)
    new = MOVED + timedelta(days=30)
    assert (case.severity, case.sla_due_at, case.due_at, case.sla_breached_at) == ("P3", new, new, None)
    assert lq.due_flags(_row(case), NOW) == []
    assert not lq.passes_toggle("overdue", _row(case), NOW, None, [])
    assert not case_severity.breached(case, NOW)
    assert case_severity.breached(case, new + timedelta(days=1))


def test_an_escalated_case_is_due_at_its_new_sla_and_flagged_once_past() -> None:
    case = _case("P3", OPENED + timedelta(days=30))
    assert store._rank(case, [_issue(9.8, kev=True)], OPENED)
    assert case.due_at == case.sla_due_at == OPENED + timedelta(hours=24)
    assert lq.due_flags(_row(case), OPENED + timedelta(days=3)) == ["overdue"]


def test_a_chosen_date_stays_and_never_hides_the_breach() -> None:
    case = _case("P3", OPENED + timedelta(days=30), CHOSEN, due_set_by="someone")
    store._rank(case, [_issue(9.8, kev=True)], OPENED)
    assert case.due_at == CHOSEN and case.sla_due_at == OPENED + timedelta(hours=24)
    row = _row(case)
    assert row["due_at"] == CHOSEN.isoformat() and row["due_source"] == "chosen"
    assert lq.due_flags(row, OPENED + timedelta(days=3)) == ["overdue"]


def test_a_chosen_date_before_the_sla_is_overdue_once_past() -> None:
    case = _case("P3", NOW + timedelta(days=9), NOW - timedelta(days=1), due_set_by="someone")
    assert lq.due_flags(_row(case), NOW) == ["overdue"]


def test_a_provisional_sla_is_never_overdue_nor_a_breach() -> None:
    case = _case(sla_provisional=True)
    assert lq.due_flags(_row(case), NOW) == []
    case_due.move_sla(case, FIRST_SLA + timedelta(hours=1))
    assert lq.due_flags(_row(case), NOW) == [] and not case_severity.breached(case, NOW)


def test_the_history_line_names_both_dates_and_never_reads_as_a_chosen_date() -> None:
    case = _case()
    before = case_due.urgency_of(case)
    store._rerank(case, [_issue(2.0)], MOVED)
    line = case_due.moved_event(case, before, MOVED)
    assert line is not None and case.due_at is not None
    assert (line.kind, line.from_value, line.to_value) == ("sla", FIRST_SLA.isoformat(), case.due_at.isoformat())
    assert line.reason == "P2 -> P3"
    assert case_due.moved_event(case, case_due.urgency_of(case), MOVED) is None


def test_a_merge_moves_the_due_date_with_the_sla() -> None:
    p1_sla = NOW + timedelta(hours=5)
    kept, urgent = _case("P3", NOW + timedelta(days=20)), _case("P1", p1_sla, CHOSEN, due_set_by="other")
    note = case_merge._take_priority(kept, [urgent])
    assert kept.due_at == kept.sla_due_at == p1_sla and kept.due_set_by is None
    assert note is not None and p1_sla.isoformat() in note
    mine = _case("P3", NOW + timedelta(days=20), CHOSEN, due_set_by="me")
    case_merge._take_priority(mine, [urgent])
    assert mine.due_at == CHOSEN and mine.sla_due_at == p1_sla


def test_a_survivor_with_no_due_date_takes_a_chosen_one_and_who_chose_it() -> None:
    blank = _case("P2", None)
    case_merge._take_priority(blank, [_case("P2", NOW + timedelta(days=2), CHOSEN, due_set_by="someone")])
    assert (blank.due_at, blank.due_set_by, blank.sla_due_at) == (CHOSEN, "someone", NOW + timedelta(days=2))


def test_a_split_past_its_sla_gets_its_own_and_its_emptied_source_never_gives_the_old_one_back() -> None:
    source = _case("P3", NOW - timedelta(days=5))
    severity, sla, due = store._split_priority([source], ["x"], None, NOW)
    own = NOW + timedelta(hours=case_severity.DEFAULT_SLA_HOURS["P3"])
    assert (severity, sla, due) == ("P3", own, own)
    new = _case("P3", sla, due)
    assert case_merge._take_priority(new, [source], born=NOW) is None
    assert new.sla_due_at == new.due_at == own
    # The source is more urgent than what moved: its severity comes, never its passed date.
    case_merge._take_priority(new, [_case("P1", NOW - timedelta(days=5))], born=NOW)
    assert new.severity == "P1" and new.sla_due_at == NOW + timedelta(hours=24)


def test_a_date_with_no_sla_is_shown_as_it_is() -> None:
    case = SimpleNamespace(due_at=NOW, sla_due_at=None, due_set_by=None)
    assert case_due.due_of(case) == NOW and case_due.due_source_of(case) is None
