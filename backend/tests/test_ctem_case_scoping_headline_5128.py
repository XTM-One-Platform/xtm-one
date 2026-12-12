# SPDX-License-Identifier: Apache-2.0
"""The case header's scoping verdict, read from the newest scoping note (#5128), on fakes.

The structured scoping record of #4954 is gone: a stored ``scoping`` event is ignored, the
``update_ctem_case`` tool no longer takes the argument, and the case API serves only
``{verdict, score, bar, at}`` read from the newest ``Verdict scoping:`` note.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services import ctem_case_loop as loop
from app.services import ctem_cases_view as view_of

_T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)

#: An end-of-scoping event as #4954 stored it: still in the history of an upgraded case.
_OLD_RECORD = {
    "verdict": "proven affected",
    "relevance": {"score": 72, "bar": 60, "relevant": True, "override": None},
    "factors": [{"name": "sector", "score": 80, "applicable": True, "basis": "finance"}],
    "hunts": [{"source": "Defender", "query_summary": "q", "window": "30d", "result": "no hit"}],
    "summary": "Relevant.",
    "source": "record",
}


def _row(kind: str, at: datetime, **over: Any) -> Any:
    base = {"kind": kind, "at": at, "reason": None, "evidence": None, "to_value": None, "from_value": None}
    base.update(over)
    return SimpleNamespace(**base)


def test_headline_reads_verdict_score_and_bar_as_written() -> None:
    note = "Verdict scoping: unproven. UNC4899 targets Technology; score 57, bar 50. No hunt hit."
    assert loop.scoping_headline(note) == {"verdict": "unproven", "score": 57, "bar": 50}


def test_headline_without_figures_keeps_the_verdict_alone() -> None:
    assert loop.scoping_headline("Verdict scoping: proven affected\nDefender: 1 hit on srv-01.") == {
        "verdict": "proven affected",
        "score": None,
        "bar": None,
    }


def test_headline_of_a_note_without_a_verdict_is_none() -> None:
    assert loop.scoping_headline("Just a note, score 40.") is None
    assert view_of.scoping_of([_row("note", _T0, reason="Just a note.")]) is None


def test_the_newest_scoping_note_holds() -> None:
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven. score 40, bar 60."),
        _row("note", _T0 + timedelta(hours=1), reason="Verdict scoping: proven affected. score 72, bar 60."),
    ]
    served = view_of.scoping_of(events)
    assert served is not None
    assert served["verdict"] == "proven affected"
    assert (served["score"], served["bar"]) == (72, 60)
    assert served["at"] == (_T0 + timedelta(hours=1)).isoformat()


def test_a_stored_scoping_event_of_4954_is_ignored_harmlessly() -> None:
    """An upgraded case keeps its old ``scoping`` events: the read ignores them, never crashes."""
    events = [
        _row("scoping", _T0 + timedelta(hours=2), evidence=json.dumps(_OLD_RECORD), to_value="proven affected"),
        _row("scoping", _T0 + timedelta(hours=3), evidence="not json"),
        _row("note", _T0, reason="Verdict scoping: unproven. score 40, bar 60."),
    ]
    served = view_of.scoping_of(events)
    assert served == {"verdict": "unproven", "score": 40, "bar": 60, "at": _T0.isoformat()}
    assert view_of.scoping_of([events[0], events[1]]) is None


def test_the_structured_record_is_gone() -> None:
    for name in ("record_scoping", "scoping_record", "scoping_from_note", "SCOPING_KIND"):
        assert not hasattr(loop, name), name
    from app.services.builtin_tools import ctem_cases as tool

    source = inspect.getsource(tool)
    assert "record_scoping" not in source
    assert '"scoping": {"type": "object"}' not in source


def test_the_indicative_sla_still_follows_the_newest_verdict() -> None:
    """#4312 is untouched: an unproven verdict keeps the SLA provisional and clears a breach."""
    case = SimpleNamespace(sla_provisional=False, sla_breached_at=_T0)
    assert loop.apply_scoping_verdict(case, loop.scoping_verdict("Verdict scoping: unproven")) is True
    assert case.sla_provisional is True
    assert case.sla_breached_at is None
