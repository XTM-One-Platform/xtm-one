# SPDX-License-Identifier: Apache-2.0

"""#6449: the gaps closed by a re-test are counted on one named counter, and the old keys are folded into it.

The persona required a counter it never named, so runs split it over four keys of the desk state and none
held the total.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import openaev_detection_desk as desk
from app.services import detection_desk_gap_reconcile as rec
from app.services.shared_state import apply_list_ops

_PERSONAS = Path(desk.__file__).parent / "seed_data" / "agent_persona"
_COUNTER = f"{desk.COUNTERS}.{desk.CLOSED_BY_RETEST}"


def _persona(slug: str) -> str:
    return (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8")


def _state_step(slug: str) -> str:
    return next(line for line in _persona(slug).splitlines() if ". **State**" in line)


def _split_state() -> dict[str, Any]:
    return {
        desk.OPEN_GAPS: [],
        "closed_by_retest_count": 5,
        "closed_by_retest": 5,
        "counters": {"gaps_closed_by_retest": 11, "closed_by_retest": 1, "launches": 4},
    }


def test_step_7_names_the_one_closure_counter() -> None:
    step = _state_step(desk.ORCHESTRATOR)
    assert _COUNTER == "counters.gaps_closed_by_retest"
    assert f'`increment_json` `{{"{_COUNTER}": 1}}`' in step
    assert "in the same `set_shared_state` call" in step
    assert "bumps a counter" not in step
    # No other closure counter is named anywhere in the persona or the prompts' write rule.
    for text in (_persona(desk.ORCHESTRATOR), desk.OPEN_GAPS_RULE):
        assert _COUNTER in text
        assert "closed_by_retest" not in text.replace(desk.CLOSED_BY_RETEST, "")


def test_every_prompt_that_closes_a_gap_carries_the_counter() -> None:
    prompts = {a["name"]: a["prompt"] for a in desk.DETECTION_DESK_ASSIGNMENTS}
    for name in ("Simulation finished", "Re-test due", "Weekly validation plan"):
        assert f'increment_json {{"{_COUNTER}": 1}}' in prompts[name], name


def test_the_agent_fix_proposals_have_a_name_a_bound_and_an_archive() -> None:
    step = _state_step(desk.ORCHESTRATOR)
    assert f'`keep_last_json` `{{"{desk.PROPOSALS}": {desk.PROPOSALS_KEEP_LAST}}}`' in step
    assert f"`archive_key` `{desk.PROPOSALS_ARCHIVE_KEY}` and `archive_evict` `true`" in step
    remediate = next(line for line in _persona(desk.ORCHESTRATOR).splitlines() if line.startswith("5. **Remediate**"))
    assert f"`{desk.PROPOSALS}` list" in remediate


@pytest.mark.parametrize("slug", ["ctem-ai-security-orchestrator", "ctem-third-party-risk-orchestrator"])
def test_the_case_fleets_name_their_closed_case_counter(slug: str) -> None:
    step = _state_step(slug)
    assert '`increment_json` `{"counters.cases_closed": 1}`' in step
    assert "bumps the counters" not in step


def test_the_four_keys_fold_into_one_and_a_second_pass_changes_nothing() -> None:
    state = _split_state()
    value, folded = rec.fold_closure_counters(state)
    assert value == {desk.OPEN_GAPS: [], "counters": {"gaps_closed_by_retest": 22, "launches": 4}}
    assert folded == 3
    assert rec.fold_closure_counters(value) == (value, 0)
    # The stored value is not mutated in place, else the pass would see no change to write.
    assert state == _split_state()


@pytest.mark.parametrize(
    ("state", "expected", "folded"),
    [
        ({}, {}, 0),
        ({"closed_by_retest": 3}, {"counters": {"gaps_closed_by_retest": 3}}, 1),
        ({"closed_by_retest": 3, "counters": None}, {"counters": {"gaps_closed_by_retest": 3}}, 1),
        # What is not a number is no count: it is never dropped.
        ({"closed_by_retest": ["gap"]}, {"closed_by_retest": ["gap"]}, 0),
        ({"closed_by_retest": True}, {"closed_by_retest": True}, 0),
        ({"closed_by_retest": 3, "counters": [1]}, {"closed_by_retest": 3, "counters": [1]}, 0),
        (
            {"closed_by_retest": 3, "counters": {"gaps_closed_by_retest": "many"}},
            {"closed_by_retest": 3, "counters": {"gaps_closed_by_retest": "many"}},
            0,
        ),
    ],
)
def test_the_fold_loses_nothing(state: dict[str, Any], expected: dict[str, Any], folded: int) -> None:
    assert rec.fold_closure_counters(state) == (expected, folded)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """Answers the state row first, then no work item."""

    def __init__(self, row: Any) -> None:
        self._row = row
        self._first = True

    async def execute(self, _query: Any) -> _Result:
        rows = [self._row] if self._first else []
        self._first = False
        return _Result(rows)

    async def flush(self) -> None:
        return None


async def test_the_background_pass_writes_the_fold_once() -> None:
    row = SimpleNamespace(
        key=desk.STATE_KEY,
        value=_split_state(),
        value_updated_at=None,
        workspace_id=None,
        user_id=None,
        owner_agent_id=None,
    )
    counts = await rec.reconcile_state_rows(_Db(row), dry_run=False)  # type: ignore[arg-type]
    assert counts["rows_changed"] == 1 and counts["counters_folded"] == 3
    assert row.value == {desk.OPEN_GAPS: [], "counters": {"gaps_closed_by_retest": 22, "launches": 4}}
    stamped = row.value_updated_at
    assert stamped is not None
    counts = await rec.reconcile_state_rows(_Db(row), dry_run=False)  # type: ignore[arg-type]
    assert counts["rows_changed"] == 0 and counts["counters_folded"] == 0
    assert row.value_updated_at is stamped


def test_the_prescribed_append_bounds_the_proposals() -> None:
    value: dict[str, Any] = {}
    archived: list[Any] = []
    for n in range(50):
        dropped: dict[str, list[Any]] = {}
        value, _ = apply_list_ops(
            value,
            append={desk.PROPOSALS: [{"simulation_id": f"sim-{n}"}]},
            keep_last={desk.PROPOSALS: desk.PROPOSALS_KEEP_LAST},
            guard_trim=True,
            dropped=dropped,
        )
        archived.extend(dropped.get(desk.PROPOSALS, []))
    assert len(value[desk.PROPOSALS]) == desk.PROPOSALS_KEEP_LAST
    assert len(archived) == 50 - desk.PROPOSALS_KEEP_LAST
