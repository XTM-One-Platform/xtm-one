# SPDX-License-Identifier: Apache-2.0

"""#4872: an upgrade case keyed on one file or bundle reads that copy, never the main install.

One laptop runs 7-Zip twice: the main install at 24.09 (``C:\\Program Files\\7-Zip\\7z.exe``) and a
copy bundled in another tool's folder. A case keyed on the bundled copy shows the asset as not
comparable ("version of this component not read") while no reading names that copy, below the fix
once the copy is read at 19.00, and never "fixed" from the main install. A product-wide case keeps
the #4183 rule (the highest version of one reading decides).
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
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_store as store
from app.services.inventory.connectors.microsoft import defender_software_by_machine

NEW = datetime(2026, 12, 10, tzinfo=UTC)
FIX = "24.09"
MAIN = "C:\\Program Files\\7-Zip\\7z.exe"
BUNDLED = "C:\\ProgramData\\Acme Tool\\tools\\7z.exe"
TITLE = f"Upgrade {BUNDLED} (Acme Tool bundle) to {FIX}"


def _row(version: str, path: str = "", *, asset: str = "laptop-1") -> dict[str, Any]:
    return {
        "name": asset,
        "display": asset.upper(),
        "asset_id": f"id-{asset}",
        "vendor": "Igor Pavlov",
        "product": "7-Zip",
        "version": version,
        "sources": ["defender"],
        "platform": "windows",
        "last_seen": NEW,
        "raw_product": "7-Zip",
        "install_path": path,
    }


class _Db:
    def begin_nested(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


def _patch(monkeypatch: pytest.MonkeyPatch, found: list[dict[str, Any]]) -> None:
    async def read(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return found

    async def ids(*_a: Any, **_k: Any) -> set[str]:
        return set()

    monkeypatch.setattr(inventory_rows, "read_asset_rows", read)
    monkeypatch.setattr(versions, "_read_scope_ids", ids)


async def _read(component: str | None, *, with_devices: bool = False) -> dict[str, Any] | None:
    return await versions.read_running_versions(
        _Db(),  # type: ignore[arg-type]
        uuid.uuid4(),
        product_label="7-Zip",
        fixed_version=FIX,
        with_devices=with_devices,
        newest_reading=True,
        case_view=True,
        component=component,
    )


def test_the_component_is_read_from_the_title_or_the_signal() -> None:
    assert versions.component_path_of(TITLE) == BUNDLED
    assert versions.component_path_of("Upgrade 7-Zip to 24.09") is None
    assert versions.component_path_of("Upgrade /opt/acme/bin/7z (bundle) to 24.09") == "/opt/acme/bin/7z"
    evidence = [{"cve_id": "CVE-2025-0411", "file_path": "D:\\tools\\7z.exe"}]
    assert versions.component_path_of(TITLE, evidence) == "D:\\tools\\7z.exe"


def test_a_path_covers_the_file_or_a_file_inside_its_folder() -> None:
    assert versions.covers_component(BUNDLED, [BUNDLED.lower().replace("\\", "/")])
    assert versions.covers_component("C:\\ProgramData\\Acme Tool", [BUNDLED])
    assert not versions.covers_component(BUNDLED, [MAIN])
    assert not versions.covers_component(BUNDLED, [])


@pytest.mark.asyncio
async def test_an_unread_component_is_never_fixed_from_the_main_install(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [_row(FIX, MAIN)])
    answer = await _read(BUNDLED, with_devices=True)
    assert answer is not None
    assert answer["devices"]["id-laptop-1"]["status"] == "not_comparable"
    assert (answer["assets_on_fixed"], answer["assets_not_comparable"]) == (0, 1)
    assert not versions.all_on_fixed(answer)
    row = answer["versions"][0]
    assert (row["version"], row["status_reason"]) == (inventory_rows.UNKNOWN, versions.COMPONENT_NOT_READ)
    assert answer["component_path"] == BUNDLED
    assert answer["component_unread"] == {"asset_count": 1, "asset_ids": ["id-laptop-1"]}
    assert answer["other_installs"] == [
        {"asset_id": "id-laptop-1", "asset_name": "LAPTOP-1", "version": FIX, "install_paths": [MAIN]}
    ]


@pytest.mark.asyncio
async def test_a_read_component_below_the_fix_is_below_whatever_the_main_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, [_row(FIX, MAIN), _row("19.00", BUNDLED)])
    answer = await _read(BUNDLED, with_devices=True)
    assert answer is not None
    assert answer["devices"]["id-laptop-1"]["status"] == "below_fixed"
    assert [r["version"] for r in answer["versions"]] == ["19.00"]
    assert answer["component_unread"]["asset_count"] == 0
    assert not versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_a_product_wide_case_keeps_its_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [_row(FIX, MAIN)])
    answer = await _read(None, with_devices=True)
    assert answer is not None
    assert answer["devices"]["id-laptop-1"]["status"] == "fixed"
    assert "component_path" not in answer
    # Two installs of one sync keep the worst status (#3885, #4183), as before.
    _patch(monkeypatch, [_row(FIX, MAIN), _row("19.00", BUNDLED)])
    answer = await _read(None, with_devices=True)
    assert answer is not None
    assert answer["devices"]["id-laptop-1"]["status"] == "below_fixed"


@pytest.mark.asyncio
async def test_for_case_passes_the_component_of_a_case_keyed_on_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def evidences(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"cve_id": "CVE-2025-0411"}]

    async def members(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def read(*_a: Any, **k: Any) -> dict[str, Any]:
        captured.update(k)
        return {}

    monkeypatch.setattr(versions, "_signal_evidences", evidences)
    monkeypatch.setattr(versions, "signal_member_issues", members)
    monkeypatch.setattr(versions, "read_running_versions", read)
    case = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        title=TITLE,
        product_label="7-Zip",
        fixed_version=FIX,
        fixed_versions={},
        validations=[],
    )
    await versions.for_case(_Db(), case)  # type: ignore[arg-type]
    assert captured["component"] == BUNDLED
    case.title = "Upgrade 7-Zip to 24.09"
    await versions.for_case(_Db(), case)  # type: ignore[arg-type]
    assert captured["component"] is None


def test_the_defender_disk_paths_reach_the_stored_row() -> None:
    by_machine = defender_software_by_machine(
        [
            {
                "deviceId": "m1",
                "softwareVendor": "igor_pavlov",
                "softwareName": "7-zip",
                "softwareVersion": "24.09",
                "diskPaths": [MAIN],
            },
            {
                "deviceId": "m1",
                "softwareVendor": "igor_pavlov",
                "softwareName": "7-zip",
                "softwareVersion": "24.09",
                "diskPaths": f"['{BUNDLED}']",
            },
        ]
    )
    entry = by_machine["m1"][0]
    assert entry["install_path"] == [MAIN, BUNDLED]
    merged = identity.merge_software([identity.SourceRecord(source="defender", external_id="m1", software=[entry])])
    assert merged[0]["install_paths"] == [MAIN, BUNDLED]
    assert store._manifest_text(merged[0]["install_paths"], 1000).splitlines() == [MAIN, BUNDLED]
