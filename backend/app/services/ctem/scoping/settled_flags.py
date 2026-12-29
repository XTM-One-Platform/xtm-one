# SPDX-License-Identifier: Apache-2.0

"""The flags a settled run leaves."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _run_flag(records: list[dict[str, Any]], record: Mapping[str, Any]) -> bool | None:
    """The first ``below_bar_settled`` *records*, oldest first, give the scoring run *record* names (#7177)."""

    def run_of(entry: Mapping[str, Any]) -> str:
        scorer = entry.get("scorer")
        return str((scorer.get("run_id") if isinstance(scorer, Mapping) else None) or "").strip().lower()

    run = run_of(record)
    flags = (r.get("below_bar_settled") for r in records if run and run_of(r) == run)
    return next((flag for flag in flags if isinstance(flag, bool)), None)


def settled_flag(records: list[dict[str, Any]], record: dict[str, Any] | None) -> bool | None:
    """The ``below_bar_settled`` of *record*, else of the newest of *records* with the same score and bar.

    One scoring run has one flag (#7177): the first one *records*, oldest first, give the run a record names holds
    over a later one. A record that names no run is taken as written.
    """
    if record is not None and (first := _run_flag(records, record)) is not None:
        return first
    if record is not None and isinstance(record.get("below_bar_settled"), bool):
        return bool(record["below_bar_settled"])
    for older in reversed(records):
        if not isinstance(older.get("below_bar_settled"), bool):
            continue
        if record is None or (older.get("score"), older.get("bar")) == (record.get("score"), record.get("bar")):
            first = _run_flag(records, older)
            return bool(older["below_bar_settled"]) if first is None else first
    return None
