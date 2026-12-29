# SPDX-License-Identifier: Apache-2.0

"""A device that only left a case's repository scope is never written as gone from the inventory (#3940).

A package case scoped to its repositories (#3891) counts only their assets; the other assets
still running the package are ``same_product_elsewhere``. The running-versions history must
name them as having left the case's scope, not count them among the devices changed below the
fix, and keep "no longer reported by the inventory" for an asset the inventory truly dropped.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_flaw, inventory_rows
from app.services.ctem.assets import case_version_history as history
from app.services.ctem.assets import case_versions as versions

T0 = datetime(2026, 12, 5, 19, 0, tzinfo=UTC)


def _below(version: str = "7.5.24") -> dict[str, Any]:
    return {"versions": [version], "status": "below_fixed", "sources": ["github"]}


def test_five_below_the_fix_to_one_in_scope_names_the_four_as_out_of_scope() -> None:
    """The issue's acceptance test: {A..E} before, devices {A} and B..E elsewhere after."""
    before = {a: _below() for a in ("A", "B", "C", "D", "E")}
    fields = history.event_fields(before, {"A": _below()}, elsewhere=["B", "C", "D", "E"])
    assert fields is not None
    lines = fields["reason"].split("\n")
    assert len(lines) == 4
    for line, asset in zip(lines, ("B", "C", "D", "E"), strict=True):
        assert line == f"{asset}: 7.5.24 (below_fixed) -> absent, {history.LEFT_SCOPE}"
    assert history.GONE not in fields["reason"]
    # A scope change is not counted among the devices changed below the fix.
    assert fields["to_value"] == (
        "4 device(s) left this case's scope, still running the product elsewhere; 1 below the fix -> 1"
    )
    assert json.loads(fields["evidence"])["elsewhere"] == ["B", "C", "D", "E"]


def test_an_asset_gone_from_the_inventory_still_reads_gone() -> None:
    before = {"A": _below(), "B": _below(), "C": _below()}
    fields = history.event_fields(before, {"A": _below()}, elsewhere=["B"])
    assert fields is not None
    lines = fields["reason"].split("\n")
    assert lines == [
        f"B: 7.5.24 (below_fixed) -> absent, {history.LEFT_SCOPE}",
        f"C: 7.5.24 (below_fixed) -> absent, {history.GONE}",
    ]
    assert fields["to_value"] == (
        "1 device(s) changed: 2 below the fix -> 1; "
        "1 device(s) left this case's scope, still running the product elsewhere"
    )


def test_an_upgrade_beside_a_scope_exit_is_counted_alone() -> None:
    before = {"A": _below(), "B": _below()}
    after = {"A": {"versions": ["8.0.2"], "status": "fixed", "sources": ["github"]}}
    fields = history.event_fields(before, after, elsewhere=["B"])
    assert fields is not None
    assert fields["to_value"].startswith("1 device(s) changed: 1 below the fix -> 0; 1 device(s) left")
    assert fields["reason"].split("\n")[0] == "A: 7.5.24 (below_fixed) -> 8.0.2 (fixed), upgraded"


def test_an_asset_back_in_scope_is_not_newly_reported() -> None:
    first = history.event_fields({"A": _below(), "B": _below()}, {"A": _below()}, elsewhere=["B"])
    assert first is not None
    event = SimpleNamespace(kind=history.KIND, at=T0, **first)
    assert history.elsewhere_of(event) == ["B"]
    back = history.event_fields(
        history.snapshot_of(event), {"A": _below(), "B": _below()}, was_elsewhere=history.elsewhere_of(event)
    )
    assert back is not None
    assert back["reason"] == f"B: absent -> 7.5.24 (below_fixed), {history.ENTERED_SCOPE}"
    assert back["to_value"] == "1 device(s) entered this case's scope; 1 below the fix -> 1"


def test_an_old_snapshot_without_scope_data_reads_as_before() -> None:
    """A snapshot recorded before #3940 has no ``elsewhere``: an unscoped diff keeps its wording."""
    legacy = SimpleNamespace(kind=history.KIND, at=T0, evidence=json.dumps({"devices": {"A": _below()}}))
    assert history.elsewhere_of(legacy) == []
    assert history.elsewhere_of(None) == []
    fields = history.event_fields({"A": _below()}, {})
    assert fields is not None
    assert fields["reason"] == f"A: 7.5.24 (below_fixed) -> absent, {history.GONE}"


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_record_reads_the_out_of_scope_assets_of_the_answer() -> None:
    case = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")
    db = _Db()
    snapshot = json.dumps({"devices": {a: _below() for a in ("A", "B", "C", "D", "E")}})
    previous = SimpleNamespace(kind=history.KIND, at=T0, evidence=snapshot, to_value="baseline")
    answer = {"devices": {"A": _below()}, "devices_elsewhere": ["B", "C", "D", "E"]}
    assert await history.record(db, case, answer, [previous], at=T0 + timedelta(hours=1)) is True
    written = db.added[-1]
    assert history.GONE not in written.reason
    assert written.reason.count(history.LEFT_SCOPE) == 4
    # The same state again: nothing to write.
    assert await history.record(db, case, answer, [previous, written], at=T0 + timedelta(hours=2)) is False


class _ScopedDb:
    def begin_nested(self) -> Any:
        return contextlib.AsyncExitStack()


@pytest.mark.asyncio
async def test_a_scoped_read_with_devices_carries_every_out_of_scope_id(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"id-{n:02d}" for n in range(30)]

    async def rows(*_a: Any, **_kw: Any) -> Any:
        return [("", "tar", "7.5.24", "", "tar", ids)], {("", "tar", "7.5.24"): {"github"}}

    async def platforms(*_a: Any) -> dict[str, str | None]:
        return {}

    async def scope(*_a: Any) -> set[str]:
        return {"id-00"}

    monkeypatch.setattr(inventory_rows, "read_rows", rows)
    monkeypatch.setattr(inventory_rows, "read_platforms", platforms)
    monkeypatch.setattr(versions, "_read_scope_ids", scope)
    kwargs: dict[str, Any] = {"product_label": "tar", "fixed_version": "8.0.2", "scope_names": ["acme/repo-a"]}
    org = uuid.uuid4()
    running = await versions.read_running_versions(_ScopedDb(), org, with_devices=True, **kwargs)  # type: ignore[arg-type]
    assert running is not None
    assert list(running["devices"]) == ["id-00"]
    assert running["devices_elsewhere"] == ids[1:]  # uncapped, for the history
    assert running["same_product_elsewhere"]["asset_count"] == 29
    assert len(running["same_product_elsewhere"]["asset_ids"]) == case_flaw.MAX_ROW_ASSET_IDS
    served = await versions.read_running_versions(_ScopedDb(), org, **kwargs)  # type: ignore[arg-type]
    assert served is not None and "devices_elsewhere" not in served
