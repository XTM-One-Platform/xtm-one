"""#3589: the case sweep answers the evidence requests a close left open with no item to select the case.

A case the platform closed after #3337 (its items cancelled) and before #3567 (its
evidence requests answered) keeps no open ``ctem:`` item, so
``cancel_orphaned_close_work`` never selects it. ``answer_orphaned_evidence_requests``
selects closed cases by their open requests instead: a request opened at or before the
close is answered as obsolete by the system actor, one opened after it stays open.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy.dialects import postgresql

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import close_cancel, evidence_requests
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from tests.test_ctem_loop_close_cancels_work_3337 import NOW, _case


class _SweepDb:
    """The heal's reads in order: the closed cases selected, then each case's evidence requests."""

    def __init__(self, cases: list[CtemCase], events: list[CtemCaseEvent]) -> None:
        self.cases = list(cases)
        self.events = list(events)
        self.added: list[Any] = []
        self.statements: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        if len(self.statements) == 1:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.cases)))
        events = [e for e in self.events if e.case_id == self.cases[0].id]
        return SimpleNamespace(scalars=lambda: iter(events))


def _request(case: CtemCase, what: str, status: str, at: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="agent", kind="evidence_request", to_value=status, reason=what, at=at)


async def test_a_closed_case_with_no_open_item_gets_its_request_answered() -> None:
    case = _case(state="resolved", state_since=NOW)
    asked = _request(case, "Installed version of openssl", "open", NOW - timedelta(days=1))
    db = _SweepDb([case], [asked])
    assert await store.answer_orphaned_evidence_requests(db, now=NOW) == 1  # type: ignore[arg-type]
    (answer,) = db.added
    assert (answer.actor, answer.kind, answer.to_value) == (SYSTEM_ACTOR, "evidence_request", "answered")
    assert (answer.reason, answer.evidence) == ("Installed version of openssl", close_cancel.OBSOLETE_EVIDENCE_REQUEST)
    assert evidence_requests.open_evidence_requests([asked, answer]) == []


async def test_a_request_opened_after_the_close_stays_open() -> None:
    case = _case(state="resolved", state_since=NOW - timedelta(days=1))
    before = _request(case, "Asked before the close", "open", NOW - timedelta(days=2))
    after = _request(case, "Asked after the close", "open", NOW)
    db = _SweepDb([case], [before, after])
    assert await store.answer_orphaned_evidence_requests(db, now=NOW) == 1  # type: ignore[arg-type]
    assert [e.reason for e in db.added] == ["Asked before the close"]
    assert evidence_requests.open_evidence_requests([before, after, *db.added]) == ["Asked after the close"]


async def test_nothing_selected_writes_nothing() -> None:
    db = _SweepDb([], [])
    assert await store.answer_orphaned_evidence_requests(db, now=NOW) == 0  # type: ignore[arg-type]
    assert db.added == [] and len(db.statements) == 1


def _selection_sql() -> str:
    db = _SweepDb([], [])
    import asyncio

    asyncio.run(store.answer_orphaned_evidence_requests(db, now=NOW, batch=7))  # type: ignore[arg-type]
    (statement,) = db.statements
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_the_selection_is_bounded_by_the_close_and_the_batch() -> None:
    sql = _selection_sql()
    # Closed cases only, a request at or before the close, with no newer event for the same request.
    assert "ctem_cases.state IN" in sql
    assert "<= ctem_cases.state_since" in sql
    assert "NOT (EXISTS" in sql
    assert "!= 'answered'" in sql
    assert "regexp_replace" in sql and "lower(" in sql
    assert sql.rstrip().endswith("LIMIT 7")


def test_only_a_platform_close_selects_the_case() -> None:
    # A person's or an agent's close leaves its requests open (cancel_on_close, dev-docs/ctem-cases.md):
    # the case is selected only when its newest state event is the system actor's close to its state.
    sql = _selection_sql()
    assert "kind = 'state'" in sql
    assert f"actor = '{SYSTEM_ACTOR}'" in sql
    assert "to_value = ctem_cases.state" in sql


def test_the_case_sweep_runs_the_heal() -> None:
    import inspect

    from app.services.ctem.scheduling import background_passes as ctem_background_passes

    assert "answer_orphaned_evidence_requests(db)" in inspect.getsource(ctem_background_passes._case_sweep)
