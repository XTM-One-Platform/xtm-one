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

import pytest

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import relevance_record, scoping_verdicts
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.scoping import case_relevance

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


def _relevance(at: datetime, **figures: Any) -> Any:
    return _row(case_relevance.RELEVANCE_KIND, at, evidence=json.dumps(relevance_record.relevance_record(figures)))


def _headline(served: dict[str, Any] | None) -> dict[str, Any] | None:
    """The header figures of a served scoping, without the relevance panel (#5355, its own tests)."""
    return None if served is None else {k: v for k, v in served.items() if k != "relevance"}


def test_headline_reads_the_figures_from_the_relevance_record_never_the_note() -> None:
    """#5329: the note's wording is the log; its numbers are never read."""
    note = "Verdict scoping: unproven. UNC4899 targets Technology; score 57, bar 50. No hunt hit."
    assert scoping_verdicts.scoping_headline(note) == {"verdict": "unproven", "score": None, "bar": None}
    assert scoping_verdicts.scoping_headline(note, {"score": 44, "bar": 50}) == {
        "verdict": "unproven",
        "score": 44,
        "bar": 50,
    }


def test_headline_without_figures_keeps_the_verdict_alone() -> None:
    assert scoping_verdicts.scoping_headline("Verdict scoping: proven affected\nDefender: 1 hit on srv-01.") == {
        "verdict": "proven affected",
        "score": None,
        "bar": None,
    }


def test_headline_of_a_note_without_a_verdict_is_none() -> None:
    assert scoping_verdicts.scoping_headline("Just a note, score 40.") is None
    assert view_of.scoping_of([_row("note", _T0, reason="Just a note.")]) is None


def test_the_newest_scoping_note_holds_with_its_own_record() -> None:
    later = _T0 + timedelta(hours=1)
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven. score 40, bar 60."),
        _relevance(_T0, score=40, bar=60),
        _row("note", later, reason="Verdict scoping: proven affected."),
        _relevance(later, score=72, bar=60, relevant=True),
    ]
    served = view_of.scoping_of(events)
    assert _headline(served) == {"verdict": "proven affected", "score": 72, "bar": 60, "at": later.isoformat()}


def test_an_older_record_never_dresses_a_newer_verdict() -> None:
    later = _T0 + timedelta(hours=1)
    events = [
        _row("note", _T0, reason="Verdict scoping: unproven."),
        _relevance(_T0, score=40, bar=60),
        _row("note", later, reason="Verdict scoping: proven affected. The threat scores 44 against a bar of 50."),
    ]
    served = view_of.scoping_of(events)
    assert _headline(served) == {
        "verdict": "proven affected",
        "score": None,
        "bar": None,
        "at": later.isoformat(),
    }
    assert served is not None and served["relevance"] is None


def test_the_pir_figures_never_reach_the_header() -> None:
    """#5329 shape 3: a PIR score 13 (bar 75) named before the relevance score 46 (bar 50)."""
    note = "Verdict scoping: unproven. PIR score 13 (bar 75); relevance score 46, bar 50."
    events = [_row("note", _T0, reason=note), _relevance(_T0, score=46, bar=50, pir_score=13, pir_bar=75)]
    assert _headline(view_of.scoping_of(events)) == {
        "verdict": "unproven",
        "score": 46,
        "bar": 50,
        "at": _T0.isoformat(),
    }


def test_a_stored_scoping_event_of_4954_is_ignored_harmlessly() -> None:
    """An upgraded case keeps its old ``scoping`` events: the read ignores them, never crashes."""
    events = [
        _row("scoping", _T0 + timedelta(hours=2), evidence=json.dumps(_OLD_RECORD), to_value="proven affected"),
        _row("scoping", _T0 + timedelta(hours=3), evidence="not json"),
        _row("note", _T0, reason="Verdict scoping: unproven."),
        _row(case_relevance.RELEVANCE_KIND, _T0, evidence="not json"),
    ]
    served = view_of.scoping_of(events)
    assert _headline(served) == {"verdict": "unproven", "score": None, "bar": None, "at": _T0.isoformat()}
    assert served is not None and served["relevance"] is None
    assert view_of.scoping_of([events[0], events[1]]) is None


def test_the_relevance_record_is_checked() -> None:
    assert relevance_record.relevance_record({"score": 44.0, "bar": 50, "relevant": False}) == {
        "score": 44,
        "bar": 50,
        "relevant": False,
        "pir_score": None,
        "pir_bar": None,
    }
    for bad in (
        None,
        {"score": 44},
        {"bar": 50},
        {"score": "44", "bar": 50},
        {"score": 140, "bar": 50},
        {"score": True, "bar": 50},
        {"score": 44, "bar": 50, "relevant": "no"},
    ):
        with pytest.raises(rules.CaseRuleError):
            relevance_record.relevance_record(bad)


def test_no_note_parser_is_left() -> None:
    """Release 1212 no legacy: the runtime reads no figure from a note's words."""
    for name in ("_NOTE_SCORE", "_NOTE_BAR", "_note_number"):
        assert not hasattr(scoping_verdicts, name) and not hasattr(relevance_record, name), name


def test_the_structured_record_is_gone() -> None:
    for name in ("record_scoping", "scoping_record", "scoping_from_note", "SCOPING_KIND"):
        assert not hasattr(scoping_verdicts, name) and not hasattr(relevance_record, name), name
    from app.services.builtin_tools import ctem_cases as tool

    source = inspect.getsource(tool)
    assert "record_scoping" not in source
    assert '"scoping": {"type": "object"}' not in source


def test_the_indicative_sla_still_follows_the_newest_verdict() -> None:
    """#4312 is untouched: an unproven verdict keeps the SLA provisional and clears a breach."""
    case = SimpleNamespace(sla_provisional=False, sla_breached_at=_T0)
    assert (
        scoping_verdicts.apply_scoping_verdict(case, scoping_verdicts.scoping_verdict("Verdict scoping: unproven"))
        is True
    )
    assert case.sla_provisional is True
    assert case.sla_breached_at is None
