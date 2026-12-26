# SPDX-License-Identifier: Apache-2.0
"""A person's decision never leaves the operator-decisions skill to make room (#6718).

The organization scope has its own limit, no answer of it asks the agent to shorten or remove a
decision, a revise or remove answers the text it replaced, and a section is found by its stored title.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace

import pytest

from app.agents.builtin_agents import CTEM_LEARNED_SKILL_CONSOLIDATION_RULE
from app.services import builtin_learned_skill as learned

ORG = "organization"
LONG_TITLE = "Re-running a test on an exposure whose remediation was reported done by the team that owns it."
MAKES_ROOM = ("mode revise", "mode remove", "'revise'", "make room:", "consolidate", "shorten", "near_cap", "next step")


def _decisions(size: int) -> str:
    """A decisions body of exactly *size* characters, 14 sections of distinct text or more."""
    body = "Standing decisions.\n"
    i = 0
    while len(body) < size - 1000:
        body += f"\n## Decision {i}\nrule {i}: " + "d" * 780 + "\n"
        i += 1
    body += "\n## Last decision\n"
    body += "e" * (size - len(body) - 1) + "\n"
    assert len(body) == size
    return body


@pytest.fixture
def org(monkeypatch):
    """The lesson tool of one CTEM agent, over an in-memory decisions skill and an own skill."""
    from app.core import database
    from app.services import frictions, skill_versioning

    agent = SimpleNamespace(id=uuid.uuid4(), is_builtin=True, tags=["ctem"])
    own = SimpleNamespace(id=uuid.uuid4(), name="Own", content=None, tags=[])
    skill = SimpleNamespace(id=uuid.uuid4(), name="Decisions", content="Standing decisions.\n", tags=[])
    state = SimpleNamespace(agent=agent, own=own, skill=skill, versions=[], recorded=[], disposed=[])

    class _Db:
        async def get(self, _model, _id):
            return agent

        async def commit(self):
            return None

    @contextlib.asynccontextmanager
    async def _session():
        yield _Db()

    def _answers(value):
        async def _call(*_a, **_k):
            return value

        return _call

    async def _version(_db, _skill, *, author_id, commit_message):
        state.versions.append(commit_message)
        return SimpleNamespace(version_number=len(state.versions))

    async def _record(_scope, *, kind, tool, evidence):
        state.recorded.append(evidence)
        return {"id": f"f-{len(state.recorded)}"}, True

    async def _dispose(friction_id, **_k):
        state.disposed.append(friction_id)
        return True

    monkeypatch.setattr(database, "async_session", _session)
    monkeypatch.setattr(learned, "ensure_learned_skill", _answers(own))
    monkeypatch.setattr(learned, "ensure_operator_decisions_skill", _answers(skill))
    monkeypatch.setattr(learned, "is_ctem_agent", _answers(True))
    monkeypatch.setattr(learned, "_serialize_writers", _answers(None))
    monkeypatch.setattr(skill_versioning, "lock_skill_for_edit", _answers(None))
    monkeypatch.setattr(skill_versioning, "create_skill_version", _version)
    scope = frictions.FrictionScope(agent_id=agent.id, run_id=uuid.uuid4())
    monkeypatch.setattr(frictions, "current_friction_scope", lambda: scope)
    monkeypatch.setattr(frictions, "record_friction", _record)
    monkeypatch.setattr(frictions, "dispose_recorded_friction", _dispose)

    from app.services.builtin_tools import build_learned_lesson_tool

    definitions, executor = build_learned_lesson_tool(agent_id=str(agent.id), user_id=None, run_id="r1")
    state.definition = definitions[0]
    state.call = executor._handlers["record_learned_lesson"]
    return state


async def test_a_decision_past_the_old_limit_is_written_and_every_other_is_unchanged(org) -> None:
    before = org.skill.content = _decisions(11966)
    text = "n" * (457 - len("\n## New decision\n\n"))
    out = json.loads(await org.call(title="New decision", text=text, scope=ORG))
    assert out["changed"] is True and out["size"] == 11966 + 457 and out["max_chars"] == 24000
    assert org.skill.content == before + f"\n## New decision\n{text}\n"
    assert "near_cap" not in out and out["room"] == 24000 - out["size"]


async def test_at_the_limit_no_answer_asks_to_shorten_or_remove_a_decision(org) -> None:
    before = org.skill.content = _decisions(23900)
    first = await org.call(title="New decision", text="n" * 300, scope=ORG)
    second = await org.call(title="New decision", text="n" * 300, scope=ORG)
    for answer in (first, second):
        assert answer.startswith("Refused: the operator decisions are full") and answer.endswith("Nothing was written.")
        assert not [word for word in MAKES_ROOM if word in answer.lower()], answer
        assert "Decision 0" not in answer and "dddd" not in answer
        assert "full text and who gave it" in answer and "on the case" in answer and "run result" in answer
    assert org.skill.content == before and org.versions == []
    # A smaller decision that still fits: written, and no answer near the limit asks for room.
    out = await org.call(title="Tiny", text="t" * 20, scope=ORG)
    assert json.loads(out)["changed"] is True
    assert not [word for word in MAKES_ROOM if word in out.lower()], out


async def test_the_friction_of_a_decision_not_written_stays_open(org) -> None:
    org.skill.content = _decisions(23900)
    await org.call(title="New decision", text="n" * 300, scope=ORG)
    await org.call(title="Decision 0", text="", mode="remove", scope=ORG)
    assert json.loads(await org.call(title="New decision", text="n" * 300, scope=ORG))["changed"] is True
    assert len(org.recorded) == 1 and org.disposed == []


async def test_a_refused_decision_does_not_block_the_same_title_in_the_agents_own_skill(org) -> None:
    org.skill.content = _decisions(23900)
    await org.call(title="Topic", text="n" * 300, scope=ORG)
    out = json.loads(await org.call(title="Topic", text="own lesson"))
    assert out["changed"] is True and out["max_chars"] == 12000 and out["near_cap"] is False


def test_a_decisions_skill_over_the_limit_can_still_shrink() -> None:
    body = _decisions(24700)
    removed = learned.apply_lesson(body, "Decision 0", "", mode="remove", scope=ORG)
    revised = learned.apply_lesson(body, "Decision 1", "withdrawn in part", mode="revise", scope=ORG)
    assert len(removed) < len(body) and len(revised) < len(body)
    with pytest.raises(learned.LessonCapError):
        learned.apply_lesson(body, "Decision 1", "one more line", scope=ORG)


async def test_revise_and_remove_answer_the_whole_previous_text(org) -> None:
    text = "first line\n\n" + "p" * 4000 + "\nlast line"
    org.skill.content = f"Intro.\n\n## Route\n{text}\n\n## Other\nkept\n"
    revised = json.loads(await org.call(title="route", text="short", mode="revise", scope=ORG))
    assert revised["previous_text"] == text
    removed = json.loads(await org.call(title="Route", mode="remove", scope=ORG))
    assert removed["previous_text"] == "short"
    assert org.skill.content == "Intro.\n\n## Other\nkept\n"
    appended = json.loads(await org.call(title="Other", text="more", scope=ORG))
    assert "previous_text" not in appended
    created = json.loads(await org.call(title="Unknown", text="new", mode="revise", scope=ORG))
    assert created["previous_text"] is None


async def test_a_94_character_title_is_revised_and_removed_by_its_full_title(org) -> None:
    assert len(LONG_TITLE) == 94
    org.skill.content = f"Intro.\n\n## {LONG_TITLE}\nold\n\n## Other\nkept\n"
    revised = json.loads(await org.call(title=LONG_TITLE, text="new", mode="revise", scope=ORG))
    assert revised["section"] == LONG_TITLE and org.skill.content.count("## ") == 2
    assert org.versions == [f"revise {LONG_TITLE!r} (run r1)"]
    # The cut title names it too, since only one stored title starts so.
    appended = json.loads(await org.call(title=LONG_TITLE[:80], text="more", scope=ORG))
    assert appended["section"] == LONG_TITLE and org.skill.content.count("## ") == 2
    assert json.loads(await org.call(title=LONG_TITLE, mode="remove", scope=ORG))["previous_text"] == "new\nmore"
    assert org.skill.content == "Intro.\n\n## Other\nkept\n"


async def test_a_long_title_the_tool_stored_cut_is_found_by_its_full_title(org) -> None:
    created = json.loads(await org.call(title=LONG_TITLE, text="one", scope=ORG))
    again = json.loads(await org.call(title=LONG_TITLE, text="two", scope=ORG))
    assert created["section"] == LONG_TITLE[:80] == again["section"]
    assert org.skill.content.count("## ") == 1 and "one\ntwo" in org.skill.content


@pytest.mark.parametrize("asked", ["Two  spaces here", "two spaces here", " Two spaces  here "])
async def test_a_stored_title_with_a_double_space_is_reached(org, asked) -> None:
    org.skill.content = "Intro.\n\n## Two  spaces here\nold\n"
    out = json.loads(await org.call(title=asked, text="new", mode="revise", scope=ORG))
    assert out["previous_text"] == "old" and out["section"] == "Two  spaces here"
    assert json.loads(await org.call(title=asked, mode="remove", scope=ORG))["changed"] is True


@pytest.mark.parametrize("mode", ["append", "revise", "remove"])
async def test_an_ambiguous_cut_title_is_refused_with_the_candidates(org, mode) -> None:
    first, second = LONG_TITLE[:80] + " first case", LONG_TITLE[:80] + " second case"
    before = org.skill.content = f"Intro.\n\n## {first}\na\n\n## {second}\nb\n"
    for asked in (LONG_TITLE[:80], LONG_TITLE[:80] + " third case"):
        answer = await org.call(title=asked, text="x", mode=mode, scope=ORG)
        assert answer.startswith("Refused:") and repr(first) in answer and repr(second) in answer
    assert org.skill.content == before and org.versions == []
    assert json.loads(await org.call(title=second, text="x", mode="revise", scope=ORG))["previous_text"] == "b"


async def test_two_sections_of_one_title_are_never_picked_from(org) -> None:
    before = org.skill.content = "Intro.\n\n## Same\na\n\n## Same\nb\n"
    for mode in ("revise", "remove"):
        assert (await org.call(title="Same", text="x", mode=mode, scope=ORG)).startswith("Refused: 2 sections")
    assert org.skill.content == before


@pytest.mark.parametrize("scope", ["agent", ORG])
def test_a_text_holding_a_heading_stays_one_section(scope) -> None:
    text = "## Scope\nrule one\n## Exception\nrule two\n### Note\nrule three"
    body = learned.apply_lesson("Intro.\n", "Topic", text, scope=scope)
    assert [title for title, _ in learned.section_sizes(body)] == ["Topic"]
    assert "### Scope\nrule one\n### Exception\nrule two\n### Note\nrule three" in body
    revised = learned.apply_lesson(body, "Topic", text, mode="revise", scope=scope)
    assert revised == body
    assert learned.apply_lesson(body, "Topic", "", mode="remove", scope=scope) == "Intro.\n"


def test_a_decision_past_1500_characters_is_completed_without_losing_text() -> None:
    old = "o" * 1819
    body = learned.apply_lesson(f"Intro.\n\n## Long\n{old}\n", "Long", "a" * 1500, scope=ORG)
    assert f"## Long\n{old}\n{'a' * 1500}\n" in body
    assert "r" * 4000 in learned.apply_lesson(body, "Long", "r" * 4000, mode="revise", scope=ORG)
    # Past the decision limit the refusal keeps the text and asks for a second section.
    for title, text in (("Long", "b" * 3000), ("New", "b" * 6001)):
        with pytest.raises(learned.LessonError) as caught:
            learned.apply_lesson(body, title, text, scope=ORG)
        assert "6000 characters" in str(caught.value) and "second section" in str(caught.value)
        assert "revise" not in str(caught.value)


def test_an_agents_own_skill_keeps_its_limits() -> None:
    with pytest.raises(learned.LessonError, match="at most 1500 characters"):
        learned.apply_lesson(None, "T", "x" * 1501)
    with pytest.raises(learned.LessonError, match="revise it instead"):
        learned.apply_lesson("## T\n" + "x" * 1400 + "\n", "T", "y" * 400)
    with pytest.raises(learned.LessonCapError, match="12000"):
        learned.apply_lesson(_decisions(11966), "New", "n" * 457)


def test_the_tool_and_the_guardrail_say_the_same(org) -> None:
    description = org.definition.description
    assert "12000" not in description and "revise or remove first" not in description
    assert "Never shorten or drop a person's decision to make room" in description
    rule = CTEM_LEARNED_SKILL_CONSOLIDATION_RULE
    assert "Keep your own learned skill small" in rule and "for your own skill says near_cap" in rule
    assert "Never shorten, merge or remove one to make room" in rule
    assert "a person changed or withdrew it" in rule and "full text and who gave it" in rule
