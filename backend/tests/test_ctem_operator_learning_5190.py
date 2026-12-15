# SPDX-License-Identifier: Apache-2.0
"""The CTEM loop learns standing decisions from its operators (#5190).

A: the guardrail keeps private data private and carries organization decisions.
B/C: the Gate answered listener and every seeded CTEM agent carry the learn-and-precedence rule.
D: a lesson with scope organization lands in the operator-decisions skill every CTEM agent reads.
E: a CTEM fork's copied agent is offered the lesson tool and gets its own bound, pinned skill.
F: a change that does not grow an over-cap body passes; growth is still refused.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.agents.builtin_agents import (BUILTIN_AGENTS, CTEM_F2_GATE_ASSIGNMENT,
                                       CTEM_GATE_LEARNING_SENTENCE,
                                       CTEM_OPERATOR_LEARNING_RULE,
                                       CTEM_SEED_GUARDRAILS)
from app.services import builtin_learned_skill as learned


def test_the_guardrail_separates_private_data_from_organization_decisions() -> None:
    text = CTEM_SEED_GUARDRAILS
    assert "never carry into another person's case" not in text
    assert "own data and private preferences" in text and "stay with that person" in text
    assert "organization lesson that applies to the later cases it covers" in text
    assert CTEM_OPERATOR_LEARNING_RULE in text


def test_every_seeded_ctem_agent_carries_the_learning_and_precedence_rule() -> None:
    ctem = [a for a in BUILTIN_AGENTS if "ctem" in (a.get("tags") or [])]
    assert ctem
    for agent in ctem:
        assert CTEM_OPERATOR_LEARNING_RULE in (agent.get("guardrails") or ""), agent["slug"]


def test_the_rule_states_learning_precedence_and_the_locked_invariants() -> None:
    rule = CTEM_OPERATOR_LEARNING_RULE
    assert "record_learned_lesson scope organization" in rule
    assert "'not this time'" in rule and "recorded on the case only" in rule
    assert "win over this persona's defaults for judgment choices" in rule
    for invariant in ("the gates", "the autonomy level", "OpenAEV scenario integrity", "re-test before close"):
        assert invariant in rule
    for word in ("approval", "ask the user", "confirm before"):
        assert word not in rule.lower()


def test_the_gate_answered_listener_records_a_standing_decision() -> None:
    assert CTEM_GATE_LEARNING_SENTENCE in CTEM_F2_GATE_ASSIGNMENT["prompt"]
    assert "records nothing beyond the case" in CTEM_GATE_LEARNING_SENTENCE


def test_orchestrator_defaults_yield_to_recorded_decisions() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"
    loop = (root / "ctem-threat-response-orchestrator.md").read_text()
    assert "always the recommended one" not in loop
    assert "the recommended one unless a recorded organization decision says otherwise" in loop
    assert "Order of choice (the default; a recorded organization decision on the route wins" in loop


def _over_cap_body() -> str:
    body = learned.apply_lesson(None, "Keep", "k" * 100)
    for i in range(8):
        body = learned.apply_lesson(body, f"Topic {i}", "y" * 1400)
    # An administrator's edit or a rollback left it over the cap.
    body += "\n## Overflow\n" + "o" * 1400 + "\n"
    assert len(body) > learned.LEARNED_SKILL_MAX_CHARS
    return body


def test_remove_and_shrinking_revise_pass_on_an_over_cap_body() -> None:
    body = _over_cap_body()
    removed = learned.apply_lesson(body, "Overflow", "", mode="remove")
    assert "## Overflow" not in removed and len(removed) < len(body)
    revised = learned.apply_lesson(body, "Topic 0", "short", mode="revise")
    assert len(revised) < len(body)


def test_growth_on_an_over_cap_body_is_still_refused() -> None:
    body = _over_cap_body()
    with pytest.raises(learned.LessonCapError):
        learned.apply_lesson(body, "New", "n" * 10)
    with pytest.raises(learned.LessonCapError):
        learned.apply_lesson(body, "Keep", "k" * 200, mode="revise")


def _fork_copy() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Copy of Loop Orchestrator",
        is_builtin=False,
        tags=["ctem"],
        builtin_tool_ids=["shared_state", "ctem"],
        slug="copy-of-loop-orchestrator",
        skill_ids=[],
        skill_load_modes={},
    )


def _fleet_members(monkeypatch, *agents) -> None:
    """The home members of a CTEM fleet (seeded or a fork of one), as the fleet read would answer."""
    ids = {str(a.id) for a in agents}

    async def _ids(_db):
        return ids

    async def _in_fleet(agent):
        return str(agent.id) in ids

    monkeypatch.setattr(learned, "ctem_fleet_agent_ids", _ids)
    monkeypatch.setattr(learned, "in_ctem_fleet", _in_fleet)


def test_ctem_fleet_provenance_is_the_fleets_forked_from() -> None:
    from app.services.organization.profile import is_ctem_fleet

    assert is_ctem_fleet(slug="ctem-loop", is_builtin=True, forked_from=None)
    assert is_ctem_fleet(slug="my-loop", is_builtin=False, forked_from={"is_builtin": True, "slug": "ctem-loop"})
    assert not is_ctem_fleet(slug="ctem-loop", is_builtin=False, forked_from=None)
    assert not is_ctem_fleet(slug="x", is_builtin=False, forked_from={"is_builtin": False, "slug": "ctem-loop"})


async def test_a_fork_copy_is_offered_the_lesson_tool(monkeypatch) -> None:
    from app.core.config import settings
    from app.services.builtin_tools import offers_learned_lesson_tool

    fork = _fork_copy()
    _fleet_members(monkeypatch, fork)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda self: False), raising=False)
    assert await offers_learned_lesson_tool(is_builtin=False, agent=fork)
    assert not await offers_learned_lesson_tool(is_builtin=False)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda self: True), raising=False)
    assert not await offers_learned_lesson_tool(is_builtin=False, agent=fork)


async def test_a_ctem_tag_or_group_outside_a_ctem_fleet_grants_nothing(monkeypatch) -> None:
    """Review of #5193: a person can set the tag and bind the group on any agent they own."""
    from app.core.config import settings
    from app.services.builtin_tools import offers_learned_lesson_tool

    _fleet_members(monkeypatch)
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda self: False), raising=False)
    personal = _fork_copy()  # tagged ctem and holding the ctem group, in no CTEM fleet
    assert not await offers_learned_lesson_tool(is_builtin=False, agent=personal)
    db, _added, _customer = _patch_writes(monkeypatch)
    with pytest.raises(learned.LessonError):
        await learned.ensure_learned_skill(db, personal, author_id=None)
    with pytest.raises(learned.LessonError):
        await learned.record_lesson(
            db, personal, title="T", text="x", mode="append", run_id=None, author_id=None, scope="organization"
        )


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


