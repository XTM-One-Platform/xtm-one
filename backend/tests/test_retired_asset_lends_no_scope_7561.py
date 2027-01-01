# SPDX-License-Identifier: Apache-2.0

"""#7561: an asset whose every record is marked retired puts no signal about another asset in scope (pure)."""

from __future__ import annotations

import pytest

from app.services.ctem.assets import primary_assets as pa

LINK = pa.Link("billing", "manual", (), "")


def _index(*tags: tuple[str, ...]) -> pa.PrimaryAssetIndex:
    """One server linked to a primary asset, a record per entry of *tags*, running Kibana."""
    server = pa.Reacher(
        name="srv-old",
        keys={"srv-old"},
        products={"kibana": "Kibana"},
        memberships={pa.Membership(f"srv-old-{n}", "", "host", held) for n, held in enumerate(tags)},
        links=[(LINK, "asset", "srv-old")],
    )
    return pa.PrimaryAssetIndex(loaded=True, reachers=[server])


def _reached(index: pa.PrimaryAssetIndex, *keys: str) -> list[str]:
    return [hop["primary_asset_key"] for hop in index.reach(["Kibana"], list(keys))]


@pytest.mark.parametrize("mark", ["retired", "Archived", "decommissioned"])
def test_a_retired_server_lends_its_link_to_no_other_asset(mark: str) -> None:
    assert _reached(_index(()), "srv-other") == ["billing"]
    assert _reached(_index((mark,)), "srv-other") == []


def test_a_server_with_one_record_left_unmarked_still_counts() -> None:
    assert _reached(_index(("retired",), ("server",)), "srv-other") == ["billing"]


def test_a_signal_that_names_the_retired_server_still_finds_it() -> None:
    assert _reached(_index(("retired",)), "srv-old") == ["billing"]
