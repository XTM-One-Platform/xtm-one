# SPDX-License-Identifier: Apache-2.0

"""#4183: within one reading of an asset, a patch case reads the highest version of its product.

Intune reports Microsoft Edge twice on one laptop in one sync: the Store package registration
(``Microsoft.MicrosoftEdge.Stable``, folded into ``Microsoft Edge`` since #4149) at 152 and the
Win32 install at 158. Both rows carry the same ``last_seen``. The laptop runs 158: it is fixed,
counted in ``assets_multi_version``, its 152 row kept visible in ``also_reported``. Only a Store
registration (``raw_product`` a package identity) beside ONE install is decided that way: two
installs of one sync (a side-by-side older install) keep the worst status (review of #4189).
Readings of different dates keep the rule of #3885 / #3895 (newest wins, worst status among
undated or mixed rows), and ``Microsoft Edge WebView2 Runtime`` never counts for a Microsoft
Edge case.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows
from app.services.inventory import query as q
from app.services.software_names import normalize_software

SYNC = datetime(2026, 12, 8, 5, 22, 5, tzinfo=UTC)
OLD = datetime(2026, 12, 1, tzinfo=UTC)
FIX = "158.0.4370.50"
STORE = "Microsoft.MicrosoftEdge.Stable"


def _row(
    asset: str,
    version: str,
    seen: datetime | None,
    product: str = "Edge",
    source: str = "intune",
    raw_product: str = "",
) -> dict[str, Any]:
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": "Microsoft",
        "product": product,
        "version": version,
        "sources": [source],
        "platform": "windows",
        "last_seen": seen,
        "raw_product": raw_product,
    }


def _store(asset: str, version: str, seen: datetime | None) -> dict[str, Any]:
    return _row(asset, version, seen, raw_product=STORE)


class _Db:
    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


async def _running(monkeypatch: pytest.MonkeyPatch, found: list[dict[str, Any]]) -> dict[str, Any]:
    async def read(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return found

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)
    answer = await versions.read_running_versions(
        _Db(),  # type: ignore[arg-type]
        uuid.uuid4(),
        product_label="Microsoft Edge",
        fixed_version=FIX,
        with_devices=True,
        platform_neutral=True,
        newest_reading=True,
    )
    assert answer is not None
    return answer


@pytest.mark.asyncio
async def test_a_store_row_beside_the_install_in_one_reading_reads_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = await _running(
        monkeypatch, [_store("laptop", "152.0.4191.53", SYNC), _row("laptop", "158.0.4370.61", SYNC)]
    )
    device = answer["devices"]["id-laptop"]
    assert device["status"] == "fixed"
    assert device["also_reported"] == ["152.0.4191.53"]
    assert device["versions"] == ["152.0.4191.53", "158.0.4370.61"]
    assert answer["assets_multi_version"] == 1
    assert (answer["assets_on_fixed"], answer["assets_below_fixed"]) == (1, 0)
    assert answer["assets_status_from_highest_version"] == 1
    assert versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_the_store_row_alone_reads_below_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = await _running(monkeypatch, [_store("laptop", "152.0.4191.53", SYNC)])
    assert answer["devices"]["id-laptop"]["status"] == "below_fixed"
    assert "also_reported" not in answer["devices"]["id-laptop"]
    assert not versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_readings_of_two_dates_keep_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [_row("laptop", "150.0.1", OLD, source="defender"), _row("laptop", "158.0.4370.61", SYNC)]
    answer = await _running(monkeypatch, found)
    assert answer["devices"]["id-laptop"]["versions"] == ["158.0.4370.61"]
    assert answer["devices"]["id-laptop"]["status"] == "fixed"


@pytest.mark.asyncio
async def test_a_side_by_side_older_install_in_one_reading_keeps_the_worst_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two installs (no package identity) of one sync: the older one is still on disk and exposed.
    answer = await _running(monkeypatch, [_row("laptop", "152.0.4191.53", SYNC), _row("laptop", "158.0.4370.61", SYNC)])
    device = answer["devices"]["id-laptop"]
    assert device["status"] == "below_fixed"
    assert "also_reported" not in device
    assert not answer.get("assets_status_from_highest_version")
    assert not versions.all_on_fixed(answer)


def test_one_reading_needs_one_install_holding_the_highest_version() -> None:
    edge = "Microsoft Edge"
    assert inventory_rows.one_reading_assets([_store("l", "152.0.1", SYNC), _row("l", "158.0.1", SYNC)], edge) == [
        "id-l"
    ]
    # A registration above the install, two installs beside a registration, registrations alone.
    assert inventory_rows.one_reading_assets([_store("l", "158.0.1", SYNC), _row("l", "152.0.1", SYNC)], edge) == []
    two = [_store("l", "150.0.1", SYNC), _row("l", "152.0.1", SYNC), _row("l", "158.0.1", SYNC)]
    assert inventory_rows.one_reading_assets(two, edge) == []
    assert inventory_rows.one_reading_assets([_store("l", "152.0.1", SYNC), _store("l", "158.0.1", SYNC)], edge) == []
    assert inventory_rows.one_reading_assets([_store("l", "152.0.1", SYNC), _row("l", "unknown", SYNC)], edge) == []


def test_rows_of_different_readings_keep_the_worst_status() -> None:
    # The grouped read (no newest-reading cut): an undated row beside a dated one, or two dates.
    rows = [_store("laptop", "152.0.4191.53", None), _row("laptop", "158.0.4370.61", SYNC)]
    assert inventory_rows.one_reading_assets(rows, "Microsoft Edge") == []
    mixed = [_store("laptop", "152.0.4191.53", OLD), _row("laptop", "158.0.4370.61", SYNC)]
    assert inventory_rows.one_reading_assets(mixed, "Microsoft Edge") == []
    answer = versions.running_versions(
        versions.reading_rows(mixed), product_label="Microsoft Edge", fixed_version=FIX, with_devices=True
    )
    assert answer is not None
    assert answer["devices"]["id-laptop"]["status"] == "below_fixed"
    assert "also_reported" not in answer["devices"]["id-laptop"]


def test_the_highest_version_decides_only_among_parsed_versions() -> None:
    seen = [("unknown", "not_comparable", None), ("158.0.4370.61", "fixed", None), ("152.0.1", "below_fixed", None)]
    assert inventory_rows.asset_verdict(seen, highest=True) == ("fixed", None, "158.0.4370.61")
    assert inventory_rows.asset_verdict(seen, highest=False) == ("below_fixed", None, None)
    unparsed = [("unknown", "not_comparable", None)]
    assert inventory_rows.asset_verdict(unparsed, highest=True) == ("not_comparable", None, None)


def test_the_case_assets_read_the_same_rule() -> None:
    rows = [
        _store("laptop", "152.0.4191.53", SYNC),
        _row("laptop", "158.0.4370.61", SYNC),
        _row("side", "152.0.4191.53", SYNC),
        _row("side", "158.0.4370.61", SYNC),
        _row("old", "150.0.1", SYNC),
    ]
    states = inventory_rows.patch_product_states("Microsoft Edge", FIX, rows)
    assert states["laptop"]["seen"]["status"] == "fixed"
    assert states["laptop"]["seen"]["also_reported"] == ["152.0.4191.53"]
    assert states["side"]["seen"]["status"] == "below_fixed"
    assert states["old"]["seen"]["status"] == "below_fixed"


def test_webview2_never_folds_into_microsoft_edge() -> None:
    assert not inventory_rows.matches_case("Microsoft Edge", "Microsoft Corporation", "Microsoft Edge WebView2 Runtime")
    assert not inventory_rows.matches_case("Microsoft Edge", "Microsoft", "Edge WebView2 Runtime")
    folded = normalize_software("CN=Microsoft Corporation, O=Microsoft Corporation, C=US", "Microsoft.WebView2Runtime")
    assert inventory_rows.keys_match("microsoft edge", "microsoft", folded["product"].casefold()) is False
    rows = [
        _row("laptop", "120.0.1", SYNC, product="Edge WebView2 Runtime"),
        _row("laptop", "158.0.4370.61", SYNC),
    ]
    answer = versions.running_versions(
        versions.reading_rows(rows),
        product_label="Microsoft Edge",
        fixed_version=FIX,
        with_devices=True,
        one_reading=inventory_rows.one_reading_assets(rows, "Microsoft Edge"),
    )
    assert answer is not None
    assert answer["devices"]["id-laptop"]["versions"] == ["158.0.4370.61"]
    assert answer["assets_multi_version"] == 0


def test_the_bound_of_find_assets_running_names_the_versions_above_it() -> None:
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    candidates = [
        (a, "152.0.4191.53", "Microsoft Edge"),
        (b, "158.0.4370.61", "Microsoft Edge"),
        (c, "unknown", "x"),
        (d, FIX, "x"),
    ]
    assert set(q.above_bound(candidates, FIX)) == {b, d}
    assert set(q.above_bound(candidates, FIX, max_inclusive=True)) == {b}
    assert q.above_bound(candidates, "") == []