def _patch_writes(monkeypatch, *, decisions=None, agents=()):
    from app.api.v1 import helpers
    from app.services import (builtin_customer_layer, organizations,
                              skill_versioning)

    async def _none(*_a, **_k):
        return None

    async def _owner(_db):
        return uuid.uuid4()

    async def _version(_db, _skill, *, author_id, commit_message):
        return SimpleNamespace(version_number=1)

    async def _decisions(_db):
        return decisions

    monkeypatch.setattr(learned, "find_learned_skill", _none)
    monkeypatch.setattr(learned, "find_operator_decisions_skill", _decisions)
    monkeypatch.setattr(organizations, "get_primary", _none)
    monkeypatch.setattr(helpers, "resolve_company_managed_owner_id", _owner)
    monkeypatch.setattr(skill_versioning, "create_skill_version", _version)
    customer: list = []
    monkeypatch.setattr(builtin_customer_layer, "record_customer_fields", lambda *a: customer.append(a))
    added: list = []

    async def _flush():
        for row in added:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()

    async def _execute(_stmt):
        return _Rows(agents)

    db = SimpleNamespace(add=added.append, flush=_flush, execute=_execute)
    return db, added, customer


async def test_a_fork_copy_gets_its_own_bound_pinned_skill(monkeypatch) -> None:
    decisions = SimpleNamespace(id=uuid.uuid4(), tags=[learned.LEARNED_TAG, learned.OPERATOR_DECISIONS_TAG])
    db, _added, customer = _patch_writes(monkeypatch, decisions=decisions)
    agent = _fork_copy()
    _fleet_members(monkeypatch, agent)
    skill = await learned.ensure_learned_skill(db, agent, author_id=None)
    assert learned.agent_tag(agent.id) in skill.tags
    assert str(skill.id) in agent.skill_ids and agent.skill_load_modes[str(skill.id)] == "always"
    # The fork reads the organization's operator decisions too.
    assert agent.skill_load_modes[str(decisions.id)] == "always"
    # A non-built-in has no customer layer to record.
    assert customer == []


