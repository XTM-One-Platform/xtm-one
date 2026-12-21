# SPDX-License-Identifier: Apache-2.0

"""A case whose table names no device never reads closable; the gate's matched devices are carried (#6414).

Shape read on ctem.one (fake names): a credential-access case opened from a software-subject signal whose
gate reconcile matched four devices by name was served with an empty ``asset_table`` and a ``closing``
block saying "Every device is fixed ... the case closes at its next check": an empty set read as fixed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_asset_table as table

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
DEVICES = ["lapt-ana", "lapt-ben", "lapt-cy", "desk-dee"]


def _decision(names: list[str]) -> dict[str, Any]:
    hops = [{"asset": n, "primary_asset_key": "pa:source-code", "relation": "name", "rule": "name"} for n in names]
    return {"reconcile": {"assets": [], "primary_assets": hops, "primary_assets_total": len(hops)}, "scope": None}


def test_closing_an_empty_set_is_never_closable() -> None:
    out = table.closing([])
    assert out["closable"] is False
    assert out["blockers"] == [table.NO_DEVICE_BLOCKER]
    assert not out["text"].startswith("Every device is fixed")
    assert out["decision"] == table.NO_DEVICE_DECISION


def test_an_empty_set_with_devices_known_by_id_only_keeps_its_own_blocker() -> None:
    out = table.closing([], ids_only=2)
    assert out["closable"] is False
    assert out["blockers"] == ["2 devices with no data"]
    assert table.NO_DEVICE_BLOCKER not in out["blockers"]


def test_the_gate_assets_are_every_matched_name_proven_or_not() -> None:
    decision = _decision(DEVICES)
    decision["reconcile"]["assets"] = ["lapt-ana"]
    decision["scope"] = {"sources": [{"chain": [{"asset": "srv-eve"}, {"asset": "openaev finding abc"}]}]}
    assert table.gate_assets(decision) == [*DEVICES, "srv-eve"]
    assert table.gate_assets(None) == []
    assert table.gate_assets({"reconcile": "broken"}) == []


def test_the_gate_matched_devices_are_carried_inferred_and_keep_the_case_open() -> None:
    inferred = [{"name": n, "inferred": True} for n in DEVICES]
    out = table.fold(affected={"assets": [], "inferred_assets": inferred}, findings=[], now=NOW)
    assert out["total"] == len(DEVICES)
    assert out["inferred_count"] == len(DEVICES)
    assert sorted(r["name"] for r in out["rows"]) == sorted(DEVICES)
    assert all(r["inferred"] and r["state"] == "no_data" for r in out["rows"])
    assert all(r["state_reason"] == table.INFERRED_REASON for r in out["rows"])
    closing = out["closing"]
    assert closing["closable"] is False
    assert closing["decision"]
    assert not closing["text"].startswith("Every device is fixed")


def test_an_inferred_device_the_inventory_resolves_stays_no_data_until_a_source_reads_it() -> None:
    asset_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "lapt-ana"))
    inferred = [{"name": "lapt-ana", "inferred": True, "asset_id": asset_id, "in_inventory": True}]
    out = table.fold(affected={"assets": [], "inferred_assets": inferred}, findings=[], now=NOW)
    row = out["rows"][0]
    assert row["asset_id"] == asset_id and row["in_inventory"] is True
    assert (row["state"], row["state_reason"]) == ("no_data", table.INFERRED_REASON)
    assert out["closing"]["closable"] is False


def test_the_inferred_devices_never_join_a_table_another_input_already_fills() -> None:
    named = {"name": "srv-1", "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "srv-1")), "in_inventory": True}
    out = table.fold(
        affected={"assets": [named], "inferred_assets": [{"name": "lapt-ana", "inferred": True}]},
        findings=[],
        now=NOW,
    )
    assert [r["name"] for r in out["rows"]] == ["srv-1"]
    assert out["inferred_count"] == 0


def test_the_head_count_is_the_inferred_count_when_unknown() -> None:
    body: dict[str, Any] = {
        "asset_count": None,
        "asset_count_source": "unknown",
        "asset_count_reason": "x",
        "asset_table": {"open_at_source": 0, "inferred_count": 4, "total": 4},
    }
    table.with_head_counts(body)
    assert body["asset_count"] == 4
    assert body["asset_count_source"] == "gate_inferred"
    assert "asset_count_reason" not in body
    known = {"asset_count": 7, "asset_table": {"open_at_source": 0, "inferred_count": 4, "total": 4}}
    assert table.with_head_counts(known)["asset_count"] == 7


class _Result:
    def __init__(self, rows: list[tuple[Any]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any]]:
        return self._rows


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    def __init__(self, rows: list[tuple[Any]]) -> None:
        self.rows = rows

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def execute(self, _statement: Any) -> _Result:
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_a_case_opened_from_a_gate_match_reads_its_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_case_assets as case_assets
    from app.services import ctem_case_versions as case_versions

    async def _assets_for_case(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"assets": []}

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_device_ids(*_a: Any, **_k: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(case_versions, "assets_for_case", _assets_for_case)
    monkeypatch.setattr(case_assets, "enrich_source_ids", _noop)
    monkeypatch.setattr(case_assets, "resolve_named_rows", _noop)
    monkeypatch.setattr(case_assets, "case_device_ids", _no_device_ids)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), validations=None, remediation_kind="config")
    db = _Db([(_decision(DEVICES),), (_decision(["lapt-ana"]),), (None,)])
    affected = await table.affected_for_case(db, case, {"issues": []})  # type: ignore[arg-type]
    assert [a["name"] for a in affected["inferred_assets"]] == DEVICES
    out = table.fold(affected=affected, findings=[], now=NOW)
    assert out["total"] == len(DEVICES) and out["inferred_count"] == len(DEVICES)
    assert out["closing"]["closable"] is False
