# SPDX-License-Identifier: Apache-2.0

"""The case asset table carries the inventory read's 500-asset cap (#6385).

``ctem_case_versions.affected_assets`` answers at most :data:`ctem_case_versions.MAX_ASSETS` rows and counts the
rest in ``more_assets``. The table's total, member count and closing sentence must never read the capped rows as
the whole case: a 507-asset case was shown "500 devices with no data" with nothing naming the 7 left out.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.services import ctem_case_asset_table as table
from app.services import ctem_case_versions as case_versions

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


def _asset(i: int) -> dict[str, Any]:
    name = f"host-{i:04d}"
    return {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": False}


def _fold(count: int, more: int, **over: Any) -> dict[str, Any]:
    return table.fold(
        affected={"assets": [_asset(i) for i in range(count)], "asset_count": count + more, "more_assets": more},
        findings=[],
        now=NOW,
        **over,
    )


def test_the_total_and_members_carry_the_assets_past_the_cap() -> None:
    out = _fold(500, 7)
    assert out["total"] == 507
    assert out["member_count"] == 507
    assert out["not_listed"] == 7
    assert out["cap"] == case_versions.MAX_ASSETS
    assert sum(out["state_counts"].values()) + out["not_listed"] == out["total"]
    assert out["more"] == 7


def test_the_closing_sentence_names_the_devices_past_the_cap_and_the_case_does_not_close() -> None:
    closing = _fold(500, 7)["closing"]
    assert closing["closable"] is False
    assert closing["not_listed"] == 7
    assert "7 devices not read past the 500-device cap" in closing["blockers"]
    assert "500 devices with no data" in closing["blockers"]
    assert "7 devices not read past the 500-device cap" in closing["text"]


def test_a_case_whose_only_gap_is_the_cap_still_does_not_close() -> None:
    affected = {
        "assets": [{**_asset(i), "in_inventory": True, "status": "fixed"} for i in range(3)],
        "asset_count": 4,
        "more_assets": 1,
    }
    out = table.fold(affected=affected, findings=[], case_fixed_version="2.0", products=[("Product", "2.0")], now=NOW)
    assert out["state_counts"]["fixed"] == 3
    closing = out["closing"]
    assert closing["closable"] is False
    assert not closing["text"].startswith("Every device is fixed")
    assert closing["blockers"] == ["1 device not read past the 500-device cap"]
    assert closing["decision"]


def test_an_accepted_case_names_the_devices_past_the_cap() -> None:
    closing = _fold(500, 7, case_state="accepted_risk", all_accepted=True, accepted_until="2027-01-31")["closing"]
    assert closing["accepted"] is True
    assert closing["not_listed"] == 7
    assert "7 devices not read past the 500-device cap" in closing["blockers"]
    assert "not listed in this table" in closing["text"]


def test_an_uncapped_case_is_unchanged() -> None:
    out = _fold(5, 0)
    assert out["total"] == 5 and out["member_count"] == 5 and out["more"] == 0
    assert out["not_listed"] == 0 and out["cap"] is None
    assert out["closing"]["not_listed"] == 0
    assert out["closing"]["blockers"] == ["5 devices with no data"]


def test_the_agent_read_keeps_the_cap_visible() -> None:
    out = table.for_agents({"asset_table": _fold(500, 7), "provenance": {"total": 0}})["asset_table"]
    assert len(out["rows"]) == table.AGENT_ROWS
    assert out["total"] == 507
    assert out["more"] == 507 - table.AGENT_ROWS
    assert out["not_listed"] == 7 and out["cap"] == case_versions.MAX_ASSETS
    assert "7 devices not read past the 500-device cap" in out["closing"]["text"]
