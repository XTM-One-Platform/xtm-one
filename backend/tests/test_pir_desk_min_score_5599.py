"""#5599: the PIR desk files an entity only at or above the PIR's own minimum score.

The trigger derives each PIR's threshold (``pir_thresholds`` from ``pir_min_scores``,
``services/opencti_trigger_provisioning.py``), but the seeded triage persona used a fixed
50 and the orchestrator filed every match marked ``file_in_case``. Both personas now read
the PIR's own minimum, keep 50 only for a PIR with none, and treat a below-minimum filing
as an explicit exception the draft card lists apart.
"""

from __future__ import annotations

import pathlib

from app.agents.opencti_pir_desk import ORCHESTRATOR, TRIAGE_ANALYST

_PERSONAS = pathlib.Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"


def _read(slug: str) -> str:
    return (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8")


def test_the_triage_analyst_files_at_the_pirs_own_minimum() -> None:
    persona = _read(TRIAGE_ANALYST)
    assert "50 or more" not in persona
    step = next(line for line in persona.splitlines() if line.startswith("4. Set `file_in_case`"))
    assert "PIR's own minimum score" in step
    section = persona.split("## The PIR's minimum score", 1)[1].split("\n## ", 1)[0]
    assert "pir_thresholds" in section
    assert "pir_min_scores" in section
    assert "Only a PIR with no minimum of its own in either uses 50" in section
    assert "`file_in_case: false`, even by one point" in section
    assert "Exception below the PIR minimum" in section


def test_the_orchestrator_checks_the_score_before_filing() -> None:
    persona = _read(ORCHESTRATOR)
    step = next(line for line in persona.splitlines() if line.startswith("2. **File**"))
    assert "never trust `file_in_case` alone" in step
    assert "pir_thresholds" in step
    assert "below the PIR minimum: ENTITY SCORE/MIN" in step
    assert "Exception below the PIR minimum" in step
