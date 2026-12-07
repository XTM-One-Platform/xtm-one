# SPDX-License-Identifier: Apache-2.0

"""#4039: a case's affected asset opens its inventory asset even when it does not run the case's product.

``in_inventory`` says the inventory holds an asset of that name (resolved by name, exactly one match);
``product_read`` says the inventory reads the case's product on it. Three cases: product read, asset in
the inventory without the product, asset absent.
"""

from __future__ import annotations

from typing import Any

from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_versions as versions


def _answer(*names: str) -> dict[str, Any]:
    return {
        "assets": [{"name": n, "issue_count": 1, "open_issue_count": 1, "kev": False, "max_cvss": None} for n in names],
        "asset_count": len(names),
        "more_assets": 0,
    }


def test_the_product_read_is_named_apart_from_the_asset_presence() -> None:
    merged = {
        "laptop-01": {"asset_id": "a1", "versions": ["Node.js 26.10.0"], "sources": ["s"], "status": "below_fixed"}
    }
    shown = versions.join_patch_assets(_answer("laptop-01", "OpenCTI-Platform/opencti", "ghost-01"), merged)
    rows = {r["name"]: r for r in shown["assets"]}
    assert rows["laptop-01"]["product_read"] is True and rows["laptop-01"]["in_inventory"] is True
    assert rows["OpenCTI-Platform/opencti"]["product_read"] is False
    assert rows["ghost-01"]["product_read"] is False


def test_a_resolved_row_is_in_the_inventory_whatever_it_runs_and_an_unresolved_one_is_not() -> None:
    merged = {
        "laptop-01": {"asset_id": "a1", "versions": ["Node.js 26.10.0"], "sources": ["s"], "status": "below_fixed"}
    }
    shown = versions.join_patch_assets(_answer("laptop-01", "OpenCTI-Platform/opencti", "ghost-01"), merged)
    rows = {r["name"]: r for r in shown["assets"]}
    # What resolve_named_rows writes for the one name the inventory holds exactly once.
    rows["OpenCTI-Platform/opencti"]["asset_id"] = "a2"
    rows["ghost-01"]["resolved"] = False
    case_assets.mark_inventory_rows(shown["assets"])
    repo, ghost, laptop = rows["OpenCTI-Platform/opencti"], rows["ghost-01"], rows["laptop-01"]
    assert (repo["in_inventory"], repo["product_read"], repo["asset_id"]) == (True, False, "a2")
    assert repo.get("status") is None
    assert (ghost["in_inventory"], ghost.get("asset_id")) == (False, None)
    assert (laptop["in_inventory"], laptop["product_read"], laptop["status"]) == (True, True, "below_fixed")


def test_an_attached_host_without_a_product_read_is_marked_so() -> None:
    rows: list[dict[str, Any]] = [{"name": "host-9", "asset_id": "a9", "provenance": "analyst"}]
    case_assets.mark_inventory_rows(rows)
    assert rows[0]["in_inventory"] is True and rows[0]["product_read"] is False
    case_assets.mark_inventory_rows(None)
