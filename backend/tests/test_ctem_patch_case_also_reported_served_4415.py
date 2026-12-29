# SPDX-License-Identifier: Apache-2.0

"""#4415: a patch case serves the per-asset ``also_reported`` its readings compute.

Two sources report Microsoft Edge on one laptop in one sync: the Store registration at 152
(Intune) and the Win32 install at 158 (Defender). The laptop reads 158 (#4183) and lists 152 in
``also_reported``. That list survived ``versions_on_assets`` and the running-versions devices but
was dropped when a patch case rebuilt its rows: ``merge_product_answers`` (the running versions the
case page and ``get_ctem_case`` serve) and ``_patch_assets`` (the affected assets of the case API).
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows

SYNC = datetime(2026, 12, 8, 5, 22, 5, tzinfo=UTC)
FIX = "158.0.4370.50"
EDGE = "Microsoft Edge"


def _row(asset: str, version: str, source: str, raw_product: str = "") -> dict[str, Any]:
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": "Microsoft",
        "product": "Edge",
        "version": version,
        "sources": [source],
        "platform": "windows",
        "last_seen": SYNC,
        "raw_product": raw_product,
    }


FOUND = [
    _row("laptop", "152.0.4191.53", "intune", raw_product="Microsoft.MicrosoftEdge.Stable"),
    _row("laptop", "158.0.4370.61", "defender"),
    _row("desktop", "150.0.1", "defender"),
]


class _NoRows:
    def scalars(self) -> list[Any]:
        return []

    def all(self) -> list[Any]:
        return []


class _Db:
    """An inventory where no two assets carry one name (#6705): each statement answers no row."""

    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def execute(self, *_a: Any, **_k: Any) -> _NoRows:
        return _NoRows()


def _case() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="patch",
        product_label=EDGE,
        fixed_version=None,
        fixed_versions={EDGE: FIX},
    )


@pytest.fixture
def inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in FOUND]

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)


@pytest.mark.asyncio
@pytest.mark.usefixtures("inventory")
async def test_the_running_versions_of_a_patch_case_name_also_reported_per_asset() -> None:
    # The read get_ctem_case and the case page serve: no devices, the per-asset map instead.
    answer = await versions.for_case(_Db(), _case())  # type: ignore[arg-type]
    assert answer is not None and "devices" not in answer
    assert answer["also_reported"] == {"id-laptop": [f"{EDGE} 152.0.4191.53"]}
    assert answer["more_also_reported"] == 0
    assert answer["sources"] == ["defender", "intune"]
    with_devices = await versions.for_case(_Db(), _case(), with_devices=True)  # type: ignore[arg-type]
    assert with_devices is not None
    assert with_devices["devices"]["id-laptop"]["also_reported"] == [f"{EDGE} 152.0.4191.53"]
    assert with_devices["devices"]["id-laptop"]["status"] == "fixed"
    assert with_devices["devices"]["id-desktop"]["also_reported"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("inventory")
async def test_the_affected_assets_of_a_patch_case_keep_also_reported() -> None:
    # The case API's affected assets (_patch_assets through assets_for_case).
    answer = {
        "assets": [{"name": "laptop", "issue_count": 1, "open_issue_count": 1, "kev": False, "max_cvss": 8.8}],
        "asset_count": 1,
        "more_assets": 0,
        "version_source": "none",
    }
    shown = await versions._patch_assets(_Db(), _case(), answer)  # type: ignore[arg-type]
    rows = {a["name"]: a for a in shown["assets"]}
    assert rows["laptop"]["also_reported"] == [f"{EDGE} 152.0.4191.53"]
    assert rows["laptop"]["status"] == "fixed"
    # The joined inventory asset below the fix carries the field too, empty.
    assert rows["DESKTOP"]["also_reported"] == []


def test_the_merge_bounds_also_reported_per_asset_and_across_assets() -> None:
    many = [f"1.0.{i}" for i in range(versions.MAX_ALSO_REPORTED + 5)]
    devices = {
        f"a{i:03d}": {"versions": ["2.0"], "status": "fixed", "sources": ["s"], "also_reported": many}
        for i in range(versions.MAX_ALSO_REPORTED_ASSETS + 3)
    }
    merged = versions.merge_product_answers([("Tool", "2.0", {"versions": [], "devices": devices})], with_devices=True)
    assert merged is not None
    assert len(merged["devices"]["a000"]["also_reported"]) == versions.MAX_ALSO_REPORTED
    assert len(merged["also_reported"]) == versions.MAX_ALSO_REPORTED_ASSETS
    assert merged["more_also_reported"] == 3


def test_no_asset_also_reporting_is_an_empty_map() -> None:
    device = {"versions": ["2.0"], "status": "fixed", "sources": ["s"]}
    merged = versions.merge_product_answers([("Tool", "2.0", {"versions": [], "devices": {"a": device}})])
    assert merged is not None
    assert (merged["also_reported"], merged["more_also_reported"]) == ({}, 0)
