# SPDX-License-Identifier: Apache-2.0

"""#4351: the ``case_asset_aliases`` repair answer tells the truth.

No case stores its assets: the fold by inventory identity happens at read (#4295). The repair
answer says so (``stored_changes`` 0, a ``note``), counts ``cases_folded_at_read`` (the same before
and after an apply, by construction), names the views it refreshes (``view_cache_refreshed``,
never ``views_retired``: a generation bump, nothing removed), and the apply answers a
``post_check`` of the listed cases read again through the view's fold.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import ctem_case_assets as case_assets
from app.services.ctem.cases import asset_alias_repair, view_generation

HOST = "3b328d59-d131-4de2-8ad8-e04f2a0402ee"
OTHER = "7c0e1a2b-0000-4000-8000-000000000002"
RECORD = "eu-west-worker-015"
FQDN = "worker-015.eu-west.filigran.io"
CASE = str(uuid.uuid4())
PLAIN = str(uuid.uuid4())


class _NoWriteDb:
    """A session that refuses every call: the repair never touches the database in these tests."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the repair used the session: {name}")


@pytest.fixture
def repair(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One open case naming one host by record name and hostname, one naming one host once."""
    bumps: list[str] = []

    async def names(_db: Any, _org: Any) -> tuple[dict[str, list[str]], dict[str, str]]:
        return {CASE: [FQDN, RECORD], PLAIN: ["db-01"]}, {CASE: "cyber", PLAIN: "cyber"}

    async def inventory(_db: Any, _org: Any, wanted: Any) -> dict[str, tuple[str, str]]:
        known = {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD), "db-01": (OTHER, "db-01")}
        return {n: known[n] for n in wanted if n in known}

    async def forget(vertical: str) -> None:
        bumps.append(vertical)

    monkeypatch.setattr(case_assets, "_signal_names_by_case", names)
    monkeypatch.setattr(case_assets, "inventory_names", inventory)
    monkeypatch.setattr(view_generation, "forget_all_views", forget)
    return bumps


async def _run(dry_run: bool) -> dict[str, Any]:
    return await asset_alias_repair.repair_case_asset_aliases(_NoWriteDb(), uuid.uuid4(), dry_run=dry_run)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_dry_run_apply_dry_run_says_nothing_is_stored_and_the_views_refresh(repair: list[str]) -> None:
    first = await _run(True)
    applied = await _run(False)
    again = await _run(True)
    for answer in (first, applied, again):
        assert answer["stored_changes"] == 0
        assert answer["note"] == case_assets.REPAIR_ALIASES_NOTE
        assert answer["cases_folded_at_read"] == 1 and answer["case_ids"] == [CASE]
        assert answer["assets_merged"] == 1
        assert "cases_changed" not in answer and "views_retired" not in answer
    assert "post_check" not in first and "view_cache_refreshed" not in first
    assert applied["view_cache_refreshed"] == ["cyber"]
    assert "nothing was removed" in applied["view_cache_note"]
    assert applied["post_check"] == {"cases_read": 1, "cases_still_listing_duplicates": 0}
    assert again == first


@pytest.mark.asyncio
async def test_the_apply_writes_nothing_and_bumps_each_vertical_once(repair: list[str]) -> None:
    answer = await _run(False)
    assert repair == ["cyber"]
    assert answer["post_check"]["cases_still_listing_duplicates"] == 0


@pytest.mark.asyncio
async def test_an_apply_with_nothing_folded_refreshes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    bumps: list[str] = []

    async def names(_db: Any, _org: Any) -> tuple[dict[str, list[str]], dict[str, str]]:
        return {PLAIN: ["db-01"]}, {PLAIN: "cyber"}

    async def inventory(_db: Any, _org: Any, _wanted: Any) -> dict[str, tuple[str, str]]:
        return {"db-01": (OTHER, "db-01")}

    async def forget(vertical: str) -> None:
        bumps.append(vertical)

    monkeypatch.setattr(case_assets, "_signal_names_by_case", names)
    monkeypatch.setattr(case_assets, "inventory_names", inventory)
    monkeypatch.setattr(view_generation, "forget_all_views", forget)
    answer = await _run(False)
    assert bumps == [] and "view_cache_refreshed" not in answer
    assert answer["post_check"] == {"cases_read": 0, "cases_still_listing_duplicates": 0}


def test_listed_duplicates_reads_the_view_fold() -> None:
    resolved = {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD)}
    assert case_assets.listed_duplicates([FQDN, RECORD], resolved) == 0
    # Two assets of one inventory name stay two entries: not a duplicate of one asset.
    two = {"web": (HOST, "web"), "web.corp.example": (OTHER, "web")}
    assert case_assets.listed_duplicates(["web", "web.corp.example"], two) == 0
    # An unresolved name is never counted against an asset.
    assert case_assets.listed_duplicates(["ghost", RECORD], {RECORD: (HOST, RECORD)}) == 0
