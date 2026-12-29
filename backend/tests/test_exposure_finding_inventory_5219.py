# SPDX-License-Identifier: Apache-2.0

"""#5219 S4: one matcher in the inventory and the per-source option "Assets from findings".

A finding is kept whatever the inventory holds; it is matched on the one merged asset its asset key or an
identity key names; with ``match_only`` (the default) an unmatched finding stays without an asset, with
``create`` its asset is written as a record owned by the source, never under the source's own asset-sync key.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import exposure_distribution_openaev as openaev
from app.services import exposure_distribution_opencrq as opencrq
from app.services import exposure_finding_inventory as fa
from app.services import exposure_findings

ORG = uuid.UUID("00000000-0000-4000-8000-000000005219")
INTEGRATION = "6b1c9a1e-5219-4e3a-9a33-000000000001"
DEVICE = "0f3b2c1d9e8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c"

INVENTORY = {
    "asset-web": [{"source": "intune", "hostname": "web-01", "fqdn": "web-01.corp.example", "device_id": "e1"}],
    "asset-db": [{"source": "manual", "hostname": "db-01"}],
}


def _finding(asset_key: str, *keys: str, kind: str = "vulnerability") -> dict[str, Any]:
    return {"asset_key": asset_key, "identity_keys": list(keys), "kind": kind}


def test_the_distributors_share_the_one_matcher() -> None:
    assert opencrq.match_asset is fa.match_asset
    assert opencrq.asset_key_index is fa.asset_key_index
    assert openaev.shared.match_asset is fa.match_asset  # type: ignore[attr-defined]


def test_a_finding_matches_on_any_identity_key_and_never_on_a_shared_one() -> None:
    index = fa.asset_key_index(INVENTORY)
    assert fa.match_asset(_finding(DEVICE, "WEB-01.corp.example."), index) == ("asset-web", "")
    assert fa.match_asset(_finding("e1"), index) == ("asset-web", "")
    assert fa.match_asset(_finding(DEVICE, "unknown-host"), index) == ("", "asset_unresolved")
    shared = {"a": [{"hostname": "same"}], "b": [{"hostname": "same"}]}
    assert fa.match_asset(_finding("x", "same"), fa.asset_key_index(shared)) == ("", "asset_unresolved")
    both = _finding("x", "web-01", "db-01")
    assert fa.match_asset(both, index) == ("", "asset_ambiguous")


@pytest.mark.parametrize(
    ("state", "mode"),
    [
        (None, "match_only"),
        ({}, "match_only"),
        ({"assets_from_findings": "create"}, "create"),
        ({"assets_from_findings": "bogus"}, "match_only"),
    ],
)
def test_match_only_is_the_default_option(state: Any, mode: str) -> None:
    assert fa.mode_of(state) == mode


def test_match_only_keeps_an_unmatched_finding_without_an_asset() -> None:
    findings = [_finding(DEVICE, "web-01"), _finding("dev-2", "laptop-07.corp.example", "10.0.0.7")]
    counts, rows = fa.plan(findings, INVENTORY, provider="defender", integration_id=INTEGRATION, mode=fa.MATCH_ONLY)
    assert (counts.matched, counts.unmatched, rows) == (1, 1, [])


def test_create_writes_the_unmatched_asset_from_its_identity_keys() -> None:
    findings = [_finding(DEVICE, "web-01"), _finding("dev-2", "laptop-07.corp.example", "10.0.0.7", "dev-2")]
    counts, rows = fa.plan(findings, INVENTORY, provider="Defender", integration_id=INTEGRATION, mode=fa.CREATE)
    assert (counts.matched, counts.unmatched) == (1, 1)
    (row,) = rows
    assert row["source"] == "defender_findings"  # never the Defender asset sync's own (source, external_id)
    assert row["external_id"] == "dev-2" and row["sync_id"] == f"findings:{INTEGRATION}"
    assert row["name"] == "laptop-07.corp.example" and row["category"] == "host"
    assert (row["fqdn"], row["hostname"], row["ip"]) == ("laptop-07.corp.example", "laptop-07", ["10.0.0.7"])


def test_a_device_id_is_never_read_as_a_host_name() -> None:
    row = fa.asset_row(
        "tenable", INTEGRATION, _finding("4f2a9c1e-0000-4000-8000-000000000001", "4f2a9c1e-0000-4000-8000-000000000001")
    )
    assert row is not None and row["category"] == "generic_asset" and "hostname" not in row


def test_a_code_finding_creates_a_code_repository() -> None:
    row = fa.asset_row(
        "github", INTEGRATION, _finding("acme/payments", "https://github.com/Acme/Payments", kind="code_flaw")
    )
    assert row is not None
    assert (row["category"], row["subcategory"]) == ("source_code", "code_repository")
    assert row["url"] == "https://github.com/acme/payments" and row["name"] == "acme/payments"


def test_every_created_row_is_a_valid_inventory_record() -> None:
    from app.services.inventory.asset_records import validate_asset

    for finding in (
        _finding("dev-2", "laptop-07.corp.example", "10.0.0.7"),
        _finding("acme/payments", kind="code_flaw"),
        _finding("opaque-id"),
    ):
        row = fa.asset_row("defender", INTEGRATION, finding)
        assert row is not None
        assert validate_asset(row)["source"] == row["source"]


def test_an_asset_another_source_now_holds_is_matched_and_not_created_again() -> None:
    others = {**INVENTORY, "asset-laptop": [{"source": "intune", "hostname": "laptop-07"}]}
    counts, rows = fa.plan(
        [_finding("dev-2", "laptop-07.corp.example", "LAPTOP-07")],
        others,
        provider="defender",
        integration_id=INTEGRATION,
        mode=fa.CREATE,
    )
    assert (counts.matched, counts.unmatched, rows) == (1, 0, [])


def test_the_run_carries_the_reconcile_counts_only_when_it_reached_them() -> None:
    bare = exposure_findings.run_status("2026-12-12T19:00:00+00:00", read=3, written=3)
    assert "matched" not in bare
    run = exposure_findings.run_status(
        "2026-12-12T19:00:00+00:00", read=3, written=3, reconciled=fa.Reconciled(2, 1, 1, 0).as_run()
    )
    assert (run["matched"], run["unmatched"], run["assets_created"], run["assets_removed"]) == (2, 1, 1, 0)


class _Fail:
    async def execute(self, *_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("inventory busy")

    async def rollback(self) -> None:
        return None


async def test_a_reconcile_that_fails_keeps_the_findings_and_says_why() -> None:
    out = await fa.reconcile(_Fail(), ORG, "defender", INTEGRATION, mode=fa.CREATE)  # type: ignore[arg-type]
    assert out.error.startswith("assets from findings: RuntimeError") and out.assets_created == 0


async def test_an_unread_option_is_match_only() -> None:
    assert await fa.modes(_Fail()) == {}  # type: ignore[arg-type]


async def test_set_mode_refuses_an_unknown_value() -> None:
    with pytest.raises(ValueError):
        await fa.set_mode(_Fail(), uuid.uuid4(), provider="defender", mode="always")  # type: ignore[arg-type]


def test_the_option_applies_to_every_findings_reader_and_to_no_inventory_only_source() -> None:
    """S5: the Sources page offers the option on the sources whose reader reconciles here, never elsewhere."""
    from app.services.ctem.sources.code_findings_sync import PROVIDERS
    from app.services.ctem.sources.scanner_findings_sync import READERS

    providers = fa.reader_providers()
    assert providers == frozenset({*READERS, *PROVIDERS})
    assert {"defender", "tenable", "github", "gitlab"} <= providers
    assert not {"intune", "tanium", "aikido", "opencti"} & providers
