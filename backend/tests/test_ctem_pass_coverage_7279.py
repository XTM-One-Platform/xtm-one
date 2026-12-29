# SPDX-License-Identifier: Apache-2.0

"""#7279: what a passed check names, and what its writer is told of the devices it left out (pure)."""

from __future__ import annotations

import uuid
from typing import Any

from app.services import ctem_case_check_evidence as evidence
from app.services import ctem_device_case_fold_repair as repair
from app.services.ctem.cases import pass_coverage


def _pass(*names: str, **over: Any) -> dict[str, Any]:
    versions = [{"asset": n, "product": "", "version": "1"} for n in names]
    return {"provider": "p", "ref": "r", "result": "passed", "running_versions": versions, **over}


def test_the_names_the_stored_rows_lost_are_kept_once() -> None:
    raw = [{"asset": "a", "version": "1"}, {"asset": " B ", "version": ""}, {"asset": "b"}, "junk", {"version": "2"}]
    assert pass_coverage.dropped_names(raw, ["c", "a"], _pass("a", run_order=["a"])) == ["B", "c"]


def test_a_run_order_alone_names_no_device_for_sure() -> None:
    assert not pass_coverage.names_a_device({"run_order": ["Laptops"]})
    assert pass_coverage.names_a_device({"assets": [{"asset_id": "1", "name": "a"}]})
    assert pass_coverage.names_a_device(_pass("a")) and pass_coverage.names_a_device({"checked_assets": ["a"]})


def test_a_long_list_is_counted_and_an_unread_one_is_said() -> None:
    left = pass_coverage.left_open([f"h{n:02}" for n in range(25)], held=True)
    assert len(left["devices"]) == pass_coverage.SHOWN and pass_coverage.device_list(left).endswith("h19 and 5 more")
    assert "stays open" in pass_coverage.answer(left)["note"]
    unread = {**pass_coverage.left_open((), held=True), "unread": True}
    assert "could not be read" in pass_coverage.history_line(unread)
    assert "same pass again" in pass_coverage.answer(unread)["note"]


def test_a_pass_that_closed_nothing_speaks_for_the_devices_it_names_only() -> None:
    held = _pass("a", scope="case_assets", asset_count=2, left_open=pass_coverage.left_open(["b"], held=True))
    assert evidence.covers(held, {"name": "a"}, total=2, case_names=["a", "b"]) == "named"
    assert evidence.covers(held, {"name": "b"}, total=2, case_names=["a", "b"]) is None
    closed = {k: v for k, v in held.items() if k != "left_open"}
    assert evidence.covers(closed, {"name": "b"}, total=2, case_names=["a", "b"]) == "all"


def test_the_note_of_an_accepted_device_names_its_flaws() -> None:
    case = uuid.uuid4()
    note = repair.accepted_note("lap", case, ["CVE-2026-1"])
    assert "for CVE-2026-1 only" in note and "still to be checked" in note and "never asked" not in note
    assert "and 2 more only" in repair.accepted_note("lap", case, [f"CVE-2026-{n}" for n in range(12)])
    assert "what that case is about" in repair.accepted_note("lap", case, [])
