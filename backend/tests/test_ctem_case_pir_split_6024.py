"""#6024: the PIR match of a threat case is served on its read, and a split case keeps its signal's path and a sane due date.

- ``ctem_cases_view.opening_pir_of`` reads the PIR match the case's signals carry (the highest PIR score at
  delivery, its bar the PIR's own minimum, else the policy bar) and ``with_scoping_pir`` names the decisive
  PIR on the OpenCTI id in either form, else from the opening read, never null silently.
- ``ctem_cases_store._split_trigger_path`` takes the moved signals' trigger path, never the column default.
- ``ctem_cases_store._split_priority`` never gives a due date before the split.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_severity
from app.services.ctem.cases import cases_store as store
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 17, 9, 26, tzinfo=UTC)


def _signal(
    pirs: Any, *, label: str = "Operator X", path: str = "relevant_threat", seen: datetime | None = None
) -> Any:
    return SimpleNamespace(
        evidence={"pir": pirs},
        subject_label=label,
        subject_ref="threat-actor--1",
        trigger_path=path,
        first_seen_at=seen,
    )


def test_the_opening_pir_is_the_highest_score_with_the_pir_own_bar() -> None:
    signals = [
        _signal([{"pir_id": "pir--a", "score_at_delivery": 40}]),
        _signal([{"pir_id": "pir--b", "score_at_delivery": 75}], label="APT Y"),
        _signal("not a list"),
    ]
    assert view_of.opening_pir_of(signals, {"pir--b": 75}, 50) == {
        "id": "pir--b",
        "score": 75,
        "bar": 75,
        "entity": "APT Y",
    }
    # A PIR with no minimum of its own takes the policy bar.
    assert view_of.opening_pir_of(signals[:1], {}, 50)["bar"] == 50


def test_no_pir_read_gives_no_opening_pir() -> None:
    assert view_of.opening_pir_of([_signal([]), _signal([{"pir_id": "", "score_at_delivery": 9}])], {}, 50) is None
    assert view_of.opening_pir_of([_signal([{"pir_id": "pir--a", "score_at_delivery": True}])], {}, 50) is None


class _Db:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        row = self.row

        class _Result:
            def scalars(self) -> Any:
                return self

            def first(self) -> Any:
                return row

        return _Result()


@pytest.mark.asyncio
async def test_the_decisive_pir_is_matched_in_either_id_form() -> None:
    pir = SimpleNamespace(pir_id="1b2c", name="Ransomware", question="Q", owner="CTI", review_cadence="monthly")
    db = _Db(pir)
    body: dict[str, Any] = {"scoping": {"relevance": {"pir_id": "pir--1b2c", "pir": None}}}
    await view_of.with_scoping_pir(db, body)
    assert body["scoping"]["relevance"]["pir"]["name"] == "Ransomware"
    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "'1b2c'" in compiled and "'pir--1b2c'" in compiled


@pytest.mark.asyncio
async def test_an_unstored_decisive_pir_takes_the_opening_name_never_null() -> None:
    body: dict[str, Any] = {
        "scoping": {"relevance": {"pir_id": "pir--9", "pir": None}},
        "opening_pir": {"id": "9", "name": "Espionage", "score": 75, "bar": 75, "entity": None},
    }
    await view_of.with_scoping_pir(_Db(None), body)
    assert body["scoping"]["relevance"]["pir"] == {"id": "pir--9", "name": "Espionage", "missing": []}
    other: dict[str, Any] = {
        "scoping": {"relevance": {"pir_id": "pir--9", "pir": None}},
        "opening_pir": {"id": "pir--other", "name": "Other", "score": 75, "bar": 75, "entity": None},
    }
    await view_of.with_scoping_pir(_Db(None), other)
    assert other["scoping"]["relevance"]["pir"] is None


def test_a_split_case_takes_the_moved_signal_path() -> None:
    origin = SimpleNamespace(trigger_path="new_vulnerability")
    moved = [_signal([], path="relevant_threat", seen=NOW)]
    assert store._split_trigger_path(moved, [origin]) == "relevant_threat"
    # The earliest moved signal names it.
    two = [
        _signal([], path="credential_leak", seen=NOW),
        _signal([], path="relevant_threat", seen=NOW - timedelta(days=1)),
    ]
    assert store._split_trigger_path(two, [origin]) == "relevant_threat"
    # No moved signal: the path the origins agree on, else the reader path.
    assert store._split_trigger_path([], [SimpleNamespace(trigger_path="control_decay")]) == "control_decay"
    disagree = [SimpleNamespace(trigger_path="control_decay"), SimpleNamespace(trigger_path="relevant_threat")]
    assert store._split_trigger_path([], disagree) == "new_vulnerability"


def _origin(due: datetime | None, sla: datetime | None, severity: str = "P3") -> Any:
    return SimpleNamespace(severity=severity, due_at=due, sla_due_at=sla)


def test_a_split_never_inherits_a_due_date_before_its_creation() -> None:
    sla = NOW + timedelta(days=30)
    _sev, got_sla, due = store._split_priority([_origin(NOW - timedelta(hours=5), sla)], ["x"], None, NOW)
    assert got_sla == sla and due == sla and due >= NOW


def test_a_split_keeps_a_future_origin_due_date() -> None:
    future = NOW + timedelta(days=2)
    _sev, _sla, due = store._split_priority([_origin(future, NOW + timedelta(days=30))], ["x"], None, NOW)
    assert due == future


def test_a_split_whose_origin_sla_is_past_takes_its_own_sla() -> None:
    _sev, _sla, due = store._split_priority(
        [_origin(NOW - timedelta(days=2), NOW - timedelta(days=1))], ["x"], None, NOW
    )
    assert due == NOW + timedelta(hours=case_severity.DEFAULT_SLA_HOURS["P3"])
