# SPDX-License-Identifier: Apache-2.0

"""#6580 on PostgreSQL: a close held because hunt triages joined applies when the hunts found nothing of the threat.

A triage names no advisory, package, asset, file or branch, so each of those read as a change and the person was
always asked again. Only a triage that says so in its structured evidence is taken as clean.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import decision_recheck
from app.services.ctem.decisions import held_close as held
from app.services.ctem.signals import signals
from tests.test_ctem_held_close_6580_postgres import CLOSE, _signal, published
from tests.test_ctem_held_close_applied_6580_postgres import FIRST_SCORE, JOINED, Held, _outdated

__all__ = ["published"]  # the fixture that keeps every case event in the test

pytestmark = pytest.mark.integration

THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
HITS = "pir-desk:hits:c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
NOT_CLEARED = "a hunt result that does not clear the threat"
CLEAN: dict[str, Any] = {
    "rule": "r",
    "verdict": "benign",
    "threat_seen": False,
    "rows_total": 8,
    "rows_reviewed": 8,
    "rows_not_reviewed": 0,
}


def _hunt(org: uuid.UUID, key: str, evidence: dict[str, Any]) -> CtemSignal:
    signal = _signal(org, key)
    signal.trigger_path, signal.source_provider = "relevant_threat", "opencti"
    signal.subject_kind, signal.subject_ref = "threat", THREAT
    signal.dedupe_key, signal.evidence = key, evidence
    signal.decision = {"outcome": "case", "reason_code": "joined_open_case"}
    return signal


def _joining(evidence: dict[str, Any], key: str = f"{HITS}:triage") -> Callable[[uuid.UUID], list[CtemSignal]]:
    """A clean triage of one rule, and *evidence* under *key*."""
    other = f"{HITS.replace('c0ffee00', 'c0ffee01')}:triage"
    return lambda org: [_hunt(org, other, CLEAN), _hunt(org, key, evidence)]


async def _assert_held(case: Held) -> list[str]:
    """The re-check counts both signals and stays under the bar, and the close is asked again."""
    await case.score(FIRST_SCORE)
    await case.answer()
    (row,) = await case.recheck(branch=None, branches=None)
    assert row["applied"] is False
    assert (await case.item()).needs_human is True
    assert (await case.stored_answer())[decision_recheck.NOT_APPLIED_KEY] == "stale_evidence"
    return list(row["changed"])


async def test_a_close_held_for_clean_triages_applies_after_the_re_check() -> None:
    async with _outdated(joining=_joining(CLEAN)) as case:
        await case.score(FIRST_SCORE)
        assert (await case.answer())["answer_warning"] == "stale_evidence"
        with pytest.raises(ValueError, match="re-score the case before cancelling it"):
            await case.cancel()
        (row,) = await case.recheck(branch=None, branches=None)
        assert row["applied"] is True
        item, answer = await case.item(), await case.stored_answer()
        assert item.needs_human is None and item.status == "open", "no new card"
        assert decision_recheck.NOT_APPLIED_KEY not in answer and answer["option"] == CLOSE


@pytest.mark.parametrize(
    "evidence",
    [
        {**CLEAN, "threat_seen": True},
        {**CLEAN, "threat_seen": "false"},
        {**CLEAN, "threat_seen": 0},
        {k: v for k, v in CLEAN.items() if k != "threat_seen"},
        {**CLEAN, "rows_reviewed": 5, "rows_not_reviewed": 3},
        {**CLEAN, "rows_reviewed": 5},
        {k: v for k, v in CLEAN.items() if not k.startswith("rows_")},
        {**CLEAN, "verdict_scope": "Partial"},
        *({**CLEAN, key: ["x"]} for key in ("hostnames", "ips", "urls", "accounts")),
    ],
    ids=[
        "seen",
        "text",
        "zero",
        "absent",
        "not-reviewed",
        "counts-disagree",
        "no-counts",
        "partial",
        "host",
        "ip",
        "url",
        "account",
    ],
)
async def test_a_triage_that_is_not_clean_keeps_the_close_held(evidence: dict[str, Any]) -> None:
    async with _outdated(joining=_joining(evidence)) as case:
        assert await _assert_held(case) == [NOT_CLEARED]


async def test_the_hits_signal_of_the_rule_keeps_the_close_held_beside_a_clean_triage() -> None:
    async with _outdated(joining=_joining(CLEAN, HITS)) as case:
        assert await _assert_held(case) == [NOT_CLEARED]


@pytest.mark.parametrize(
    ("evidence", "joined_at", "seen_at", "applies"),
    [
        ({"rule": "r"}, JOINED, None, False),
        ({"rule": "r"}, None, JOINED, False),
        ({"rule": "r"}, None, None, True),
        (CLEAN, JOINED, JOINED, True),
    ],
    ids=["joined-unflagged", "recorded-again", "before-the-decision", "clean"],
)
async def test_hunt_results_that_flagged_no_decision_count_too(
    evidence: dict[str, Any], joined_at: datetime | None, seen_at: datetime | None, applies: bool
) -> None:
    """A signal that repeats what the members say flags nothing (#7328), so the decision does not name it."""
    async with _outdated(joining=_joining(CLEAN)) as case:
        async with case.db.sessions() as session:
            first = await session.get(CtemSignal, uuid.UUID(case.joined[0]))
            assert first is not None
            other = _hunt(first.organization_id, HITS if evidence is not CLEAN else f"{HITS}2:triage", evidence)
            other.case_id, other.state = case.case_id, "case_opened"
            other.last_seen_at = seen_at or other.last_seen_at
            session.add(other)
            await session.flush()
            if joined_at is not None:
                issue = f"signal:{other.id}"
                session.add(
                    CtemCaseEvent(case_id=case.case_id, actor="system", kind="signal", at=joined_at, issue=issue)
                )
            await session.commit()
        await case.score(FIRST_SCORE)
        await case.answer()
        (row,) = await case.recheck(branch=None, branches=None)
        assert row["applied"] is applies and row.get("changed") == (None if applies else [NOT_CLEARED])


@pytest.mark.parametrize(
    ("fact", "named"),
    [
        ({"cisa_kev": True}, "known exploited (KEV)"),
        ({"verdict": "exposed"}, "exploitation proven"),
        ({"verdict": "Exploitable"}, "exploitation proven"),
        ({"verdict": "proven"}, "exploitation proven"),
    ],
)
async def test_a_clean_triage_with_a_new_fact_keeps_the_close_held(fact: dict[str, Any], named: str) -> None:
    async with _outdated(joining=_joining({**CLEAN, **fact})) as case:
        assert await _assert_held(case) == [named]


async def test_a_score_at_the_bar_keeps_the_close_held_for_clean_triages() -> None:
    async with _outdated(joining=_joining(CLEAN)) as case:
        await case.score(FIRST_SCORE)
        await case.answer()
        (row,) = await case.recheck(branch=None, branches=None, score=62, relevant=True)
        assert (row["applied"], row["changed"]) == (False, ["the relevance score is 62 against a bar of 50"])


async def test_a_triage_recorded_again_without_the_field_no_longer_reads_as_clean() -> None:
    async with _outdated(joining=_joining(CLEAN)) as case:
        await case.score(FIRST_SCORE)
        await case.answer()
        async with case.db.sessions() as session:
            row = await session.get(CtemSignal, uuid.UUID(case.joined[1]))
            assert row is not None
            later = {k: v for k, v in CLEAN.items() if k != "threat_seen"}
            row.evidence = signals.merge_evidence(row.evidence, later)
            assert "threat_seen" not in row.evidence
            await session.commit()
        (row_,) = await case.recheck(branch=None, branches=None)
        assert (row_["applied"], row_["changed"]) == (False, [NOT_CLEARED])


async def test_a_finding_beside_a_clean_triage_is_still_compared() -> None:
    async with _outdated(joining=lambda org: [_hunt(org, f"{HITS}:triage", CLEAN), _signal(org, "9")]) as case:
        await case.score(FIRST_SCORE)
        await case.answer()
        (row,) = await case.recheck(branch=None, branches=None)
        assert row["applied"] is True, "a known advisory, package, asset, file and entry"
        assert await held.apply_held_answers(case.case_id) == []


@pytest.mark.parametrize("key", [HITS, "pir-desk:hunt:x:triage", "code_flaw:aikido:1", "", None])
def test_only_a_triage_key_reads_as_clean(key: str | None) -> None:
    assert signals.clean_triage(f"{HITS}:triage", CLEAN)
    assert not signals.clean_triage(key, CLEAN)
