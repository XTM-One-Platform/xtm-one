# SPDX-License-Identifier: Apache-2.0
"""A CTEM agent at the learned-skill cap consolidates and retries instead of dropping the lesson (#5437).

A: every seeded CTEM agent carries the consolidation rule (revise or remove, retry once, say so).
B: the cap refusal quotes the two largest sections whole, so the agent merges them without a read.
C: consolidate then retry succeeds on a skill at 11,900 characters with an 800-character lesson.
D: still over the cap after a consolidation that frees too little, the retry is refused loudly.
"""

from __future__ import annotations

import pytest
from app.agents.builtin_agents import (BUILTIN_AGENTS,
                                       CTEM_LEARNED_SKILL_CONSOLIDATION_RULE,
                                       CTEM_SEED_GUARDRAILS)
from app.services import builtin_learned_skill as learned


def test_every_seeded_ctem_agent_carries_the_consolidation_rule() -> None:
    ctem = [a for a in BUILTIN_AGENTS if "ctem" in (a.get("tags") or [])]
    assert ctem
    assert CTEM_LEARNED_SKILL_CONSOLIDATION_RULE in CTEM_SEED_GUARDRAILS
    for agent in ctem:
        assert CTEM_LEARNED_SKILL_CONSOLIDATION_RULE in (agent.get("guardrails") or ""), agent["slug"]


def test_the_rule_says_consolidate_retry_once_and_report() -> None:
    rule = CTEM_LEARNED_SKILL_CONSOLIDATION_RULE
    assert "never a run log" in rule
    assert "near_cap" in rule
    assert "mode revise" in rule and "mode remove" in rule
    assert "again once with the same lesson" in rule
    assert "only in your memory" in rule
    assert "say so in your result" in rule
    assert rule.startswith("\n- "), "one guardrail line of its own"


def _body_at(target: int) -> str:
    body = learned.apply_lesson(None, "Run notes 1", "a" * 1400)
    body = learned.apply_lesson(body, "Run notes 2", "b" * 1300)
    i = 0
    while len(body) < target - 1100:
        body = learned.apply_lesson(body, f"Topic {i}", "y" * 900)
        i += 1
    filler = target - len(body) - len("\n## Small topic\n\n")
    body = learned.apply_lesson(body, "Small topic", "s" * filler)
    assert len(body) == target
    return body


def test_the_cap_refusal_quotes_the_two_largest_sections_whole() -> None:
    body = _body_at(11900)
    with pytest.raises(learned.LessonCapError) as caught:
        learned.apply_lesson(body, "New lesson", "n" * 800)
    exc = caught.value
    assert [title for title, _ in exc.quoted] == ["Run notes 1", "Run notes 2"]
    assert exc.quoted[0][1] == "a" * 1400 and exc.quoted[1][1] == "b" * 1300
    message = str(exc)
    assert "Text of 'Run notes 1': '" + "a" * 1400 + "'" in message
    assert "then retry once with the same lesson" in message


def test_consolidate_then_retry_writes_the_lesson_under_the_cap() -> None:
    body = _body_at(11900)
    lesson = "n" * 800
    with pytest.raises(learned.LessonCapError) as caught:
        learned.apply_lesson(body, "New lesson", lesson)
    first, second = caught.value.quoted
    body = learned.apply_lesson(body, first[0], "Merged: both run notes in one line.", mode="revise")
    body = learned.apply_lesson(body, second[0], "", mode="remove")
    body = learned.apply_lesson(body, "New lesson", lesson)
    assert "## New lesson\n" + lesson in body
    assert len(body) <= learned.LEARNED_SKILL_MAX_CHARS


def test_still_over_the_cap_after_consolidation_the_retry_fails_loudly() -> None:
    body = _body_at(11900)
    lesson = "n" * 800
    with pytest.raises(learned.LessonCapError):
        learned.apply_lesson(body, "New lesson", lesson)
    # A consolidation that frees too little: the retry is refused again, never written in part.
    body = learned.apply_lesson(body, "Topic 0", "y" * 850, mode="revise")
    with pytest.raises(learned.LessonCapError) as caught:
        learned.apply_lesson(body, "New lesson", lesson)
    assert caught.value.needed > caught.value.room
    assert "## New lesson" not in body


def test_an_empty_body_quotes_nothing() -> None:
    assert learned.largest_section_texts(None, 2) == []
    assert learned.largest_section_texts("## Only\n", 2) == [("Only", "")]
