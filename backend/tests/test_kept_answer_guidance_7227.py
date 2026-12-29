# SPDX-License-Identifier: Apache-2.0

"""Every text an agent reads before it writes a ``keeps_waiting`` option says what the flag does (#7227).

The flag records the answer and starts nothing. The "Loop reminder due" prompt relied on the answer
starting a run, and the ``ask`` parameter named the flag without a word on it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents import builtin_agents as ba
from app.services.builtin_tools.work_items import _BLOCKED_WHY_SCHEMA

_SKILL = Path(ba.__file__).parent / "seed_data" / "skill_content" / "fleet-design-practices.md"


def test_the_ask_parameter_says_nothing_runs_after_a_kept_answer() -> None:
    description = _BLOCKED_WHY_SCHEMA["ask"]["description"]
    assert "keeps_waiting: the answer is recorded and nothing runs" in description
    assert "omit it when the effect promises later work" in description


def test_the_stale_ticket_keep_waiting_option_is_an_ordinary_one() -> None:
    (reminder,) = [a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == ba.CTEM_LOOP_REMINDER]
    prompt = str(reminder["prompt"])
    assert "'keep waiting' option is an ordinary option, never with keeps_waiting" in prompt
    assert "its answer starts the run that arms the reminder at `next_check_at`" in prompt


@pytest.mark.parametrize("name", ["CTEM_F1_CASE_ASSIGNMENT", "CTEM_F2_CASE_ASSIGNMENT"])
def test_the_stalled_run_applies_the_recorded_answer(name: str) -> None:
    prompt = str(getattr(ba, name)["prompt"])
    stalled = prompt.split("On ctem_case.stalled", 1)[1].split("On ctem_case.retargeted", 1)[0]
    assert "when payload.answer holds the person's answer" in stalled
    assert "apply that answer now" in stalled and "complete that item" in stalled
    assert "never ask the question again" in stalled


def test_the_fleet_skill_names_the_exception() -> None:
    section = _SKILL.read_text(encoding="utf-8").split("## 7. Decisions to people", 1)[1].split("\n## ", 1)[0]
    assert "an option with `keeps_waiting` true records the answer and nothing runs" in section
    assert "Leave it out when the option's effect promises any later work" in section
