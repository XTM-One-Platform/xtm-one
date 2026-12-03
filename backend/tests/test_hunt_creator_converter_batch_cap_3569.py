"""#3569: the hunt creator's converter batches finish within its wait budget.

A converter task with 5 behavioural rules, each validated by repeated hunting
queries against tables the tenant does not hold, ran past the parent's 30-minute
wait budget and was cancelled with every rule of the batch. The seeded personas
now cap a converter task at 3 rules, bound validation at 2 hunting queries per
rule, and skip (never retry) a table that does not resolve. Existing built-in
agents take the persona on the next boot (``seed._sync_agent_fields``).
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents, seed
from app.models.agent import Agent

SEED = Path(builtin_agents.__file__).parent / "seed_data"


def _read(*parts: str) -> str:
    return SEED.joinpath(*parts).read_text(encoding="utf-8")


def test_the_hunt_creator_caps_each_converter_task_at_three_rules():
    persona = _read("agent_persona", "opencti-threat-hunt-creator.md")
    assert "at most 3 rules per Detection Rule Converter task on both paths" in persona
    assert "split a larger group into several tasks" in persona
    assert "one task per group of at most 3 rules" in persona
    assert "all spawned in the same response" in persona


def test_the_hunt_creator_spawns_in_waves_within_the_per_run_task_limit():
    from app.core.config import Settings

    persona = _read("agent_persona", "opencti-threat-hunt-creator.md")
    limit = Settings.model_fields["max_concurrent_sub_agent_tasks_per_run"].default
    assert f"Fire tasks in waves of at most {limit}." in persona
    assert f"up to {limit} active tasks (the per-run limit)" in persona
    assert "keep EVERY task ID of every wave" in persona
    assert "Fire ALL tasks at once" not in persona


def test_a_spawn_refused_by_the_per_run_limit_is_retried_bounded_never_dropped():
    persona = _read("agent_persona", "opencti-threat-hunt-creator.md")
    handover = (Path(__file__).resolve().parents[1] / "app" / "services" / "builtin_tools" / "handover.py").read_text(
        encoding="utf-8"
    )
    # The persona quotes the cap refusal the tool really returns.
    assert '"Cannot spawn task: this run already has' in handover
    assert 'a spawn may be refused ("Cannot spawn task", no task ID)' in persona
    # A completed task may still hold its slot: the retry waits, it never
    # re-polls check_task_status as a capacity signal, and it is bounded.
    assert 'pause with `wait(duration="30s")`' in persona
    assert "never re-poll `check_task_status` as a capacity signal" in persona
    assert "at most 3 retries per batch" in persona
    assert "never dropped silently" in persona
    assert '"not converted: per-run task limit"' in persona
    assert "a spawn refused by the limit keeps its batch and is retried after" in persona


def test_the_converter_bounds_its_hunting_queries_and_skips_unresolved_tables():
    persona = _read("agent_persona", "opencti-detection-rule-converter.md")
    assert "at most 2 hunting queries per rule" in persona
    assert "Failed to resolve table" in persona
    assert "never retry it" in persona
    assert "validation skipped: table not available" in persona
    assert "a skipped validation never drops a rule" in persona


def test_the_kql_skill_marks_an_unresolved_table_untested_once():
    skill = _read("skill_content", "cti-kql-writing.md")
    assert '"Failed to resolve table") marks the query "untested" once: never retry it' in skill


def test_a_deployed_built_in_agent_takes_the_updated_persona():
    agent = Agent(name="OpenCTI Threat Hunt Creator", persona="an older persona")
    seed._sync_agent_fields(agent, {"slug": "opencti-threat-hunt-creator", "persona": "opencti-threat-hunt-creator"})
    assert "at most 3 rules per Detection Rule Converter task" in agent.persona
