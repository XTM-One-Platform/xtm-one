"""Built-in skill notes and operator assignments on a built-in agent (#5350, slices 2 and 3).

Slice 2: a built-in skill takes the organization's notes (``customer_notes``), appended
after its seeded body when loaded and never written by the seed; every other field stays
locked. Slice 3: an operator may add an assignment of their own to a built-in agent; it is
marked ``operator_added``, kept by the seed's stale pass, never under a seeded name, and
its manager edits and deletes it.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.agents.builtin_agents import (BUILTIN_ASSIGNMENTS,
                                       builtin_assignment_write_allowed)
from app.api.v1.helpers import writable_agent_error, writable_assignment_error
from app.models.agent_skill import AgentSkill
from app.models.assignment import Assignment
from app.services import builtin_overrides as bo

SEEDED = next(a for a in BUILTIN_ASSIGNMENTS if a.get("agent_slug"))
SLUG = SEEDED["agent_slug"]


@pytest.fixture(autouse=True)
def _xtm_one_mode(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "platform_mode", "xtm_one", raising=False)


def _agent(**kw) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        slug=SLUG,
        is_builtin=True,
        is_company_managed=True,
        user_id=uuid.uuid4(),
        shared_group_ids=None,
        shared_group_permissions=None,
        shared_user_ids=None,
        shared_user_permissions=None,
        tags=[],
        **kw,
    )


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=True, role="admin")


# --- Slice 2: skill notes ----------------------------------------------------


def test_the_columns_exist() -> None:
    assert "customer_notes" in AgentSkill.__table__.c
    assert AgentSkill.__table__.c.customer_notes.nullable
    column = Assignment.__table__.c.operator_added
    assert not column.nullable and column.server_default is not None


def test_notes_are_appended_after_the_seeded_body() -> None:
    body = "# Skill\nDo the thing.\n"
    out = bo.skill_content_with_notes(body, "  Use our ticket queue SEC.  ")
    assert out.startswith("# Skill\nDo the thing.")
    assert out.endswith(f"{bo.SKILL_NOTES_HEADING}\nUse our ticket queue SEC.")
    assert bo.skill_content_with_notes(body, None) == body
    assert bo.skill_content_with_notes(body, "   ") == body


def test_notes_are_bounded_and_text_only() -> None:
    assert bo.normalize_skill_notes(None) is None
    assert bo.normalize_skill_notes("  ") is None
    assert bo.normalize_skill_notes(" a ") == "a"
    with pytest.raises(bo.OverrideError):
        bo.normalize_skill_notes("x" * (bo.SKILL_NOTES_MAX_CHARS + 1))
    with pytest.raises(bo.OverrideError):
        bo.normalize_skill_notes(3)


def test_only_the_organization_layer_of_a_builtin_skill_is_writable() -> None:
    skill = SimpleNamespace(tags=["builtin", "slug:x"], name="X", content="c", customer_notes=None)
    assert bo.is_builtin_skill(skill)
    assert bo.builtin_skill_locked_fields({"customer_notes": "n", "enabled": False}, skill) == []
    # A whole form re-sent with its stored values is not a change.
    assert bo.builtin_skill_locked_fields({"name": "X", "content": "c"}, skill) == []
    assert bo.builtin_skill_locked_fields({"content": "other", "name": "Y"}, skill) == ["content", "name"]
    refusal = bo.builtin_skill_refusal(["content"])
    assert "content is rewritten by each release" in refusal and "customer_notes" in refusal


def test_the_seed_never_writes_the_notes() -> None:
    import inspect

    from app.agents import seed

    assert "customer_notes" not in inspect.getsource(seed._sync_skill_fields)


# --- Slice 3: operator assignments -------------------------------------------


def test_an_operator_assignment_is_recognised_and_writable() -> None:
    agent = _agent()
    own = SimpleNamespace(name="Our weekly digest", operator_added=True, trigger_config={}, is_company_managed=True)
    assert bo.is_operator_assignment(agent, own)
    assert builtin_assignment_write_allowed(agent, own, {"prompt", "trigger_type", "name"})
    assert (
        writable_assignment_error(
            own, agent, _admin(), action="delete", allow_builtin=bo.is_operator_assignment(agent, own)
        )
        is None
    )


def test_a_seeded_assignment_is_never_an_operator_one() -> None:
    agent = _agent()
    seeded = SimpleNamespace(name=SEEDED["name"], operator_added=True, trigger_config={})
    assert not bo.is_operator_assignment(agent, seeded)
    # Its definition stays locked.
    assert not builtin_assignment_write_allowed(agent, seeded, {"prompt"})


def test_an_unmarked_assignment_stays_locked() -> None:
    agent = _agent()
    other = SimpleNamespace(name="Something else", operator_added=False, trigger_config={}, is_company_managed=True)
    assert not bo.is_operator_assignment(agent, other)
    assert not builtin_assignment_write_allowed(agent, other, {"prompt"})
    assert writable_assignment_error(other, agent, _admin(), action="delete") is not None


def test_a_seeded_name_is_refused_for_an_operator_assignment() -> None:
    agent = _agent()
    assert bo.operator_assignment_name_error(agent, SEEDED["name"]) is not None
    assert bo.operator_assignment_name_error(agent, "Our own") is None


def test_creating_on_a_builtin_agent_passes_the_builtin_gate_only() -> None:
    agent = _agent()
    assert writable_agent_error(agent, _admin(), action="add an assignment to") is not None
    assert writable_agent_error(agent, _admin(), action="add an assignment to", allow_builtin=True) is None
    member = SimpleNamespace(id=uuid.uuid4(), is_admin=False, role="member")
    # The company-managed / manage gate still applies.
    assert writable_agent_error(agent, member, action="add an assignment to", allow_builtin=True) is not None


def test_the_seed_stale_pass_keeps_operator_assignments() -> None:
    import inspect

    from app.agents import seed

    source = inspect.getsource(seed.seed_builtin_assignments)
    assert "Assignment.operator_added.is_not(True)" in source
