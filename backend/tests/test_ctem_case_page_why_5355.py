# SPDX-License-Identifier: Apache-2.0
"""#5355: the case page serves each kind of untested technique apart, and one recommended scope.

- A scenario of 21 techniques, 16 playable, 4 disabled for safety, 1 without a payload: the case page
  reads ``techniques_no_payload`` 1 and ``techniques_disabled`` 4, never 5 "without a payload".
- A scenario with no technique disabled keeps ``techniques_no_payload`` equal to the missing ones.
- The figures reach a reader without OpenAEV too (counts only, no name or link).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services.ctem.validation import validation_scenario as scenario_mod

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _rows(raw: dict[str, Any]) -> list[Any]:
    db = _Db()
    scenario_mod.record_scenario(
        cast(Any, db),
        SimpleNamespace(id=uuid.uuid4()),
        {"scenario_id": _SCENARIO_ID, "name": "Ransomware emulation", "url": _URL, **raw},
        actor="agent",
    )
    (row,) = db.added
    row.at = datetime.now(UTC)
    return [row]


def test_disabled_techniques_are_never_counted_as_without_a_payload() -> None:
    rows = _rows(
        {
            "techniques_total": 21,
            "techniques_playable": 16,
            "missing_techniques": ["T1003"],
            "disabled_techniques": ["T1018", "T1021.002", "T1047", "T1053.005"],
        }
    )
    for view in (SimpleNamespace(openaev=True), SimpleNamespace(openaev=False)):
        shown = scenario_mod.scenario_for(rows, view)
        assert shown is not None
        assert shown["techniques_total"] == 21 and shown["techniques_playable"] == 16
        assert shown["techniques_no_payload"] == 1
        assert shown["techniques_disabled"] == 4
        assert shown["techniques_incompatible"] == 0


def test_a_scenario_without_disabled_techniques_counts_its_missing_ones() -> None:
    rows = _rows({"techniques_total": 18, "techniques_playable": 10, "missing_techniques": ["T1003", "T1021.001"]})
    shown = scenario_mod.scenario_for(rows, SimpleNamespace(openaev=True))
    assert shown is not None
    assert shown["techniques_no_payload"] == 8 and shown["techniques_disabled"] == 0
