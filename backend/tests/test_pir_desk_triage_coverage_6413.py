"""A PIR desk hits triage verdict covers only the rows actually reviewed (#6413).

A hunting read answered 164 rows and displayed 50; the desk recorded its ``pir-desk:hits:<rule id>:triage``
signal as "benign: all 164 rows" and opened nothing for the 114 rows it never read. The seeded prompt now
says a verdict covers only the rows reviewed (re-query, or a partial verdict and the rule's hits item),
and ``record_ctem_signal`` refuses a full verdict that the counts contradict.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.agents import opencti_pir_desk as desk
from app.services.ctem.cases import signal_record
from app.services.ctem.signals import signals

RULE = "c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
HITS_KEY = f"pir-desk:hits:{RULE}"
TRIAGE_KEY = f"{HITS_KEY}:triage"
PARTIAL_HITS = {"rule": "BYOVD driver load", "row_count": 164, "rows_reviewed": 50, "rows_not_reviewed": 114}


def test_the_triage_key_names_its_rule_hits_key() -> None:
    assert signals.pir_desk_triage_rule_key(TRIAGE_KEY) == HITS_KEY
    assert signals.pir_desk_triage_rule_key(HITS_KEY) is None
    assert signals.pir_desk_triage_rule_key("pir-desk:hits::triage") is None
    assert signals.pir_desk_triage_rule_key("pir-desk:hunt:x:triage") is None
    assert signals.pir_desk_triage_rule_key(None) is None


def test_a_full_verdict_over_a_partial_hits_signal_is_refused_with_the_counts() -> None:
    why = signals.triage_coverage_refusal({"verdict": "benign: all 164 rows"}, PARTIAL_HITS)
    assert why is not None
    assert "50 of 164 rows reviewed" in why
    assert "114 rows not reviewed" in why
    assert "verdict_scope partial" in why


def test_a_full_verdict_naming_its_own_unreviewed_rows_is_refused() -> None:
    triage = {"verdict": "benign", "rows_total": 164, "rows_reviewed": 50}
    why = signals.triage_coverage_refusal(triage, None)
    assert why is not None and "114 rows not reviewed" in why


def test_a_partial_verdict_records() -> None:
    triage = {"verdict": "benign on the rows reviewed", "verdict_scope": "partial", "rows_not_reviewed": 114}
    assert signals.triage_coverage_refusal(triage, PARTIAL_HITS) is None
    assert signals.triage_coverage_refusal({**triage, "verdict_scope": "Partial"}, PARTIAL_HITS) is None


def test_a_fully_reviewed_result_keeps_today_s_behaviour() -> None:
    full = {"row_count": 12, "rows_reviewed": 12, "rows_not_reviewed": 0}
    assert signals.triage_coverage_refusal({"verdict": "benign: all 12 rows"}, full) is None
    assert signals.triage_coverage_refusal({"verdict": "benign"}, {"hit_count": 3}) is None
    assert signals.triage_coverage_refusal({"verdict": "benign"}, None) is None


def test_a_re_query_that_reviewed_every_row_records_a_full_verdict() -> None:
    triage = {"verdict": "benign: all rows", "rows_total": 164, "rows_reviewed": 164, "rows_not_reviewed": 0}
    assert signals.triage_coverage_refusal(triage, PARTIAL_HITS) is None


def test_counts_written_as_text_are_read() -> None:
    hits = {"row_count": "164", "rows_reviewed": "50"}
    why = signals.triage_coverage_refusal({"verdict": "benign"}, hits)
    assert why is not None and "114 rows not reviewed" in why


class _Result:
    def __init__(self, row: Any) -> None:
        self._row = row

    def first(self) -> Any:
        return self._row


class _Db:
    """Answers the hits lookup alone; anything past the guard is not reached by a refusal."""

    def __init__(self, hits: dict[str, Any] | None) -> None:
        self.hits = hits
        self.calls = 0

    async def execute(self, _statement: Any) -> _Result:
        self.calls += 1
        return _Result((self.hits,) if self.hits is not None else None)


def _triage(evidence: dict[str, Any]) -> signals.SignalInput:
    return signals.SignalInput(
        trigger_path="relevant_threat",
        source_provider="opencti",
        subject_kind="threat",
        subject_ref="f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b",
        lens="inside",
        evidence=evidence,
        dedupe_key=TRIAGE_KEY,
    )


def test_record_ctem_signal_refuses_a_full_triage_against_partial_hits() -> None:
    db = _Db(PARTIAL_HITS)
    with pytest.raises(signals.SignalCoverageRefusedError) as refused:
        asyncio.run(
            signal_record.record_signal(
                db,  # type: ignore[arg-type]
                organization_id=uuid.uuid4(),
                signal=_triage({"verdict": "benign: all 164 rows"}),
                recorded_via="tool",
                recorded_by="agent",
            )
        )
    assert "50 of 164 rows reviewed" in str(refused.value)
    assert isinstance(refused.value, signals.SignalError)
    assert db.calls == 1


def test_the_seeded_prompt_bounds_the_verdict_to_the_rows_reviewed() -> None:
    assert desk._HITS_COVERAGE in desk._HITS
    text = desk._HITS
    assert "A triage verdict covers only the rows you reviewed" in text
    assert "rows_total, rows_reviewed and rows_not_reviewed" in text
    assert "verdict_scope partial" in text
    assert "always write threat_seen too, a JSON boolean and never text: false when no row" in text
    assert f"{desk.HITS_PREFIX} followed by the rule's OpenCTI id, the rows not reviewed as its reason" in text
    assert "Never write all rows" in text
