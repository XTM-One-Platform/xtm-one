# SPDX-License-Identifier: Apache-2.0
"""The exposure read of a scoping verdict (#5355), on fakes.

``update_ctem_case`` takes ``exposure_read`` with the ``Verdict scoping:`` note: one ``exposure_read``
event at the note's instant, checked by ``exposure_read_record.exposure_read_record``; the case view serves
it as ``exposure_read``, ``recorded`` false for a verdict written without one. Never read from a note.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import case_facts, exposure_read_record, scoping_verdicts
from app.services.ctem.cases import cases as rules

_T0 = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)

_READ = {
    "sources": [
        {"name": "Endpoint hunt", "read_at": "2026-12-13T08:40:00Z", "window": "30 days", "result": "no hit"},
        {"name": "Asset inventory", "result": "no asset runs the targeted software"},
    ],
    "unreadable": [{"name": "Mail tables", "reason": "not collected by the endpoint product"}],
}


def _row(kind: str, at: datetime, **over: Any) -> Any:
    base = {"kind": kind, "at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    base.update(over)
    return SimpleNamespace(**base)


def _exposure(at: datetime, record: dict[str, Any]) -> Any:
    return _row(
        scoping_verdicts.EXPOSURE_READ_KIND, at, evidence=json.dumps(exposure_read_record.exposure_read_record(record))
    )


def test_the_record_is_checked_and_normalised() -> None:
    record = exposure_read_record.exposure_read_record(_READ)
    assert record["sources"][0] == {
        "name": "Endpoint hunt",
        "read_at": "2026-12-13T08:40:00Z",
        "window": "30 days",
        "result": "no hit",
    }
    assert record["sources"][1] == {
        "name": "Asset inventory",
        "read_at": None,
        "window": None,
        "result": "no asset runs the targeted software",
    }
    assert record["unreadable"] == [{"name": "Mail tables", "reason": "not collected by the endpoint product"}]
    assert (
        exposure_read_record.exposure_read_record({"unreadable": [{"name": "Network devices", "reason": "no source"}]})[
            "sources"
        ]
        == []
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "endpoint hunt",
        {},
        {"sources": [], "unreadable": []},
        {"sources": "Endpoint hunt"},
        {"sources": [{"name": "Endpoint hunt"}]},
        {"sources": [{"result": "no hit"}]},
        {"sources": [{"name": "Endpoint hunt", "result": "no hit", "read_at": "yesterday"}]},
        {"sources": [{"name": 3, "result": "no hit"}]},
        {"sources": [{"name": "x" * 201, "result": "no hit"}]},
        {"sources": [{"name": "Endpoint hunt", "result": "no hit"}] * 21},
        {"unreadable": [{"name": "Mail tables"}]},
        {"unreadable": ["Mail tables"]},
    ],
)
def test_a_wrong_record_is_refused(bad: Any) -> None:
    with pytest.raises(rules.CaseRuleError):
        exposure_read_record.exposure_read_record(bad)


def test_the_view_serves_the_record_of_the_newest_verdict() -> None:
    later = _T0 + timedelta(hours=1)
    newer = {"sources": [{"name": "Endpoint hunt", "window": "7 days", "result": "1 host matches"}]}
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven."),
        _exposure(_T0, _READ),
        _row("note", later, reason="Verdict scoping: proven affected."),
        _exposure(later, newer),
    ]
    served = case_facts.exposure_read_of(events)
    assert served is not None
    assert served["recorded"] is True
    assert served["at"] == later.isoformat()
    assert [s["result"] for s in served["sources"]] == ["1 host matches"]
    assert served["unreadable"] == []


def test_a_verdict_without_a_record_says_not_recorded_never_reads_the_note() -> None:
    """A case scoped before #5355: the panel says what is recorded, nothing parsed from the words."""
    note = "Verdict scoping: unproven. Read Defender 30 days: no hit. Mail tables absent."
    events = [_row("note", _T0, reason=note), _exposure(_T0 - timedelta(hours=1), _READ)]
    assert case_facts.exposure_read_of(events) == {
        "recorded": False,
        "sources": [],
        "unreadable": [],
        "at": _T0.isoformat(),
    }


def test_no_verdict_serves_nothing_and_a_broken_record_reads_not_recorded() -> None:
    assert case_facts.exposure_read_of([_row("note", _T0, reason="Just a note.")]) is None
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven."),
        _row(scoping_verdicts.EXPOSURE_READ_KIND, _T0, evidence="x"),
    ]
    assert case_facts.exposure_read_of(events)["recorded"] is False  # type: ignore[index]


async def test_the_tool_takes_the_record_and_the_store_needs_the_verdict_note() -> None:
    from app.services.builtin_tools import ctem_cases as tool
    from app.services.ctem.cases import cases_store as store

    assert '"exposure_read": {"type": "object"}' in inspect.getsource(tool)
    assert "exposure_read" in inspect.signature(store.update_case).parameters
    with pytest.raises(rules.CaseRuleError, match=r"^exposure_read goes with the note"):
        await store.update_case(
            cast(Any, None), cast(Any, None), actor="a", actor_kind="agent", note="Just a note.", exposure_read=_READ
        )
