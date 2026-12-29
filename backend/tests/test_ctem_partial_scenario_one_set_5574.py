# SPDX-License-Identifier: Apache-2.0

"""#5574: a partial-scenario validation counts played and not tested on one set, of its own launch.

The count printed is the length of the untested list; a reference that matches no launch window reads
the played set as unknown instead of the newest window of another launch; an inject id a caller lists
as not tested stands for its techniques, and an unknown id is never stored raw.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.services.ctem.cases import exposure_paths, validation_record
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.ctem.validation import validation_window as window_mod

_SCENARIO_ID = "5c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"
_NOW = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
#: The scenario's 21 techniques.
_TECHNIQUES = [f"T{1000 + i}" for i in range(21)]


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _scenario() -> Any:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {
            "scenario_id": _SCENARIO_ID,
            "techniques_total": 21,
            "techniques_playable": 18,
            "missing_techniques": _TECHNIQUES[18:],
        },
        actor="agent",
    )
    (row,) = db.added
    row.at = _NOW - timedelta(hours=2)
    return row


def _injects(techniques: list[str], prefix: str) -> list[dict[str, Any]]:
    return [{"id": f"{prefix}-{uuid.uuid4()}".upper(), "techniques": [t]} for t in techniques]


def _window(simulation_id: str, injects: list[dict[str, Any]], *, at: datetime) -> Any:
    evidence = {
        "simulation_id": simulation_id,
        "scenario_id": _SCENARIO_ID,
        "launched_scenario_id": _SCENARIO_ID,
        "injects": injects,
        "techniques": sorted({t for i in injects for t in i["techniques"]}),
        "plan_techniques": _TECHNIQUES[:18],
    }
    return SimpleNamespace(
        kind=window_mod.HISTORY_KIND, at=at, issue=f"openaev:{simulation_id}", evidence=json.dumps(evidence)
    )


def _history() -> tuple[list[Any], list[dict[str, Any]]]:
    # An earlier launch of 17 injects (18 techniques), then the approved-subset launch of 7 injects.
    earlier = _injects(_TECHNIQUES[:17], "old")
    earlier[0]["techniques"] = [_TECHNIQUES[0], _TECHNIQUES[17]]
    subset = _injects(_TECHNIQUES[:7], "new")
    return [
        _scenario(),
        _window("sim-17", earlier, at=_NOW - timedelta(hours=1)),
        _window("sim-7", subset, at=_NOW - timedelta(minutes=30)),
    ], subset


def _count(note: str) -> int:
    found = re.search(r"not tested: (\d+)", note)
    assert found is not None, note
    return int(found.group(1))


def test_the_seven_inject_launch_counts_its_own_techniques_and_the_count_is_the_list() -> None:
    history, _ = _history()
    # The 7-inject launch is not the newest window when ordered by the earlier one: read by its id.
    history[1].at, history[2].at = history[2].at, history[1].at
    partial = scenario_mod.partial_validation(history, "sim-7")
    assert partial is not None
    assert partial["played"] == 7
    assert partial["ids"] == _TECHNIQUES[7:]
    assert _count(partial["note"]) == len(partial["ids"]) == 14
    assert partial["total"] == 21
    assert "7 of 21 techniques played (launch sim-7)" in partial["note"]
    assert partial["conclusive"] is False


def test_a_ref_matching_no_window_never_borrows_another_launch() -> None:
    history, _ = _history()
    partial = scenario_mod.partial_validation(history, "case-ref-free-text")
    assert partial is not None
    assert partial["played"] is None and "played set unknown" in partial["note"]
    # No played count of another launch (sim-17 played 18 techniques); the #5529 playability clause
    # ("the scenario could play 18 of 21") is the scenario's, not a launch's, and stays.
    assert "techniques played" not in partial["note"] and "(launch sim-" not in partial["note"]
    assert "could play 18 of 21 techniques" in partial["note"]
    assert partial["conclusive"] is False
    assert scenario_mod.launch_of(history, "case-ref-free-text") is None


def test_the_launched_scenario_id_matches_when_no_simulation_does() -> None:
    history, _ = _history()
    launch = scenario_mod.launch_of(history, _SCENARIO_ID.upper())
    assert launch is not None and launch["simulation_id"] == "sim-7"


def test_inject_ids_the_caller_lists_map_to_their_techniques_and_unknown_ids_drop() -> None:
    history, subset = _history()
    given = [subset[0]["id"].upper(), subset[1]["id"].lower(), "t1059.001", "CVE-2024-3400", "not-an-id"]
    mapped = scenario_mod.untested_of(history, "sim-7", given)
    assert mapped == [_TECHNIQUES[0], _TECHNIQUES[1], "T1059.001", "CVE-2024-3400"]
    assert not any(subset[0]["id"].lower() in m.lower() for m in mapped)


def test_listed_ids_dropped_with_no_window_are_counted() -> None:
    history, subset = _history()
    given = [subset[0]["id"], "not-an-id", "T1003"]
    # A ref with no recorded window maps no inject id: both non-technique ids are dropped and counted.
    assert scenario_mod.untested_of(history, "case-ref-free-text", given) == ["T1003"]
    assert scenario_mod.unmapped_count(history, "case-ref-free-text", given) == 2
    assert scenario_mod.unmapped_count(history, "sim-7", given) == 1
    assert scenario_mod.unmapped_count(history, "sim-7", None) == 0


def test_the_partial_entry_keeps_technique_ids_only() -> None:
    raw = ["T1003", "0F6A3C2E-1B2D-4C5E-9F80-1A2B3C4D5E6F", "T1021.002"]
    kept = [t for t in validation_record._untested_ids(raw) if exposure_paths.TECHNIQUE_ID.match(t.upper())]
    assert kept == ["T1003", "T1021.002"]


@pytest.mark.parametrize("ref", ["sim-7", "SIM-7"])
def test_the_simulation_id_matches_case_insensitively(ref: str) -> None:
    history, _ = _history()
    launch = scenario_mod.launch_of(history, ref)
    assert launch is not None and launch["simulation_id"] == "sim-7"