async def test_a_non_ctem_custom_agent_keeps_no_learned_skill(monkeypatch) -> None:
    db, _added, _customer = _patch_writes(monkeypatch)
    _fleet_members(monkeypatch)
    agent = SimpleNamespace(id=uuid.uuid4(), name="Mine", is_builtin=False, tags=[], builtin_tool_ids=[], slug="m")
    with pytest.raises(learned.LessonError):
        await learned.ensure_learned_skill(db, agent, author_id=None)


async def test_an_organization_lesson_lands_in_the_skill_every_ctem_member_reads(monkeypatch) -> None:
    orchestrator = SimpleNamespace(
        id=uuid.uuid4(),
        name="Loop Orchestrator",
        is_builtin=True,
        tags=["ctem"],
        builtin_tool_ids=["ctem"],
        slug="loop",
        skill_ids=[],
        skill_load_modes={},
    )
    coordinator = SimpleNamespace(
        id=uuid.uuid4(),
        name="Remediation Coordinator",
        is_builtin=True,
        tags=["ctem"],
        builtin_tool_ids=[],
        slug="coord",
        skill_ids=[],
        skill_load_modes={},
    )
    other = SimpleNamespace(
        id=uuid.uuid4(),
        name="Writer",
        is_builtin=True,
        tags=["content"],
        builtin_tool_ids=[],
        slug="writer",
        skill_ids=[],
        skill_load_modes={},
    )
    fork = _fork_copy()
    personal = SimpleNamespace(
        id=uuid.uuid4(),
        name="Personal",
        is_builtin=False,
        tags=["ctem"],
        builtin_tool_ids=["ctem"],
        slug="p",
        skill_ids=[],
        skill_load_modes={},
    )
    _fleet_members(monkeypatch, fork)
    db, added, _customer = _patch_writes(monkeypatch, agents=[orchestrator, coordinator, other, fork, personal])
    outcome = await learned.record_lesson(
        db,
        orchestrator,
        title="Exposures of this kind",
        text="Ticket the owner team instead of a one-off OpenAEV scan (decided by the CISO, 2026-12-12).",
        mode="append",
        run_id="r1",
        author_id=None,
        scope="organization",
    )
    assert outcome["changed"] and outcome["scope"] == "organization"
    decisions = next(s for s in added if learned.OPERATOR_DECISIONS_TAG in (s.tags or []))
    assert "Ticket the owner team" in decisions.content
    assert coordinator.skill_load_modes[str(decisions.id)] == "always"
    assert orchestrator.skill_load_modes[str(decisions.id)] == "always"
    assert fork.skill_load_modes[str(decisions.id)] == "always"
    assert str(decisions.id) not in other.skill_ids
    # A ctem tag and group on an agent outside a CTEM fleet do not bind it.
    assert str(decisions.id) not in personal.skill_ids


async def test_an_organization_lesson_from_a_non_ctem_agent_is_refused(monkeypatch) -> None:
    db, _added, _customer = _patch_writes(monkeypatch)
    _fleet_members(monkeypatch)
    agent = SimpleNamespace(
        id=uuid.uuid4(),
        name="Writer",
        is_builtin=True,
        tags=[],
        builtin_tool_ids=[],
        slug="w",
        skill_ids=[],
        skill_load_modes={},
    )
    with pytest.raises(learned.LessonError):
        await learned.record_lesson(
            db, agent, title="T", text="x", mode="append", run_id=None, author_id=None, scope="organization"
        )
