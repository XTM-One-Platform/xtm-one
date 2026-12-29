# SPDX-License-Identifier: Apache-2.0

"""#4244: the legacy EdgeHTML package never counts for a Chromium Microsoft Edge patch case.

Intune lists the in-box EdgeHTML app as the Store package ``Microsoft.MicrosoftEdge`` at version
44.<Windows build> (``44.22621.2283.0``). It used to be read as ``Microsoft Edge``, the name of
Chromium ``Microsoft.MicrosoftEdge.Stable`` and of the Win32 install, so a Windows asset whose only
Edge row was that package read below any Chromium fix and no retest could close it. The package now
reads ``Microsoft Edge Legacy``; a row stored under the old name is left out of the case reads until
the next sync rewrites it, and the store rebuild renames it from the reported pair it kept.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.models.organization_asset import OrganizationAssetSoftware
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows
from app.services.inventory.asset_identity import SourceRecord, merge_software
from app.services.software_names import normalize_software

MS_CERT = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"
SYNC = datetime(2026, 12, 8, 5, 22, 5, tzinfo=UTC)
FIX = "143.0.3650.66"
LEGACY = "44.22621.2283.0"


def test_the_legacy_package_has_its_own_product() -> None:
    legacy = normalize_software(MS_CERT, "Microsoft.MicrosoftEdge")
    assert legacy["product"] == "Microsoft Edge Legacy"
    assert legacy["vendor"] == "Microsoft Corporation"
    assert legacy["raw_product"] == "Microsoft.MicrosoftEdge"
    assert normalize_software(MS_CERT, "Microsoft.MicrosoftEdge.Stable")["product"] == "Microsoft Edge"
    # Idempotent: the normalized pair normalizes to itself.
    assert normalize_software(legacy["vendor"], legacy["product"])["product"] == "Microsoft Edge Legacy"


def test_the_legacy_product_never_matches_a_chromium_edge_case() -> None:
    assert not inventory_rows.matches_case("Microsoft Edge", "Microsoft Corporation", "Microsoft Edge Legacy")
    assert inventory_rows.matches_case("Microsoft Edge", "Microsoft Corporation", "Microsoft Edge")
    assert inventory_rows.matches_case("Microsoft Edge", "Microsoft Corporation", "Microsoft Edge (x64)")


def _row(asset: str, version: str, raw: str, product: str | None = None) -> dict[str, Any]:
    named = (
        normalize_software(MS_CERT, raw) if raw else {"vendor": "Microsoft Corporation", "product": "Microsoft Edge"}
    )
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": named["vendor"],
        "product": product or named["product"],
        "version": version,
        "sources": ["intune"],
        "platform": "windows",
        "last_seen": SYNC,
        "raw_product": raw,
    }


class _Db:
    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


@pytest.mark.asyncio
async def test_an_asset_whose_only_edge_row_is_legacy_is_not_below_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [
        _row("legacy-only", LEGACY, "Microsoft.MicrosoftEdge"),
        _row("both", LEGACY, "Microsoft.MicrosoftEdge"),
        _row("both", "143.0.3650.80", ""),
        _row("store", "142.0.1", "Microsoft.MicrosoftEdge.Stable"),
    ]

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
    devices = answer["devices"]
    assert "id-legacy-only" not in devices
    assert devices["id-both"] == {"versions": ["143.0.3650.80"], "status": "fixed", "sources": ["intune"]}
    # Chromium Edge from the Store channel package still counts.
    assert devices["id-store"]["status"] == "below_fixed"
    assert (answer["assets_below_fixed"], answer["assets_on_fixed"]) == (1, 1)
    assert all(not v["version"].startswith("44.") for v in answer["versions"])


def test_the_case_assets_leave_the_legacy_row_out() -> None:
    rows = [_row("legacy-only", LEGACY, "Microsoft.MicrosoftEdge"), _row("win32", "143.0.3650.80", "")]
    states = inventory_rows.patch_product_states("Microsoft Edge", FIX, rows)
    assert "legacy-only" not in states
    assert states["win32"]["seen"]["status"] == "fixed"


def _sql(clauses: tuple[Any, ...]) -> str:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = [str(c.compile(dialect=dialect, compile_kwargs={"literal_binds": True})) for c in clauses]
    return " ".join(compiled)


def test_a_row_stored_under_the_old_name_is_left_out_of_the_case_reads() -> None:
    # Rows written before #4244 hold product "Microsoft Edge" with raw_product Microsoft.MicrosoftEdge.
    sql = _sql(inventory_rows.renamed_package_rows(OrganizationAssetSoftware))
    assert "NOT" in sql
    assert "lower(organization_asset_software.raw_product) = 'microsoft.microsoftedge'" in sql
    assert "organization_asset_software.product_key != 'microsoft edge legacy'" in sql


def test_the_rebuild_renames_a_stored_legacy_row_from_its_reported_pair() -> None:
    stored = {
        "vendor": "Microsoft Corporation",
        "product": "Microsoft Edge",
        "version": LEGACY,
        "raw_vendor": MS_CERT,
        "raw_product": "Microsoft.MicrosoftEdge",
    }
    win32 = {"vendor": "Microsoft Corporation", "product": "Microsoft Edge", "version": "143.0.3650.80"}
    record = SourceRecord(source="intune", external_id="dev-1", software=[stored, win32])
    merged = {(e["product"], e["version"]): e for e in merge_software([record])}
    assert set(merged) == {("Microsoft Edge Legacy", LEGACY), ("Microsoft Edge", "143.0.3650.80")}
    assert merged[("Microsoft Edge Legacy", LEGACY)]["raw_product"] == "Microsoft.MicrosoftEdge"
    assert merged[("Microsoft Edge", "143.0.3650.80")]["raw_product"] == ""
