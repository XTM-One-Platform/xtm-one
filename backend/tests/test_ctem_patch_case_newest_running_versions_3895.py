# SPDX-License-Identifier: Apache-2.0

"""#3895: the running versions of a patch case count only the newest inventory reading per asset.

Two sources report Chrome on one laptop: the older one still lists 156 (before the upgrade),
the newer one 157.0.8103.60 (after it). The case's running versions, the per-device history
and the auto resolve read the newer reading alone, so the laptop counts as fixed; a read cut
at the row cap falls back to the grouped read rather than answer from a partial inventory.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows

OLD = datetime(2026, 12, 1, tzinfo=UTC)
NEW = datetime(2026, 12, 4, tzinfo=UTC)


def _row(asset: str, version: str, source: str, seen: datetime | None) -> dict[str, Any]:
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": "Google",
        "product": "Chrome",
        "version": version,
        "sources": [source],
        "platform": "windows",
        "last_seen": seen,
    }


class _Db:
    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


def test_reading_rows_group_assets_and_sources_per_version() -> None:
    rows = versions.reading_rows(
        [_row("laptop-1", "157.0.8103.60", "intune", NEW), _row("laptop-2", "157.0.8103.60", "defender", NEW)]
    )
    assert len(rows) == 1
    assert rows[0]["asset_ids"] == ["id-laptop-1", "id-laptop-2"]
    assert rows[0]["sources"] == ["defender", "intune"]


@pytest.mark.asyncio
async def test_the_newest_reading_wins_in_the_running_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [
        _row("laptop-1", "156.0.1", "defender", OLD),
        _row("laptop-1", "157.0.8103.60", "intune", NEW),
        _row("laptop-2", "156.0.1", "defender", NEW),
    ]

    async def read(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return found

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)
    answer = await versions.read_running_versions(
        _Db(),  # type: ignore[arg-type]
        uuid.uuid4(),
        product_label="Google Chrome",
        fixed_version="157.0.8103.50",
        with_devices=True,
        platform_neutral=True,
        newest_reading=True,
    )
    assert answer is not None
    assert answer["devices"]["id-laptop-1"]["status"] == "fixed"
    assert answer["devices"]["id-laptop-1"]["versions"] == ["157.0.8103.60"]
    assert answer["devices"]["id-laptop-2"]["status"] == "below_fixed"
    assert (answer["assets_on_fixed"], answer["assets_below_fixed"]) == (1, 1)
    assert not versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_a_read_cut_at_the_row_cap_falls_back_to_the_grouped_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [_row("laptop-1", "157.0.8103.60", "intune", NEW)] * inventory_rows.MAX_INVENTORY_JOIN_ROWS

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)
    answer = await versions._read_newest_versions(
        _Db(),  # type: ignore[arg-type]
        uuid.uuid4(),
        ("chrome",),
        product_label="Google Chrome",
        fixed_version="157.0.8103.50",
        with_devices=False,
        case_id=None,
        platform_neutral=True,
    )
    assert answer is versions._NOT_READ
