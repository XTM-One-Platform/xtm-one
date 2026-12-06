# SPDX-License-Identifier: Apache-2.0

"""Running-versions history entries written before scope tracking (#3971, follow-up of #3940).

Events written before #3959 are never rewritten: a scoped case serves the ones that name a device
gone from the inventory with ``legacy_wording`` and a note, and the first recompute after the
deploy records the assets outside the scope even when no device moved, so a later re-entry reads
as entering the case's scope.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_version_history as history

T0 = datetime(2026, 12, 5, 19, 0, tzinfo=UTC)
CASE = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")


def _below(version: str = "7.5.24") -> dict[str, Any]:
    return {"versions": [version], "status": "below_fixed", "sources": ["github"]}


def _legacy_event(at: datetime = T0) -> SimpleNamespace:
    """A pre-#3959 event: B left the scope and was written as gone; no ``elsewhere`` key."""
    change = {"asset_id": "B", "before": _below(), "after": None, "reason": history.GONE}
    evidence = {"devices": {"A": _below()}, "changes": [change], "more_changes": 0}
    return SimpleNamespace(
        kind=history.KIND,
        at=at,
        to_value="1 device(s) changed: 2 below the fix -> 1",
        reason=f"B: 7.5.24 (below_fixed) -> absent, {history.GONE}",
        evidence=json.dumps(evidence),
    )


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _as_event(row: Any) -> SimpleNamespace:
    return SimpleNamespace(kind=row.kind, at=row.at, to_value=row.to_value, reason=row.reason, evidence=row.evidence)


@pytest.mark.asyncio
async def test_a_legacy_event_of_a_scoped_case_is_served_with_the_marker() -> None:
    db = _Db()
    legacy = _legacy_event()
    answer = {"devices": {"A": _below()}, "devices_elsewhere": ["B"]}
    assert await history.record(db, CASE, answer, [legacy], at=T0 + timedelta(hours=1)) is True
    baseline = _as_event(db.added[-1])
    served = history.history_of([legacy, baseline])
    assert [e["summary"] for e in served] == [
        "scope baseline: 1 device(s) run the product outside this case's scope",
        legacy.to_value,
    ]
    assert "legacy_wording" not in served[0] and "note" not in served[0]
    assert served[1]["legacy_wording"] is True
    assert served[1]["note"] == history.LEGACY_NOTE
    assert served[1]["changes"][0]["reason"] == history.GONE  # never rewritten


@pytest.mark.asyncio
async def test_a_re_entry_after_a_legacy_event_reads_as_a_scope_entry() -> None:
    db = _Db()
    events: list[Any] = [_legacy_event()]
    unchanged = {"devices": {"A": _below()}, "devices_elsewhere": ["B"]}
    assert await history.record(db, CASE, unchanged, events, at=T0 + timedelta(hours=1)) is True
    events.append(_as_event(db.added[-1]))
    # Once the baseline is written, the same state writes nothing more.
    assert await history.record(db, CASE, unchanged, events, at=T0 + timedelta(hours=2)) is False
    back = {"devices": {"A": _below(), "B": _below()}}
    assert await history.record(db, CASE, back, events, at=T0 + timedelta(hours=3)) is True
    written = db.added[-1]
    assert written.reason == f"B: absent -> 7.5.24 (below_fixed), {history.ENTERED_SCOPE}"
    assert "newly reported by the inventory" not in written.reason


@pytest.mark.asyncio
async def test_an_asset_truly_dropped_then_reported_again_is_newly_reported() -> None:
    db = _Db()
    events: list[Any] = [_legacy_event()]
    # The inventory reports nothing outside the scope: no baseline, B is truly gone.
    assert await history.record(db, CASE, {"devices": {"A": _below()}}, events, at=T0 + timedelta(hours=1)) is False
    back = {"devices": {"A": _below(), "B": _below()}}
    assert await history.record(db, CASE, back, events, at=T0 + timedelta(hours=2)) is True
    assert db.added[-1].reason == "B: absent -> 7.5.24 (below_fixed), newly reported by the inventory"


def test_an_unscoped_case_keeps_its_old_entries_unmarked() -> None:
    """No event of the case ever recorded an asset outside a scope: nothing is flagged."""
    post_fix = history.event_fields({"A": _below()}, {})
    assert post_fix is not None
    later = SimpleNamespace(kind=history.KIND, at=T0 + timedelta(hours=1), **post_fix)
    served = history.history_of([_legacy_event(), later])
    assert all("legacy_wording" not in e for e in served)
    assert json.loads(post_fix["evidence"])["elsewhere"] == []


def test_a_post_fix_gone_line_on_a_scoped_case_is_not_flagged() -> None:
    fields = history.event_fields({"A": _below(), "B": _below(), "C": _below()}, {"A": _below()}, elsewhere=["B"])
    assert fields is not None
    event = SimpleNamespace(kind=history.KIND, at=T0, **fields)
    (served,) = history.history_of([event])
    assert history.GONE in fields["reason"]
    assert "legacy_wording" not in served


def test_a_scope_baseline_needs_a_legacy_previous_event_and_assets_outside() -> None:
    devices = {"A": _below()}
    assert history.event_fields(devices, devices, elsewhere=["B"]) is None
    assert history.event_fields(devices, devices, scope_baseline=True) is None
    fields = history.event_fields(devices, devices, elsewhere=["B"], scope_baseline=True)
    assert fields is not None and fields["reason"] == ""
    assert json.loads(fields["evidence"])["elsewhere"] == ["B"]
