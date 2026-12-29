# SPDX-License-Identifier: Apache-2.0

"""#7177: a scoring run has one ``below_bar_settled``, the first the case recorded for it.

Before, an agent wrote ``true`` where the scorer had said ``false``, named the same scoring run, and its
not-relevant close passed.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents
from app.services.ctem.cases import relevance_record
from app.services.ctem.scoping import settled_relevance as settled
from tests.test_ctem_case_tools import env  # noqa: F401
from tests.test_ctem_not_relevant_close_decision_6646 import (
    MOBILIZE,
    SETTLED,
    UNSETTLED,
    _ago,
    _CaseDb,
    _close,
    _refused,
    _tool,
)

EVIDENCE = "ctem.scoping-unread"
CLOSES = {"option": "approved_use", "label": "Close as not relevant: approved use"}
FACT = {"option": "approved", "label": "Approved use"}
NOTE = "Verdict scoping: proven not affected."


def _by(run: str | None, figures: dict[str, Any]) -> dict[str, Any]:
    return {**figures, "scorer": {"agent_name": "Threat Relevance Analyst", "run_id": run}}


@pytest.fixture
def unsettled(env: Any) -> Any:  # noqa: F811
    """A case run A scored below the bar, not settled."""
    env.case.state, env.db = "analyzing", _CaseDb(env.case.id)
    env.db.scope("unproven", 5, _by("run-a", UNSETTLED))
    return env


@pytest.mark.parametrize("run", ["run-a", " RUN-A "])
async def test_a_later_record_of_the_same_run_never_settles_it(unsettled: Any, run: str) -> None:
    unsettled.db.scope("proven not affected", 1, _by(run, SETTLED))
    assert "not settled" in await _refused(unsettled)


async def test_the_record_written_with_the_close_never_settles_it(unsettled: Any) -> None:
    assert "not settled" in await _refused(unsettled, note=NOTE, relevance=_by("run-a", SETTLED))


@pytest.mark.parametrize(
    "later", [None, UNSETTLED | {"below_bar_settled": None}, _by("run-a", {"score": 40, "bar": 50})]
)
async def test_a_restated_verdict_never_reads_the_rewritten_flag(unsettled: Any, later: dict[str, Any] | None) -> None:
    """No record, a record with no flag and no run, a record of run A with no flag and another score."""
    unsettled.db.scope("unproven", 2, _by("run-a", SETTLED))
    unsettled.db.scope("unproven", 1, later)
    assert "not settled" in await _refused(unsettled)


@pytest.mark.parametrize("with_the_close", [False, True])
async def test_a_new_scoring_run_brings_its_own_flag(unsettled: Any, with_the_close: bool) -> None:
    scored = _by("run-b", SETTLED)
    if with_the_close:
        assert (await _close(unsettled, note=NOTE, relevance=scored)).state == "resolved"
        return
    unsettled.db.scope("unproven", 1, scored)
    assert (await _close(unsettled)).state == "resolved"


async def test_a_record_naming_no_run_is_taken_as_written(unsettled: Any) -> None:
    unsettled.db.scope("unproven", 1, _by(None, SETTLED))
    assert (await _close(unsettled)).state == "resolved"


async def test_the_close_chosen_on_the_evidence_card_closes(unsettled: Any) -> None:
    item = unsettled.db.answer(EVIDENCE, CLOSES, 1)
    answer = await _tool(unsettled, item)
    assert unsettled.case.state == "resolved", answer


async def test_a_close_chosen_on_other_figures_closes_nothing(unsettled: Any) -> None:
    unsettled.db.answer(EVIDENCE, CLOSES, 2)
    unsettled.db.scope("unproven", 1, _by("run-b", {**UNSETTLED, "score": 48}))
    assert "before the scoping verdict" in await _refused(unsettled)


async def test_the_fact_alone_on_the_evidence_card_closes_nothing(unsettled: Any) -> None:
    item = unsettled.db.answer(EVIDENCE, FACT, 1)
    answer = await _tool(unsettled, item)
    assert "which is not the close" in answer and item in answer and unsettled.case.state == "analyzing"
    assert "not settled" in await _refused(unsettled)


@pytest.mark.parametrize("answered", [None, (EVIDENCE, FACT), (MOBILIZE, FACT)])
async def test_a_person_closes_it_in_every_case(unsettled: Any, answered: tuple[str, dict[str, Any]] | None) -> None:
    unsettled.db.scope("proven not affected", 2, _by("run-a", SETTLED))
    if answered:
        unsettled.db.answer(*answered, 1)
    assert (await _close(unsettled, actor_kind="user")).resolution_kind == "not_relevant"


@pytest.mark.parametrize(("run", "flag"), [("run-a", False), ("run-b", True)])
async def test_the_settled_record_follows(run: str, flag: bool) -> None:
    """What holds the later signals of the closed case reads the same flag."""
    newest_first = [
        SimpleNamespace(
            evidence=json.dumps(relevance_record.relevance_record(_by(name, figures))), from_value=None, at=_ago(hours)
        )
        for name, figures, hours in ((run, SETTLED, 1), ("run-a", UNSETTLED, 5))
    ]

    class _Db:
        async def execute(self, _query: object) -> Any:
            return SimpleNamespace(scalars=lambda: newest_first)

    record = await settled.settled_record(_Db(), SimpleNamespace(id="case"))  # type: ignore[arg-type]
    assert record is not None and record["below_bar_settled"] is flag


def test_the_loop_asks_once_and_copies_the_flag() -> None:
    root = Path(builtin_agents.__file__).parent / "seed_data" / "agent_persona"
    loop_text = (root / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    relevance = loop_text.split("1. **Relevance.**", 1)[1].split("2. **Review", 1)[0]
    assert "its card offers the close as one of its options" in relevance
    assert CLOSES["label"] in relevance
    assert "copy it as returned, never change it after an answer" in relevance
