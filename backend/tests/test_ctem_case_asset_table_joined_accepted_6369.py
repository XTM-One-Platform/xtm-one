# SPDX-License-Identifier: Apache-2.0

"""A case-wide risk acceptance never covers the devices joined from the inventory (#6369).

The shape read on ctem.one through ``get_ctem_case`` ``asset_table`` (fake names and versions): a patch case in
``accepted_risk`` whose member device the decision named, and a device joined because the inventory reads it
below the fix, which nobody accepted. Also the same running version listed twice in two casings.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.ctem.cases import case_asset_table as table

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
LATE = (NOW - timedelta(days=1)).isoformat()
EDGE = [("Microsoft Edge", "154.0.4258.62")]


def _asset(name: str, **over: Any) -> dict[str, Any]:
    return {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": True, **over}


def _finding(name: str, **over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "asset_name": name,
        "state": "open",
        "last_seen_at": LATE,
        "first_seen_at": LATE,
        **over,
    }


def _row(out: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in out["rows"] if r["name"] == name)


def _fold(accepted_assets: list[str]) -> dict[str, Any]:
    return table.fold(
        affected={
            "assets": [
                _asset("member", status="below_fixed"),
                _asset("joined", versions=["151.0.4129.59"], status="below_fixed", joined_from="inventory"),
            ]
        },
        findings=[_finding("member", software="Microsoft Edge", installed_version="149.0.4022.80")],
        products=EDGE,
        case_fixed_version="154.0.4258.62",
        case_state="accepted_risk",
        accepted_assets=accepted_assets,
        all_accepted=True,
        accepted_until="2027-03-20T00:00:00+00:00",
        now=NOW,
    )


def test_a_case_wide_acceptance_covers_the_members_never_a_joined_device() -> None:
    out = _fold([])
    member, joined = _row(out, "member"), _row(out, "joined")
    assert member["state"] == "accepted"
    assert joined["joined"] is True
    assert joined["state"] == "exposed"
    assert joined["affected"] is True
    assert joined["accepted"] is False
    # #6724: the counts are about the devices of the case, the joined one is counted beside it.
    assert out["state_counts"]["accepted"] == 1 and out["state_counts"]["exposed"] == 0
    assert out["added"]["state_counts"]["exposed"] == 1
    assert (out["affected_count"], out["added"]["affected_count"]) == (0, 1)


def test_the_closing_line_names_the_devices_outside_the_accepted_risk() -> None:
    closing = _fold([])["closing"]
    assert closing["accepted"] is True and closing["closable"] is False
    assert closing["blockers"] == ["1 device outside the accepted risk runs below the fix"]
    assert closing["text"].startswith("The risk is accepted until 2027-03-20")
    expected = "1 device outside the accepted risk runs below the fix: the acceptance does not cover it."
    assert expected in closing["text"]


def test_a_per_device_acceptance_that_names_the_joined_device_accepts_it() -> None:
    out = _fold(["joined"])
    joined = _row(out, "joined")
    assert joined["state"] == "accepted" and joined["accepted"] is True and joined["affected"] is False
    assert out["state_counts"]["accepted"] == out["added"]["state_counts"]["accepted"] == 1
    assert out["affected_count"] == out["added"]["affected_count"] == 0
    assert out["closing"]["blockers"] == []


def test_a_running_version_read_in_two_casings_is_listed_once() -> None:
    out = table.fold(
        affected={"assets": [_asset("lapt-1", status="not_comparable")]},
        findings=[
            _finding("lapt-1", software="Microsoft Edge WebView2 Runtime", installed_version="149.0.4022.80"),
            _finding("lapt-1", software="Microsoft Edge Webview2 Runtime", installed_version="149.0.4022.80"),
        ],
        products=[("Microsoft Edge WebView2 Runtime", "154.0.4258.62")],
        now=NOW,
    )
    versions = _row(out, "lapt-1")["running_versions"]
    assert [v.casefold() for v in versions] == ["microsoft edge webview2 runtime 149.0.4022.80"]
