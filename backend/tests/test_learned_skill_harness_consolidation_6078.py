# SPDX-License-Identifier: Apache-2.0
"""The harness makes room in a full learned skill and closes its own cap friction (#6078).

A: a skill at 11,857 and an append of 565 with no consolidation call: written, under the cap.
B: cap refusal, then a revise and the same lesson: the cap friction is disposed.
C: cap refusal and no later write: the friction stays open.
D: an administrator-frozen skill is never consolidated.
E: the operator decisions (organization scope) are never consolidated.
F: every agent the CTEM loop delegates to carries the consolidation rule, whatever its tags.
Plus: a shorter retry with no room made is refused "consolidate first"; the refusal names the next call.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace

import pytest

from app.services import builtin_learned_skill as learned


def _multi_line_body(target: int) -> str:
    """A body of *target* characters in sections appended to several times (a run diary included)."""
    body = None
    i = 0
    while True:
        title = f"Topic {i % 12}"
        line = (f"2026-12-{10 + i % 9:02d} run note {i}: " if i % 4 == 0 else f"lesson {i}: ") + "z" * 119 + "."
        nxt = learned.apply_lesson(body, title, line)
        if len(nxt) > target - 200:
            break
        body = nxt
        i += 1
    filler = target - len(body) - len("\n## Tail\n\n")
    body = learned.apply_lesson(body, "Tail", "t" * filler)
    assert len(body) == target
    return body


def _single_line_body(target: int = 11900) -> str:
    """A body of *target* characters in one-line sections of 200 characters: nothing to consolidate."""
    body = None
    i = 0
    while True:
        nxt = learned.apply_lesson(body, f"Rule {i}", "r" * 200)
        if len(nxt) > target - 220:
            break
        body = nxt
        i += 1
    filler = target - len(body) - len("\n## Last\n\n")
    body = learned.apply_lesson(body, "Last", "l" * filler)
    assert len(body) == target
    return body


def _patch(monkeypatch, skill, *, frictions_on=True):
    from app.core import database
    from app.services import frictions

    agent = SimpleNamespace(id=uuid.uuid4(), is_builtin=True)
    versions: list[str] = []
    recorded: list[str] = []
    disposed: list[tuple[str, str, str]] = []

    class _Db:
        async def get(self, _model, _id):
            return agent

        async def commit(self):
            return None

    @contextlib.asynccontextmanager
    async def _session():
        yield _Db()

    async def _ensure(_db, _agent, *, author_id):
        return skill

    async def _version(_db, _skill, *, author_id, commit_message):
        versions.append(commit_message)
        return SimpleNamespace(version_number=len(versions) + 1)

    async def _record(_scope, *, kind, tool, evidence):
        recorded.append(evidence)
        return {"id": f"f-{len(recorded)}"}, True

    async def _dispose(friction_id, *, friction_class, ref=""):
        disposed.append((friction_id, friction_class, ref))
        return True

    async def _nothing(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.skill_versioning.lock_skill_for_edit", _nothing)
    monkeypatch.setattr(learned, "_serialize_writers", _nothing)
    monkeypatch.setattr(database, "async_session", _session)
    monkeypatch.setattr(learned, "ensure_learned_skill", _ensure)
    monkeypatch.setattr("app.services.skill_versioning.create_skill_version", _version)
    scope = frictions.FrictionScope(agent_id=agent.id, run_id=uuid.uuid4()) if frictions_on else None
    monkeypatch.setattr(frictions, "current_friction_scope", lambda: scope)
    monkeypatch.setattr(frictions, "record_friction", _record)
    monkeypatch.setattr(frictions, "dispose_recorded_friction", _dispose)
    monkeypatch.setattr(frictions, "note_friction", lambda *a, **k: None)
    return agent, versions, recorded, disposed


def _tool(agent):
    from app.services.builtin_tools import build_learned_lesson_tool

    _, executor = build_learned_lesson_tool(agent_id=str(agent.id), user_id=None, run_id="r1")
    return executor._handlers["record_learned_lesson"]


def test_consolidate_body_removes_diary_lines_only_and_keeps_every_lesson() -> None:
    body = _multi_line_body(11857)
    out, removed = learned.consolidate_body(body, target=9000, protect="Tail")
    assert "## Tail\n" + "t" * 10 in out and all(f"## Topic {i}" in out for i in range(12))
    gone = [line for entry in removed for line in entry["text"].split("\n")]
    assert gone and all("run note" in line for line in gone)
    assert [line for line in body.split("\n") if line not in gone] == out.split("\n")


async def test_a_append_at_the_cap_is_written_after_a_harness_consolidation(monkeypatch) -> None:
    skill = SimpleNamespace(id=uuid.uuid4(), name="Detection learned", content=_multi_line_body(11857), tags=[])
    agent, versions, recorded, _ = _patch(monkeypatch, skill)
    lesson = "x" * (565 - len("\n## Wrong asset id\n\n"))
    out = json.loads(await _tool(agent)(title="Wrong asset id", text=lesson))
    assert out["changed"] is True
    assert "## Wrong asset id\n" + lesson in skill.content
    assert len(skill.content) <= learned.LEARNED_SKILL_MAX_CHARS
    assert out["consolidated"]["from_size"] == 11857
    assert versions[0].startswith("consolidated by the harness for 'Wrong asset id'")
    assert versions[1].startswith("append 'Wrong asset id'")
    assert recorded == []


async def test_a_write_that_fits_near_the_cap_changes_nothing_else(monkeypatch) -> None:
    # It was consolidated down to 80 % of the cap before #7530, cutting other lessons.
    before = _multi_line_body(10700)
    skill = SimpleNamespace(id=uuid.uuid4(), name="Detection learned", content=before, tags=[])
    agent, versions, _, _ = _patch(monkeypatch, skill)
    out = json.loads(await _tool(agent)(title="New", text="n" * 300))
    assert out["near_cap"] is True and "consolidated" not in out
    assert skill.content == before + "\n## New\n" + "n" * 300 + "\n"
    assert len(versions) == 1 and versions[0].startswith("append 'New'")


async def test_b_refusal_then_revise_then_same_lesson_disposes_the_friction(monkeypatch) -> None:
    skill = SimpleNamespace(id=uuid.uuid4(), name="Detection learned", content=_single_line_body(), tags=[])
    agent, _, recorded, disposed = _patch(monkeypatch, skill)
    record = _tool(agent)
    refused = await record(title="Lesson", text="n" * 600)
    assert refused.startswith("Refused: the skill would pass")
    assert "Next step: call record_learned_lesson with title" in refused
    assert len(recorded) == 1
    again = await record(title="Lesson", text="n" * 300)
    assert again.startswith("Refused: consolidate first.") and "## Lesson" not in skill.content
    for i in range(4):
        await record(title=f"Rule {i}", text="", mode="remove")
    written = json.loads(await record(title="Lesson", text="n" * 600))
    assert written["changed"] is True
    assert disposed == [("f-1", "procedure", "lesson written after consolidation")]


async def test_c_refusal_with_no_later_write_leaves_the_friction_open(monkeypatch) -> None:
    skill = SimpleNamespace(id=uuid.uuid4(), name="Detection learned", content=_single_line_body(), tags=[])
    agent, versions, recorded, disposed = _patch(monkeypatch, skill)
    record = _tool(agent)
    assert (await record(title="Lesson", text="n" * 600)).startswith("Refused:")
    await record(title="Other", text="o" * 600)
    assert len(recorded) == 2 and disposed == [] and versions == []


async def test_d_a_frozen_skill_is_never_consolidated(monkeypatch) -> None:
    body = _multi_line_body(11857)
    skill = SimpleNamespace(id=uuid.uuid4(), name="Detection learned", content=body, tags=[learned.FROZEN_TAG])
    agent, versions, _, _ = _patch(monkeypatch, skill)
    answer = await _tool(agent)(title="Lesson", text="n" * 500)
    assert answer.startswith("Refused: an administrator froze") and skill.content == body and versions == []


async def test_e_the_operator_decisions_are_never_consolidated(monkeypatch) -> None:
    # At the organization's own limit (#6718), where only an administrator makes room.
    body = (
        _multi_line_body(11857) + "\n## Long decision\n" + "d" * (learned.OPERATOR_DECISIONS_MAX_CHARS - 12000) + "\n"
    )
    own = SimpleNamespace(id=uuid.uuid4(), name="Own", content="", tags=[])
    decisions = SimpleNamespace(id=uuid.uuid4(), name="Decisions", content=body, tags=[])
    agent, versions, _, _ = _patch(monkeypatch, own)

    async def _ctem(_db, _agent):
        return True

    async def _decisions(_db, *, author_id):
        return decisions

    monkeypatch.setattr(learned, "is_ctem_agent", _ctem)
    monkeypatch.setattr(learned, "ensure_operator_decisions_skill", _decisions)
    with pytest.raises(learned.LessonCapError):
        await learned.record_lesson(
            object(),
            agent,
            title="Route",
            text="n" * 600,
            mode="append",
            run_id=None,
            author_id=None,
            scope="organization",
        )
    assert decisions.content == body and versions == []


def test_f_every_agent_the_ctem_loop_delegates_to_carries_the_rule() -> None:
    from app.agents.builtin_agents import (
        BUILTIN_AGENTS,
        CTEM_LEARNED_SKILL_CONSOLIDATION_RULE,
        CTEM_LOOP_DESK_AGENT_SLUGS,
        CTEM_LOOP_ROLE_LEADS,
    )
    from app.agents.openaev_detection_desk import DETECTION_DESK_AGENTS
    from app.agents.opencrq_risk_budget_desk import RISK_BUDGET_DESK_AGENTS
    from app.agents.opencti_pir_desk import PIR_DESK_AGENTS

    by_slug = {a["slug"]: a for a in BUILTIN_AGENTS}
    loop = next(a for a in BUILTIN_AGENTS if a["slug"] == "ctem-threat-response-orchestrator")
    wanted = {
        *CTEM_LOOP_ROLE_LEADS,
        *(a["slug"] for a in (*PIR_DESK_AGENTS, *DETECTION_DESK_AGENTS, *RISK_BUDGET_DESK_AGENTS)),
        *loop["handover_agent_slugs"],
    }
    assert set(CTEM_LOOP_ROLE_LEADS) <= CTEM_LOOP_DESK_AGENT_SLUGS
    rule = CTEM_LEARNED_SKILL_CONSOLIDATION_RULE.strip()
    missing = sorted(s for s in wanted if s in by_slug and rule not in (by_slug[s].get("guardrails") or ""))
    assert missing == []
    assert "ctem" not in by_slug["openaev-detection-desk-orchestrator"]["tags"]
