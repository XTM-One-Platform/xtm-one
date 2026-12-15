# SPDX-License-Identifier: Apache-2.0

"""#4671: the scope gate's resolve cost 2.3 s a signal on a production-sized profile and inventory.

The signal inbox's pass log on ctem.one (build 6ddeb0c) still named "gate resolve" the largest part
of a recording, 11 to 16 s a pass, with the worker's CPU saturated. A profile at 5,000 assets, 5,000
inventory devices and a CVE naming a thousand software references found two quadratic loops:
``PrimaryAssetIndex._matching`` asked every reference whether it ran each candidate device (40 million
lookups for 20 signals), and the resolve tested ``asset not in out.assets`` with pydantic equality for
every asset running a matched product (10 million comparisons). These tests hold the answers of the
loops they replace and bound the work per resolve.
"""

from __future__ import annotations

from typing import Any

from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services.organization.profile import (AssetEntry, OrganizationProfile,
                                               SoftwareEntry)


def _reachers(count: int) -> list[pa.Reacher]:
    return [
        pa.Reacher(
            name=f"host-{i}",
            keys={f"host-{i}", f"ext-{i}"},
            products={f"p{j}": f"Vendor{j % 40} Product {j}" for j in range(i % 50, i % 50 + 6)},
            os_family=("windows", "linux", "")[i % 3],
            links=[(pa.Link(primary_asset_key=f"pa-{i % 30}", source="opencrq"), "asset", f"host-{i}")],
        )
        for i in range(count)
    ]


def _old_matching(
    index: pa.PrimaryAssetIndex, software: list[str], keys: list[str] | None, *, keys_only: bool = False
) -> list[tuple[pa.Reacher, str]]:
    """The loop :meth:`PrimaryAssetIndex._matching` ran before #4671, kept as the reference."""
    wanted = {k for k in (keys or []) if k}
    tails = pa.tail_refs(software)
    refs = [(ref, pa.is_family_word(ref)) for ref in software if ref and ref not in tails]
    out: list[tuple[pa.Reacher, str]] = []
    candidates = index._holding(wanted)
    if not keys_only:
        for ref, _is_family in refs:
            candidates |= index._running(ref)
    for i in sorted(candidates):
        reacher = index.reachers[i]
        if keys_only and not wanted & reacher.keys:
            continue
        named = family = ""
        for ref, is_family in refs:
            if (family if is_family else named) or i not in index._running(ref):
                continue
            if is_family:
                if pa.family_reach_allowed(
                    ref, reacher.os_family, repository=reacher.repository, labels=reacher.products.values()
                ):
                    family = ref
            elif pa.platform_compatible(ref, reacher.os_family) and not (
                reacher.repository and pa.is_generic_word(ref)
            ):
                named = ref
                break
        matched = named or family
        if matched or wanted & reacher.keys:
            out.append((reacher, matched))
    return out


def test_matching_answers_as_the_loop_it_replaces() -> None:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=_reachers(600))
    software = [
        "Windows",
        "Vendor3 Product 3",
        "Vendor7 Product 47",
        "Linux",
        "Vendor9 Product 9",
        "Vendor3 Product 3",
        "Other Tool",
    ]
    for keys, keys_only in ((None, False), (["host-4", "ext-9", "nope"], False), (["host-4", "ext-49"], True)):
        new = [(r.name, m) for r, m in index._matching(software, keys, keys_only=keys_only)]
        old = [(r.name, m) for r, m in _old_matching(index, software, keys, keys_only=keys_only)]
        assert new == old
        assert new


def test_an_asset_named_and_running_a_matched_product_is_listed_once() -> None:
    assets = [
        AssetEntry(name=f"host-{i}", external_id=f"ext-{i}", hostname=f"host-{i}", products=["Product A"])
        for i in range(5)
    ]
    # The same asset twice in the profile: equal entries, listed once, as ``not in`` kept it.
    assets.append(assets[2].model_copy())
    profile = OrganizationProfile(software=[SoftwareEntry(product="Product A")], assets_exposure=assets)
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="host-3",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0010"},
        cve_software=("Product A",),
    )
    out = gate.resolve(profile, facts, pa.PrimaryAssetIndex(loaded=True, reachers=[]))
    assert [a.name for a in out.assets] == ["host-3", "host-0", "host-1", "host-2", "host-4"]
    assert out.product_assets == ["host-0", "host-1", "host-2", "host-4"]


def test_a_resolve_reads_each_reference_once_per_match_not_once_per_device() -> None:
    """At 5,000 assets and devices and a CVE naming a thousand software references."""
    assets = [
        AssetEntry(
            name=f"host-{i}.corp.example.com",
            external_id=f"ext-{i}",
            hostname=f"host-{i}",
            products=[f"Vendor{j % 40} Product {j}" for j in range(i % 50, i % 50 + 6)],
        )
        for i in range(5000)
    ]
    profile = OrganizationProfile(
        software=[SoftwareEntry(product=f"Vendor{i % 40} Product {i}") for i in range(500)], assets_exposure=assets
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=_reachers(5000))
    software = (*(f"Other{k} Tool {k}" for k in range(1000)), "Vendor3 Product 3", "Vendor7 Product 47")
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0011",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0011"},
        cve_software=software,
    )
    first = gate.resolve(profile, facts, index)
    assert len(first.product_assets) >= 1000
    running_calls = 0
    real_running = pa.PrimaryAssetIndex._running
    equal_calls = 0
    real_eq = AssetEntry.__eq__

    def counted_running(self: pa.PrimaryAssetIndex, ref: str, **kwargs: Any) -> frozenset[int]:
        nonlocal running_calls
        running_calls += 1
        return real_running(self, ref, **kwargs)

    def counted_eq(self: object, other: object) -> bool:
        nonlocal equal_calls
        equal_calls += 1
        return real_eq(self, other)

    pa.PrimaryAssetIndex._running = counted_running  # type: ignore[method-assign]
    AssetEntry.__eq__ = counted_eq  # type: ignore[method-assign]
    try:
        again = gate.resolve(profile, facts, index)
    finally:
        pa.PrimaryAssetIndex._running = real_running  # type: ignore[method-assign]
        AssetEntry.__eq__ = real_eq  # type: ignore[method-assign]
    assert again.product_assets == first.product_assets
    # Once per reference in reach and once in totals; before #4671, once per reference per candidate device.
    assert running_calls <= 2 * len(software) + 10, running_calls
    # One comparison at most per asset running a product; before #4671, one per asset already listed.
    assert equal_calls <= len(assets), equal_calls
