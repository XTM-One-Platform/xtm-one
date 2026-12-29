"""A manual split inherits the source case's loop context (#3111), without a database.

``ctem_case_split_inherit`` decides what a split carries: every part of one
source case, only the identical parts of several, nothing with inherit=false.
The copied package keeps its approved review, so ``verify_package`` records the
live Grouping page on the new case; copied tickets are found by the ticket sync.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_facts, review_gate
from app.services.ctem.cases import case_split_inherit as split_inherit
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.ticketing import ticketing as ctem_ticketing
from app.services.ctem.validation import threat_package_live as package_live

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
GROUPING = "grouping--0b5b2c2e-6a0f-4a3c-9d36-2f1d0a1c5e11"
PAGE = "https://opencti.example/dashboard/analyses/groupings/" + GROUPING


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case(**kw: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        tickets=kw.get("tickets", []),
        validations=kw.get("validations", []),
        validation_plan=kw.get("validation_plan", False),
    )


def _ev(case: SimpleNamespace, kind: str, minutes: int, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case.id, actor="system", kind=kind, at=NOW - timedelta(minutes=minutes), **kw)


def _loop_history(case: SimpleNamespace, grouping: str = GROUPING) -> list[CtemCaseEvent]:
    return [
        _ev(case, "created", 90, to_value="manual"),
        _ev(case, "threat_package", 60, to_value=grouping, reason="Tomcat package", evidence=None),
        _ev(case, "gate", 40, from_value=split_inherit.REVIEW_GATE, to_value="passed_automatically"),
        _ev(case, "threat_package", 30, to_value=grouping, reason="Tomcat package", evidence=PAGE),
        _ev(case, "scenario", 20, from_value="3/3", to_value="scn-1", reason="Tomcat check", evidence="https://aev/s"),
        _ev(case, "treatment_plan", 15, to_value="plan-1", reason="Patch", evidence="https://crq/p"),
        _ev(case, "risk", 10, evidence='{"stage": "priced", "currency": "EUR", "expected_loss_before": 1000}'),
    ]


TICKET = {
    "integration": "jira",
    "key": "SEC-1",
    "url": "https://jira/SEC-1",
    "status": "open",
    "at": NOW.isoformat(),
    "sync": {"state": "synced"},
}
VALIDATION = {"provider": "openaev", "kind": "simulation", "ref": "sim-1", "result": "failed", "at": NOW.isoformat()}


def _split(sources: list[Any], history: dict[uuid.UUID, list[CtemCaseEvent]]) -> tuple[Any, Any, _Db]:
    db = _Db()
    new = _case()
    report = split_inherit.inherit(db, new, sources, history, actor="agent-1", now=NOW)
    return new, report, db


def test_one_source_case_passes_its_whole_loop_context() -> None:
    source = _case(tickets=[TICKET], validations=[VALIDATION], validation_plan=True)
    history = {source.id: _loop_history(source)}
    new, report, db = _split([source], history)

    assert report.inherited == list(split_inherit.PARTS)
    assert report.not_inherited == []
    events = [r for r in db.added if r.kind != "note"]
    assert all(e.case_id == new.id and e.actor == "agent-1" for e in events)
    assert (case_facts.threat_package_of(events) or {})["url"] == PAGE
    # The approved review comes with the package, before the Grouping page as on the source.
    assert review_gate.review_outcome(events) == review_gate.REVIEW_APPROVED
    assert view_of.package_review(events) == review_gate.REVIEW_APPROVED
    assert [e.kind for e in events][:2] == ["gate", "threat_package"]
    assert (view_of.treatment_plan_of(events) or {})["id"] == "plan-1"
    assert (view_of.risk_of(events) or {})["expected_loss_before"] == 1000
    from app.services.ctem.validation.validation_scenario import scenario_of

    assert (scenario_of(events) or {})["scenario_id"] == "scn-1"
    assert new.tickets == [TICKET] and new.tickets[0] is not TICKET
    assert (ctem_ticketing.managed_ticket(new) or {})["key"] == "SEC-1"
    assert (new.validations, new.validation_plan) == ([VALIDATION], True)
    (note,) = [r for r in db.added if r.kind == "note"]
    assert str(source.id) in note.reason and "threat_package" in note.reason
    assert report.answer() == {
        "inherit": True,
        "from_cases": [str(source.id)],
        "inherited": list(split_inherit.PARTS),
        "not_inherited": [],
    }


def test_the_source_case_is_left_unchanged() -> None:
    source = _case(tickets=[TICKET], validations=[VALIDATION])
    history = {source.id: _loop_history(source)}
    before = [(e.kind, e.case_id, e.to_value) for e in history[source.id]]
    _split([source], history)
    assert [(e.kind, e.case_id, e.to_value) for e in history[source.id]] == before
    assert source.tickets == [TICKET] and source.validations == [VALIDATION]


def test_two_cases_with_different_packages_inherit_only_what_they_share() -> None:
    one, two = _case(tickets=[TICKET]), _case(tickets=[TICKET])
    history = {one.id: _loop_history(one), two.id: _loop_history(two, grouping="grouping--other")}
    _, report, db = _split([one, two], history)

    assert "threat_package" in report.not_inherited
    assert "threat_package" not in report.inherited
    assert {"scenario", "treatment_plan", "risk", "ticket"} <= set(report.inherited)
    events = [r for r in db.added if r.kind != "note"]
    assert case_facts.threat_package_of(events) is None and review_gate.review_outcome(events) is None
    assert report.answer()["not_inherited"] == ["threat_package"]


def test_a_part_one_source_lacks_is_not_inherited() -> None:
    one, two = _case(tickets=[TICKET]), _case()
    new, report, _ = _split([one, two], {one.id: [], two.id: []})
    assert report.not_inherited == ["ticket"] and new.tickets == []


def test_a_source_with_no_context_writes_nothing() -> None:
    source = _case()
    _, report, db = _split([source], {source.id: []})
    assert (report.inherited, report.not_inherited, db.added) == ([], [], [])


def test_inherit_false_answers_it() -> None:
    report = split_inherit.Inheritance(enabled=False)
    assert report.answer() == {"inherit": False, "inherited": [], "not_inherited": []}


async def test_verify_package_records_the_inherited_live_grouping(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _case()
    _, _, db = _split([source], {source.id: _loop_history(source)})
    events = [r for r in db.added if r.kind != "note"]

    async def _live(*_a: Any, **_k: Any) -> package_live.Placement:
        return package_live.Placement(package_live.LIVE, "https://opencti.example")

    monkeypatch.setattr(package_live, "grouping_placement", _live)
    package = {"grouping_id": GROUPING, "url": PAGE}
    assert (
        await package_live.verify_package(cast(Any, None), "u", package, review_gate.review_outcome(events)) == package
    )
    # Without the inherited review (the behaviour before #3111) the same record is refused.
    with pytest.raises(Exception, match="live graph"):
        await package_live.verify_package(cast(Any, None), "u", {"grouping_id": GROUPING}, None)
