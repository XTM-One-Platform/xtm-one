# SPDX-License-Identifier: Apache-2.0
"""The scoping verdict as a structured record on the case (#4954), on fakes."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_loop as loop
from app.services import ctem_cases as rules
from app.services import ctem_cases_view as view_of

_T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)

_RECORD: dict[str, Any] = {
    "verdict": "Proven affected",
    "relevance": {"score": 72, "bar": 60, "relevant": True},
    "factors": [{"name": "sector", "score": 0.8, "applicable": True, "basis": "finance targeted"}],
    "assets": [{"name": "srv-01", "primary": True, "basis": "runs the product"}],
    "hunts": [{"source": "Defender", "query_summary": "process tree", "window": "30d", "result": "no hit"}],
    "context_fields": ["sector", {"name": "region", "value": "FR"}],
    "refs": {"run_id": "run-1", "task_id": "task-1", "stix_ids": ["report--1"]},
    "summary": "Relevant: 72 against a bar of 60.",
}


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case(**over: Any) -> Any:
    base = {"id": uuid.uuid4(), "sla_provisional": True, "sla_breached_at": None}
    base.update(over)
    return SimpleNamespace(**base)


def _row(kind: str, at: datetime, **over: Any) -> Any:
    base = {"kind": kind, "at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    base.update(over)
    return SimpleNamespace(**base)


def test_the_record_keeps_the_analyst_figures_as_given() -> None:
    record = loop.scoping_record(_RECORD)
    assert record["verdict"] == loop.SCOPING_AFFECTED
    assert record["relevance"] == {"score": 72, "bar": 60, "relevant": True, "override": None}
    assert record["factors"] == [{"name": "sector", "score": 0.8, "applicable": True, "basis": "finance targeted"}]
    assert record["hunts"][0]["result"] == "no hit"
    assert record["context_fields"] == ["sector", {"name": "region", "value": "FR"}]
    assert record["refs"] == {"run_id": "run-1", "task_id": "task-1", "stix_ids": ["report--1"]}
    assert record["source"] == "record"


@pytest.mark.parametrize(
    "bad",
    [
        "affected",
        {"verdict": "maybe"},
        {"verdict": "unproven", "relevance": {"score": "high"}},
        {"verdict": "unproven", "factors": "sector"},
        {"verdict": "unproven", "relevance": {"score": True}},
    ],
)
def test_a_wrong_shape_is_refused(bad: Any) -> None:
    with pytest.raises(rules.CaseRuleError):
        loop.scoping_record(bad)


def test_record_scoping_writes_one_event_and_moves_the_sla() -> None:
    db: Any = _Db()
    case = _case()
    assert loop.record_scoping(db, case, _RECORD, now=_T0) is True
    (event,) = db.added
    assert event.kind == loop.SCOPING_KIND
    assert event.to_value == loop.SCOPING_AFFECTED
    assert json.loads(event.evidence)["relevance"]["score"] == 72
    # The SLA follows the verdict as a Verdict scoping note makes it (#4312).
    assert case.sla_provisional is False


def test_the_same_record_again_is_written_once() -> None:
    db: Any = _Db()
    case = _case()
    loop.record_scoping(db, case, _RECORD, now=_T0)
    history = [_row(loop.SCOPING_KIND, _T0, evidence=db.added[0].evidence)]
    again: Any = _Db()
    assert loop.record_scoping(again, case, _RECORD, history, now=_T0 + timedelta(minutes=1)) is False
    assert again.added == []


def test_the_case_read_serves_the_newest_record_and_counts_the_earlier() -> None:
    old = loop.scoping_record({"verdict": "unproven", "summary": "no read yet"})
    new = loop.scoping_record(_RECORD)
    events = [
        _row(loop.SCOPING_KIND, _T0, evidence=json.dumps(old)),
        _row(loop.SCOPING_KIND, _T0 + timedelta(hours=1), evidence=json.dumps(new)),
        _row("note", _T0 - timedelta(hours=1), reason="Verdict scoping: unproven. Older note."),
    ]
    served = view_of.scoping_of(events)
    assert served is not None
    assert served["verdict"] == loop.SCOPING_AFFECTED
    assert served["relevance"]["bar"] == 60
    assert served["earlier_count"] == 1
    assert served["earlier"][0]["verdict"] == loop.SCOPING_UNPROVEN


def test_an_older_case_reads_its_verdict_note_as_the_record() -> None:
    events = [_row("note", _T0, reason="Verdict scoping: proven not affected. The host is gone.")]
    served = view_of.scoping_of(events)
    assert served is not None
    assert served["verdict"] == loop.SCOPING_NOT_AFFECTED
    assert served["source"] == "note"
    assert served["relevance"] is None
    assert "The host is gone." in served["summary"]


def test_a_newer_verdict_note_holds_over_an_older_record() -> None:
    events = [
        _row(loop.SCOPING_KIND, _T0, evidence=json.dumps(loop.scoping_record(_RECORD))),
        _row("note", _T0 + timedelta(hours=2), reason="Verdict scoping: unproven. Re-scoped."),
    ]
    served = view_of.scoping_of(events)
    assert served is not None
    assert served["verdict"] == loop.SCOPING_UNPROVEN
    assert served["earlier_count"] == 1


def test_a_case_with_no_verdict_has_no_scoping() -> None:
    assert view_of.scoping_of([_row("note", _T0, reason="Just a note.")]) is None


def test_the_scoping_kind_belongs_to_prioritization() -> None:
    from app.services import ctem_case_audit as audit

    assert audit.KIND_PHASE[loop.SCOPING_KIND] == audit.KIND_PHASE["threat_package"]


def test_update_ctem_case_takes_scoping() -> None:
    from pathlib import Path

    source = Path(loop.__file__).parent.joinpath("builtin_tools", "ctem_cases.py").read_text()
    assert "case_loop.record_scoping(db, case, scoping, before, actor=agent_id)" in source
    assert '"scoping": {"type": "object"}' in source
