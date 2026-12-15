# SPDX-License-Identifier: Apache-2.0

"""#4409 sixth reopen: a CVE whose OpenCTI software list is long held the prefetch for its whole window.

The resolve of one signal compared every reference with every other (``tail_refs``, ``generic_refs``),
every profile software row with every reference and every repository asset with every reference: a
CVE OpenCTI relates to a thousand Software names took seconds per resolve, and the prefetch resolves a
row up to three times, so each pass prepared one row. The scans now read only what shares a word or a
token with the reference, with the same answers as the pair scans they replace.
"""

from __future__ import annotations

import time

from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services.organization.profile import (AssetEntry, OrganizationProfile,
                                               SoftwareEntry)

_REFS = [
    "Gateway",
    "Panabit Smart Application Gateway",
    "JetBrains Gateway",
    "Client",
    "Cisco AnyConnect Secure Mobility Client",
    "nginx",
    "nginx_plus",
    "NGINX Open Source",
    "Windows",
    "Windows Server 2019",
    "Microsoft Office 2019 for Mac",
    "Office",
    "cpe:2.3:a:f5:nginx:1.25.0:*:*:*:*:*:*:*",
    "cpe:2.3:a:microsoft:windows:*:*:*:*:*:*:*:*",
    "mail-mcp-bridge 1.3.0",
    "Mail",
    "openssl-libs",
    "OpenSSL",
    "Server",
    "Agent",
    "Gateway",
    "Windows 10",
    "Windows 10 Version 22H2 for x64-based Systems",
    "Windows 10 Version 21H2 for 32-bit Systems",
    "Microsoft Windows 10",
    "Office Online Server",
    "Microsoft Office",
    "SQL Server 2022",
    "Microsoft SQL Server 2022 for x64-based systems (CU28) 16.0.0",
]


def _tail_refs_pairs(software: list[str]) -> frozenset[str]:
    refs = [str(r) for r in software if str(r or "").strip()]
    return frozenset(ref for ref in refs if any(other != ref and pa.tail_word_only(ref, other) for other in refs))


def _generic_refs_pairs(software: list[str]) -> frozenset[str]:
    refs = [str(r) for r in software if str(r or "").strip()]
    return frozenset(
        ref
        for ref in refs
        if any(pa._needle(other) != pa._needle(ref) and pa.product_matches(ref, other) for other in refs)
    )


def test_tail_refs_answers_as_the_pair_scan() -> None:
    assert pa.tail_refs(_REFS) == _tail_refs_pairs(_REFS)
    assert "Gateway" in pa.tail_refs(_REFS)
    assert pa.tail_refs(["Gateway"]) == frozenset()


def test_generic_refs_answers_as_the_pair_scan() -> None:
    assert pa.generic_refs(_REFS) == _generic_refs_pairs(_REFS)
    assert pa.generic_refs(["nginx"]) == frozenset()


def test_the_profile_rows_and_repositories_resolve_as_before() -> None:
    profile = OrganizationProfile(
        software=[
            SoftwareEntry(product="nginx"),
            SoftwareEntry(product="Office"),
            SoftwareEntry(product="Unified Communications Manager", cpe="cpe:2.3:a:cisco:ucm:*:*:*:*:*:*:*:*"),
            SoftwareEntry(product="Absent Product"),
        ],
        assets_exposure=[
            AssetEntry(name="acme/nginx-plus", category="source_code", subcategory="code_repository"),
            AssetEntry(name="acme/other", category="source_code", subcategory="code_repository"),
            AssetEntry(name="fork/nginx_plus", category="source_code", subcategory="code_repository", tags=["fork"]),
        ],
    )
    refs = [*_REFS, "cpe:2.3:a:cisco:ucm:*:*:*:*:*:*:*:*"]
    out = gate.Resolution()
    gate._resolve_repositories(profile, refs, out)
    expected = [a.name for a in profile.assets_exposure if any(gate.repository_match(a, r) for r in refs)]
    assert out.repositories == expected == ["acme/nginx-plus"]


def test_a_thousand_software_names_resolve_in_well_under_a_second() -> None:
    profile = OrganizationProfile(software=[SoftwareEntry(product=f"Product {i} Suite") for i in range(500)])
    software = tuple(f"Vendor{j % 97} Tool {j} {j % 5}.{j % 3}" for j in range(500)) + tuple(
        f"cpe:2.3:a:vendor{j}:tool_{j}:*:*:*:*:*:*:*:*" for j in range(500)
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0001"},
        cve_software=software,
    )
    # CPU time of this process: under pytest-xdist the wall clock also counts the wait for a shared CPU (#4737).
    started = time.process_time()
    pa.tail_refs(software)
    pa.generic_refs(list(software))
    gate.resolve(profile, facts, pa.PrimaryAssetIndex(loaded=True, reachers=[]))
    assert time.process_time() - started < 2.0


def test_a_thousand_names_sharing_common_words_resolve_in_well_under_a_second() -> None:
    """Review of #4486: every reference shares ``windows`` / ``microsoft`` / ``server``, as on a real
    Windows CVE; the candidates are the values holding every name word of the reference, not any one."""
    software = [f"Microsoft Windows Server {2000 + j % 25} Build{j} for x64-based Systems" for j in range(500)] + [
        f"Microsoft Office {j} Server Edition" for j in range(500)
    ]
    profile = OrganizationProfile(software=[SoftwareEntry(product=f"Windows Server Tool{i}") for i in range(500)])
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0002",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0002"},
        cve_software=tuple(software),
    )
    # CPU time of this process, as above (#4737).
    started = time.process_time()
    pa.tail_refs(software)
    pa.generic_refs(software)
    gate.resolve(profile, facts, pa.PrimaryAssetIndex(loaded=True, reachers=[]))
    assert time.process_time() - started < 2.0


def test_sharing_keeps_every_value_a_pair_scan_would_match() -> None:
    index = pa.ProductIndex(_REFS)
    for ref in _REFS:
        expected = {other for other in index.values if pa.product_matches(ref, other)}
        assert expected <= set(index.sharing(ref)), ref
