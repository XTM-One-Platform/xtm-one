# SPDX-License-Identifier: Apache-2.0

"""#6386: the case asset table carries the "ambiguous" flag of a name several inventory assets carry.

The named-row resolution (#4417) marks such a row ``ambiguous`` with ``inventory_matches``; the table's
``fold()`` dropped both, so the row fell through to "not in the inventory and no source reports it" and
the closing sentence counted it as a device with no data, while ``assets_not_in_inventory`` was empty.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.reporting import case_consistency as consistency

NODE = [("Node.js", "24.22.1")]
TWINS = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]


def _ambiguous(name: str = "host-a", matches: int = 2, **over: Any) -> dict[str, Any]:
    return {
        "name": name,
        "asset_id": None,
        "in_inventory": False,
        "ambiguous": True,
        "inventory_matches": matches,
        **over,
    }


def _fold(assets: list[dict[str, Any]]) -> dict[str, Any]:
    return table.fold(affected={"assets": assets}, findings=[], products=NODE, case_fixed_version="24.22.1")


def _row(out: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in out["rows"] if r["name"] == name)


def test_an_ambiguous_name_keeps_its_flag_and_count_and_never_reads_not_in_the_inventory() -> None:
    out = _fold([_ambiguous(inventory_candidates=TWINS)])
    row = _row(out, "host-a")
    assert row["ambiguous"] is True and row["inventory_matches"] == 2
    assert row["inventory_candidates"] == TWINS
    assert row["asset_id"] is None and row["state"] == "no_data"
    assert "2 inventory assets" in row["state_reason"]
    assert "not in the inventory" not in row["state_reason"]
    assert out["ambiguous_count"] == 1


def test_the_closing_counts_an_ambiguous_device_apart_from_the_devices_with_no_data() -> None:
    closing = _fold([_ambiguous()])["closing"]
    assert closing["blockers"] == ["1 device with an ambiguous name"]
    assert closing["closable"] is False
    assert "no data" not in closing["text"] and "a person decides" in closing["text"]
    assert closing["decision"] == (
        "pick the device among the matching records, merge the same-name records, or set the row apart"
    )


def test_ambiguous_and_unknown_names_are_each_counted_and_each_decided() -> None:
    out = _fold(
        [
            _ambiguous("host-a"),
            _ambiguous("host-b", 3),
            {"name": "ghost-01", "asset_id": None, "in_inventory": False},
        ]
    )
    assert "3 inventory assets" in _row(out, "host-b")["state_reason"]
    closing = out["closing"]
    assert closing["blockers"] == ["2 devices with an ambiguous name", "1 device with no data"]
    assert "pick the device" in closing["decision"] and "inventory sync" in closing["decision"]
    # The state counts stay whole: an ambiguous device is a no-data row, only its reason differs.
    assert out["state_counts"]["no_data"] == 3


def test_a_truly_unknown_name_still_reads_not_in_the_inventory() -> None:
    out = _fold([{"name": "ghost-01", "asset_id": None, "in_inventory": False}])
    row = _row(out, "ghost-01")
    assert row["ambiguous"] is False and row["inventory_matches"] is None and row["inventory_candidates"] == []
    assert row["state_reason"] == "not in the inventory and no source reports it"
    assert out["closing"]["blockers"] == ["1 device with no data"]
    assert out["ambiguous_count"] == 0


def test_a_resolved_asset_is_never_ambiguous_even_if_a_stale_flag_rides_on_it() -> None:
    out = _fold([{"name": "one.example", "asset_id": TWINS[0], "in_inventory": True, "ambiguous": True}])
    row = _row(out, "one.example")
    assert row["ambiguous"] is False
    assert "ambiguous" not in " ".join(out["closing"]["blockers"])


def test_a_table_of_ambiguous_names_alone_has_no_not_in_the_inventory_row_and_no_contradiction() -> None:
    # #6338 consistency: a case whose assets_not_in_inventory is empty (every name is in the inventory,
    # some carried twice) never answers a row whose reason says "not in the inventory".
    out = _fold([_ambiguous("host-a"), _ambiguous("host-b", 4)])
    assert not any("not in the inventory" in r["state_reason"] for r in out["rows"])
    codes, per_row = consistency.table_contradictions(out)
    assert codes == [] and per_row == {}
