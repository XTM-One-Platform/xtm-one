# SPDX-License-Identifier: Apache-2.0

"""#4671: the scope gate's resolve read every asset of the profile three times per signal.

The signal inbox's pass log on ctem.one (build a23c58a) named "gate resolve" the largest part of a
recording: 11 to 28 s a pass. Each resolve folded the 5,000 assets of the profile with ``stable_key``
for their names and identity keys, again for the inventory's names and addresses, and read the products
of each. ``ctem_scope_gate.profile_keys`` builds those keys once per profile; these tests hold the
answers to the scans it replaces and bound the resolve at the production-sized profile.
"""

from __future__ import annotations

import time

from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services.organization.profile import (AssetEntry, AssetGroupEntry,
                                               OrganizationProfile,
                                               SoftwareEntry)


def _assets(count: int) -> list[AssetEntry]:
    return [
        AssetEntry(
            name=f"host-{i}.corp.example.com" if i % 3 else f"HOST-{i}",
            category="host",
            external_id=f"ext-{i}" if i % 4 else "",
            hostname=f"host-{i}",
            mac=[f"00:11:22:33:{i // 256 % 256:02x}:{i % 256:02x}"],
            ip=[f"10.0.{i // 256 % 256}.{i % 256}"],
            products=[f"Product {j}" for j in range(i % 7, i % 7 + 5)],
        )
        for i in range(count)
    ]


def _old_named(profile: OrganizationProfile, wanted: set[str], identity_keys: set[str]) -> list[AssetEntry]:
    out = []
    for asset in profile.assets_exposure:
        key = gate.stable_key
        names = {key(asset.name), key(asset.external_id), key(asset.hostname)} - {""}
        if names & wanted or (identity_keys and identity_keys & gate.asset_identity_keys(asset)):
            out.append(asset)
    return out


def _old_known(profile: OrganizationProfile) -> set[str]:
    known: set[str] = set()
    for asset in profile.assets_exposure:
        known |= {gate.stable_key(asset.name), gate.stable_key(asset.external_id), gate.stable_key(asset.hostname)}
        known |= {gate.stable_key(ip) for ip in asset.ip}
    return known


def _old_running(profile: OrganizationProfile, products: set[str]) -> list[AssetEntry]:
    return [a for a in profile.assets_exposure if products & {t.lower() for t in a.products}]


def test_the_index_answers_as_the_scans_it_replaces() -> None:
    profile = OrganizationProfile(assets_exposure=_assets(300))
    keys = gate.profile_keys(profile)
    wanted = {"host-3", "host-4.corp.example.com", "ext-8", "nope"}
    identity = {"mac:001122330007", "ext-12"}
    named = [profile.assets_exposure[i] for i in keys.assets_named(wanted, identity)]
    assert named == _old_named(profile, wanted, identity)
    assert set(keys.known) == _old_known(profile)
    products = {"product 2", "product 9"}
    assert [profile.assets_exposure[i] for i in keys.assets_running(products)] == _old_running(profile, products)


def test_the_index_is_kept_per_profile_and_rebuilt_when_its_assets_grow() -> None:
    profile = OrganizationProfile(assets_exposure=_assets(10))
    first = gate.profile_keys(profile)
    assert gate.profile_keys(profile) is first
    profile.assets_exposure.append(AssetEntry(name="late-host"))
    again = gate.profile_keys(profile)
    assert again is not first
    assert again.assets_named({"late-host"}, set()) == [10]


def test_resolve_answers_as_before_on_assets_groups_and_unmatched() -> None:
    profile = OrganizationProfile(
        software=[SoftwareEntry(product="Product 3")],
        assets_exposure=_assets(50),
        asset_groups=[AssetGroupEntry(name="dmz")],
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0001", "assets": ["host-7", "ghost-1", "10.0.0.9"]},
        cve_software=("Product 3",),
    )
    out = gate.resolve(profile, facts, pa.PrimaryAssetIndex(loaded=True, reachers=[]))
    assert [a.name for a in out.assets] == ["host-7.corp.example.com"]
    assert out.unmatched_assets == ["ghost-1"]
    loose = gate.resolve(
        profile,
        gate.SignalFacts(
            trigger_path="new_vulnerability",
            lens="world",
            subject_kind="vulnerability",
            subject_ref="CVE-2026-0002",
            source_provider="opencti",
            evidence={"cve": "CVE-2026-0002"},
            cve_software=("Product 3",),
        ),
        pa.PrimaryAssetIndex(loaded=True, reachers=[]),
    )
    assert loose.product_assets == [a.name for a in _old_running(profile, {"product 3"})]


def test_a_resolve_on_five_thousand_assets_reads_the_index_not_the_assets() -> None:
    profile = OrganizationProfile(
        software=[SoftwareEntry(product=f"Product {i}") for i in range(500)], assets_exposure=_assets(5000)
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0003",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0003", "assets": ["host-7", "ghost-1"]},
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[])
    gate.resolve(profile, facts, index)  # builds the profile's keys once
    calls = 0
    real = gate.stable_key

    def counted(value: object) -> str:
        nonlocal calls
        calls += 1
        return real(value)

    gate.stable_key = counted  # type: ignore[assignment]
    try:
        started = time.process_time()
        for _ in range(20):
            gate.resolve(profile, facts, index)
        spent = time.process_time() - started
    finally:
        gate.stable_key = real  # type: ignore[assignment]
    # Before #4671 each resolve folded every asset (about 20,000 stable_key calls a resolve here).
    assert calls < 20 * 100
    assert spent < 1.0
