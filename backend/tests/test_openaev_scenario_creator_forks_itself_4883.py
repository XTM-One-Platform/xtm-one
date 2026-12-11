"""The Scenario Creator forks an existing action itself (#4883).

The Payload Creator's arsenal tool refuses ``fork`` and ``duplicate`` on every
engagement (``_OPENAEV_ADVISORY_FORBIDDEN_ARSENAL_ACTIONS``), so a Scenario
Creator that asked it "for a fork with a cleanup command" got an ORIGINAL
replica of the source command instead: no ``ai-fork-src`` lineage, a new
unlinked copy on every build. The Scenario Creator is the orchestrator of its
flow and calls the atomic ``fork`` itself; the Payload Creator only recommends
a fork by id.
"""

from __future__ import annotations

from pathlib import Path

from app.services.builtin_tools.filtering import (
    _OPENAEV_ADVISORY_FORBIDDEN_ARSENAL_ACTIONS,
    is_openaev_arsenal_advisory_agent,
)

_PERSONAS = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"


def _read(name: str) -> str:
    return (_PERSONAS / name).read_text(encoding="utf-8")


def test_scenario_creator_never_asks_the_payload_creator_to_fork() -> None:
    text = _read("openaev-scenario-creator.md")
    assert "ask the Payload Creator ONCE for a fork" not in text
    assert "fork it YOURSELF" in text
    assert 'manage_openaev_threat_arsenal(action="fork", action_id=SOURCE_ID, cleanup_command=' in text
    assert 'manage_openaev_threat_arsenal(action="fork", action_id=SOURCE_ID, findings=' in text
    assert "never through the Payload Creator" in text
    assert "never update the shared original" in text.lower()
    assert 'If `decision` is `"fork"`: fork its `fork_source_id` yourself' in text


def test_payload_creator_answers_a_fork_request_with_a_fork_decision() -> None:
    text = _read("openaev-payload-creator.md")
    assert "**Asked for a fork**" in text
    assert "Never `create` a copy of an existing action's command" in text
    assert "never `create` an action whose command copies an existing action's command" in text
    assert "the Scenario Creator" in text


def test_the_fork_stays_out_of_the_payload_creator_and_open_to_the_scenario_creator() -> None:
    assert {"fork", "duplicate"} <= _OPENAEV_ADVISORY_FORBIDDEN_ARSENAL_ACTIONS
    assert is_openaev_arsenal_advisory_agent("openaev-payload-creator", is_builtin=True)
    assert not is_openaev_arsenal_advisory_agent("openaev-scenario-creator", is_builtin=True)
