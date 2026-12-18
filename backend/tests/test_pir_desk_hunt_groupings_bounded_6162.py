"""#6162: the PIR desk bounds the lists under each PIR in its shared state entry.

#4987 bounded the top-level lists (``answers``, ``triage_runs``) and #5167 moved the
per-PIR lists to list operations under their path, but ``pirs.<pir>.hunt_groupings``
gained one Grouping id per hunt package and was never trimmed: the entry passed the
32,768 soft limit again, and the ``size_warning`` named only ``pirs``, which no
top-level ``keep_last_json`` can bound. Step 7 now bounds every append to
``hunt_groupings`` and ``hunt_draft_ids`` under the PIR's path with ``keep_last_json``,
an ``archive_key`` and ``archive_evict``, removes a Grouping id once its draft is
validated or discarded, and the warning names the longest nested list and its path.
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from app.agents.opencti_pir_desk import ORCHESTRATOR, STATE_KEY
from app.core.config import settings
from app.services.shared_state import (
    apply_list_ops,
    largest_nested_list,
    size_limit_refusal,
    size_warning,
    value_size,
)

_PERSONA = (
    pathlib.Path(__file__).resolve().parents[1]
    / "app"
    / "agents"
    / "seed_data"
    / "agent_persona"
    / f"{ORCHESTRATOR}.md"
)

_GROUPINGS_KEEP = 20
_GROUPINGS_ARCHIVE = f"{STATE_KEY}:groupings-archive"


def _state_step() -> str:
    persona = _PERSONA.read_text(encoding="utf-8")
    return next(line for line in persona.splitlines() if line.startswith("7. **State**"))


# ── the seeded persona ─────────────────────────────────────────────────────


def test_step_7_bounds_the_lists_under_a_pir_with_keep_last_archive_and_evict() -> None:
    step = _state_step()
    assert "every append to `hunt_groupings` or `hunt_draft_ids` passes" in step
    assert "in the same write and under the same `path` `pirs.PIR_ID`" in step
    assert f'`keep_last_json` `{{"hunt_groupings": {_GROUPINGS_KEEP}}}`' in step
    assert f'`{{"hunt_draft_ids": {_GROUPINGS_KEEP}}}`' in step
    assert f"`archive_key` `{_GROUPINGS_ARCHIVE}` and `archive_evict` `true`" in step
    assert "keep that bound above the Groupings still under decision" in step


def test_step_7_removes_a_grouping_once_its_draft_is_decided() -> None:
    step = _state_step()
    assert "once the draft of a Grouping is validated or discarded" in step
    assert "`remove_json` its Grouping id and draft id under the same `path`" in step


def test_step_7_keeps_the_rules_of_4987_and_5167() -> None:
    step = _state_step()
    assert '`keep_last_json` `{"answers": 50}`' in step
    assert '`keep_last_json` `{"triage_runs": 30}`' in step
    assert "changes only with `append_json`, `remove_json` or `update_json` under the `path`" in step


# ── replay: 300 hunt packages under one PIR ────────────────────────────────


def _uuid(prefix: str, n: int) -> str:
    return f"{prefix}--{n:08d}-0000-4000-8000-000000000000"


def _entry() -> dict[str, Any]:
    """6 PIRs with case and draft ids, answers and triage runs at their bounds."""
    return {
        "pirs": {
            f"pir-{i}": {
                "case_id": _uuid("case", i),
                "draft_id": _uuid("draft", i),
                "hunt_groupings": [],
                "hunt_draft_ids": [],
            }
            for i in range(6)
        },
        "answers": [{"pir": f"pir-{i % 6}", "week": i, "summary": "x" * 150} for i in range(50)],
        "triage_runs": [
            {
                "run": _uuid("run", n),
                "at": f"2026-12-18T{n % 24:02d}:00:00Z",
                "matched_pirs": ["pir-0", "pir-1"],
                "filed": 1,
            }
            for n in range(30)
        ],
        "counters": {"entities_filed": 0, "approval_items": 0},
    }


def test_300_hunt_package_appends_under_one_pir_stay_under_the_soft_limit() -> None:
    value = _entry()
    archive: list[Any] = []
    for n in range(300):
        pir = value["pirs"]["pir-0"]
        dropped: dict[str, list[Any]] = {}
        pir, _ = apply_list_ops(
            pir,
            append={"hunt_groupings": [_uuid("grouping", n)], "hunt_draft_ids": [_uuid("draft-h", n)]},
            keep_last={"hunt_groupings": _GROUPINGS_KEEP, "hunt_draft_ids": _GROUPINGS_KEEP},
            guard_trim=True,
            dropped=dropped,
        )
        value["pirs"]["pir-0"] = pir
        archive.extend(dropped.get("hunt_groupings", []))
        assert size_warning(value) is None, f"append {n}: {size_warning(value)}"

    assert value_size(value) < settings.shared_state_value_soft_limit_chars
    assert value["pirs"]["pir-0"]["hunt_groupings"] == [_uuid("grouping", n) for n in range(280, 300)]
    assert archive == [_uuid("grouping", n) for n in range(280)]


def test_a_decided_grouping_leaves_the_list() -> None:
    pir = {"hunt_groupings": ["g1", "g2", "g3"], "hunt_draft_ids": ["d1", "d2", "d3"]}
    dropped: dict[str, list[Any]] = {}
    pir, _ = apply_list_ops(pir, remove={"hunt_groupings": ["g2"], "hunt_draft_ids": ["d2"]}, dropped=dropped)
    assert pir == {"hunt_groupings": ["g1", "g3"], "hunt_draft_ids": ["d1", "d3"]}
    assert dropped == {"hunt_groupings": ["g2"], "hunt_draft_ids": ["d2"]}


# ── the warning names the nested list ──────────────────────────────────────


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> Callable[[int, int], None]:
    def _set(soft: int, hard: int) -> None:
        monkeypatch.setattr(settings, "shared_state_value_soft_limit_chars", soft)
        monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", hard)

    return _set


def _observed() -> dict[str, Any]:
    # The entry of the issue: pirs dominates, most of it one PIR's hunt_groupings.
    value = _entry()
    value["pirs"]["pir-3"]["hunt_groupings"] = [_uuid("grouping", n) for n in range(400)]
    return value


def test_largest_nested_list_finds_the_hunt_groupings_of_one_pir() -> None:
    found = largest_nested_list(_observed())
    assert found is not None
    path, chars, items = found
    assert path == "pirs.pir-3.hunt_groupings"
    assert items == 400
    assert chars == value_size(_observed()["pirs"]["pir-3"]["hunt_groupings"])


def test_no_nested_list_is_named_when_a_top_level_list_dominates() -> None:
    value = {"runs": [{"n": i, "text": "x" * 20} for i in range(10)], "pirs": {"p": {"l": [1]}}}
    assert largest_nested_list(value) is None


def test_size_warning_names_the_nested_list_and_its_path(limits: Callable[[int, int], None]) -> None:
    limits(1000, 0)
    warning = size_warning(_observed())
    assert warning is not None
    assert "pirs " in warning
    assert "The longest nested list is pirs.pir-3.hunt_groupings" in warning
    assert "400 items" in warning
    assert "path 'pirs.pir-3'" in warning
    assert 'keep_last_json {"hunt_groupings": N}' in warning


def test_size_warning_of_a_top_level_list_is_unchanged(limits: Callable[[int, int], None]) -> None:
    limits(100, 0)
    warning = size_warning({"runs": [{"n": i, "text": "x" * 20} for i in range(10)], "small": 1})
    assert warning is not None
    assert "nested list" not in warning
    assert warning.endswith("remove_json the terminal items")


def test_the_hard_limit_refusal_names_the_nested_list(limits: Callable[[int, int], None]) -> None:
    limits(0, 1000)
    refusal = size_limit_refusal(0, _observed())
    assert refusal is not None
    assert "The longest nested list is pirs.pir-3.hunt_groupings" in refusal
    assert "nothing was written." in refusal
