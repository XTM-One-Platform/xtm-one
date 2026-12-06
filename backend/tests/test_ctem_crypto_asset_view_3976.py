# SPDX-License-Identifier: Apache-2.0

"""The crypto components of one inventory asset, as the asset page lists them (#3976 slice 5).

Pure functions only: no database.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.services import ctem_crypto_store as store


def test_the_asset_refs_are_its_name_and_its_records_host_keys() -> None:
    records = [
        {"identifiers": {"fqdn": ["Shop.Example.com."], "ip": ["10.0.0.5"], "serial": ["ABC"]}},
        {"identifiers": {"hostname": "shop", "cloud_resource_id": ["ARN:aws:ec2:eu-west-1:1:instance/i-1"]}},
        {"identifiers": None},
    ]
    refs = store.asset_refs("https://shop.example.com:443/login", records)
    assert refs == ["10.0.0.5", "arn:aws:ec2:eu-west-1:1:instance/i-1", "shop", "shop.example.com"]


def test_an_asset_with_no_name_and_no_identifier_has_no_ref() -> None:
    assert store.asset_refs("", [{"identifiers": {}}]) == []


def test_the_view_lists_the_vulnerable_components_first_with_their_source() -> None:
    at = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)
    rows = [
        (
            "tenable",
            [
                {
                    "source": "tenable",
                    "asset": "shop.example.com",
                    "kind": "protocol",
                    "name": "TLS 1.3",
                    "quantum_vulnerable": "no",
                },
                {
                    "source": "tenable",
                    "asset": "shop.example.com",
                    "kind": "algorithm",
                    "name": "RSA",
                    "key_size": 2048,
                    "quantum_vulnerable": "yes",
                },
                {"kind": "nonsense", "name": "x"},
                "not a component",
            ],
            at,
        ),
        (
            "cloudflare",
            [{"asset": "shop.example.com", "kind": "certificate", "name": "ECDSA P-256", "quantum_vulnerable": "yes"}],
            None,
        ),
    ]
    view = store.asset_view(rows)
    assert [(c["name"], c["source"]) for c in view["items"]] == [
        ("RSA", "tenable"),
        ("ECDSA P-256", "cloudflare"),
        ("TLS 1.3", "tenable"),
    ]
    assert view["items"][0]["read_at"] == at.isoformat()
    assert view["items"][1]["read_at"] is None
    assert view["total"] == 3
    assert view["counts"]["quantum_vulnerable_yes"] == 2
    assert view["counts"]["protocol"] == 1


def test_the_view_is_cut_at_its_cap_and_the_total_says_so() -> None:
    data = [
        {"asset": "a", "kind": "key", "name": f"RSA key {i}", "quantum_vulnerable": "yes"}
        for i in range(store.ASSET_CAP + 5)
    ]
    view = store.asset_view([("wiz", data, None)])
    assert len(view["items"]) == store.ASSET_CAP
    assert view["total"] == store.ASSET_CAP + 5


def test_an_empty_view() -> None:
    assert store.asset_view([]) == {"items": [], "total": 0, "counts": store.inventory.counts([])}
