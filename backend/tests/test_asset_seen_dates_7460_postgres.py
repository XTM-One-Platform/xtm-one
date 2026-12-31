# SPDX-License-Identifier: Apache-2.0

"""The asset list and page answer the merged dates on PostgreSQL, and the list sorts on them (#7460)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services.inventory import asset_store as store
from tests.test_organization_asset_store_postgres import _database, _org, _save

pytestmark = pytest.mark.integration


def _asset(name: str, source: str, first: str, last: str) -> dict[str, Any]:
    dates = {"first_seen": first, "last_seen": last}
    return {
        "name": name,
        "category": "host",
        "source": source,
        "external_id": f"{source}-{name}",
        "serial": name,
        **dates,
    }


ROWS = [
    _asset("SN-ALPHA", "defender", "2026-11-02T10:00:00Z", "2026-12-30T22:15:00Z"),
    _asset("SN-ALPHA", "crowdstrike", "2026-10-01T08:00:00Z", "2026-12-01T00:00:00Z"),
    # 23:30 the day before in UTC: compared as an instant, not as text.
    _asset("SN-BRAVO", "defender", "2026-10-01T01:30:00+02:00", "2026-12-29T00:00:00Z"),
    # A date PostgreSQL would refuse to cast, and one it reads as a word: no date, never an error.
    _asset("SN-CHARLIE", "defender", "2026-02-31T00:00:00Z", ""),
    _asset("SN-DELTA", "defender", "now", ""),
]


async def test_the_list_and_the_page_answer_and_sort_the_merged_dates() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session, "A", primary=True)
        await _save(session, org, 1, ROWS)
        await store.ensure_built(session)
        await session.commit()
        orders = {
            (sort, descending): [
                a["name"].removeprefix("SN-")
                for a in (await store.list_assets(session, org, sort=sort, descending=descending)).items
            ]
            for sort in store.ASSET_SORTS
            for descending in (False, True)
        }
        page = await store.list_assets(session, org)
        items = {a["name"]: a for a in page.items}
        alpha = await store.get_asset(session, org, uuid.UUID(items["SN-ALPHA"]["id"]))
    assert orders == {
        ("name", False): ["ALPHA", "BRAVO", "CHARLIE", "DELTA"],
        ("name", True): ["DELTA", "CHARLIE", "BRAVO", "ALPHA"],
        ("first_seen", False): ["BRAVO", "ALPHA", "CHARLIE", "DELTA"],
        ("first_seen", True): ["ALPHA", "BRAVO", "CHARLIE", "DELTA"],
        ("last_seen", False): ["BRAVO", "ALPHA", "CHARLIE", "DELTA"],
        ("last_seen", True): ["ALPHA", "BRAVO", "CHARLIE", "DELTA"],
    }
    merged = ("2026-10-01T08:00:00+00:00", "2026-12-30T22:15:00+00:00")
    assert alpha is not None
    assert (items["SN-ALPHA"]["first_seen"], items["SN-ALPHA"]["last_seen"]) == merged
    assert (alpha["first_seen"], alpha["last_seen"]) == merged
    assert [r["first_seen"] for r in alpha["records"]] == [merged[0], "2026-11-02T10:00:00+00:00"]
    assert (items["SN-CHARLIE"]["first_seen"], items["SN-DELTA"]["first_seen"]) == (None, None)
