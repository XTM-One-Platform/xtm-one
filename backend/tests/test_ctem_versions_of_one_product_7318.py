# SPDX-License-Identifier: Apache-2.0

"""#7318: a CVE that lists thousands of versions of one product kept the background process busy for minutes.

The gate asks which references a more specific one of the same list names. Every version of a product was compared
with every other: 4,778 versions took 12 to 23 s of CPU per resolve, in a thread the pass's deadline cannot stop.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate

_VERSIONS = [f"{a}.{b}.{c}" for a in range(1, 13) for b in range(20) for c in range(20)][:4778]


@pytest.mark.parametrize(
    "written",
    [
        "OpenSSL {}",
        "cpe:2.3:a:openssl:openssl:{}:*:*:*:*:*:*:*",
        "mail-mcp-bridge {}",
        "Microsoft Windows 10 Version 22H2 for x64-based Systems 10.0.{}",
    ],
)
def test_the_versions_of_one_product_are_not_compared_with_each_other(
    written: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    compared = 0
    matches = pa.product_matches

    def _counted(*args: Any, **kwargs: Any) -> bool:
        nonlocal compared
        compared += 1
        return matches(*args, **kwargs)

    monkeypatch.setattr(pa, "product_matches", _counted)
    refs = [written.format(version) for version in _VERSIONS]
    pa.generic_refs(refs)
    # Every pair is 22 million comparisons. What is left: the versions written with the same numbers (1.0.2, 2.0.1).
    assert compared <= 50 * len(refs)


_NAMES = [
    "OpenSSL",
    "nginx",
    "nginx_plus",
    "Windows",
    "Windows 10",
    "Windows Server 2019",
    "Microsoft Office 2019 for Mac",
    "Office",
    "Client",
    "Gateway",
    "Panabit Smart Application Gateway",
    "mail-mcp-bridge",
    "Mail",
    "openssl-libs",
    "Cisco AnyConnect Secure Mobility Client",
    "AnyConnect Secure Mobility Client",
    "Microsoft SQL Server 2022 for x64-based systems (CU28)",
    "SQL Server 2022",
    "macOS",
    "tenant-my.sharepoint.com-1A2B",
    "SharePoint",
    "OnlyOffice Workspace",
    "Workspace",
]
_VERSIONED = ["", " 1.0", " 1.0.2", " 1.0.2k", " (1.0.2)", " < 1.0.2", " >= 1.0, < 2.0", " v2", " 2019", "_1.0"]
_CPES = [
    "cpe:2.3:a:openssl:openssl:1.0.2:*:*:*:*:*:*:*",
    "cpe:2.3:a:trueconf:client:8.0:*:*:*:*:*:*:*",
    "cpe:/a:f5:nginx:1.2",
    "cpe:2.3:o:microsoft:windows_10:*:*:*:*:*:*:*:*",
    "cpe:2.3:a:*:server:1:*:*:*:*:*:*:*",
]


def test_the_answers_are_those_of_a_scan_of_every_pair() -> None:
    pick = random.Random(7318)  # noqa: S311 - fixed lists, no secret
    for _ in range(150):
        refs = [pick.choice(_NAMES) + pick.choice(_VERSIONED) for _ in range(25)] + pick.sample(_CPES, 3)
        assert pa.generic_refs(refs) == {
            ref
            for ref in refs
            if any(pa._needle(other) != pa._needle(ref) and pa.product_matches(ref, other) for other in refs)
        }
        index = pa.ProductIndex(refs)
        for product in refs:
            read = list(index.sharing(product))
            assert len(read) == len(set(read))
            for matches in (pa.product_matches, gate._product_matches, gate.threat_profile_match):
                assert {v for v in index.values if matches(product, v)} <= set(read), (matches.__name__, product)


_LABELS = [
    *_NAMES,
    *_CPES,
    "Microsoft Windows",
    "Microsoft Office",
    "microsoft_office 2019",
    "TrueConf Client",
    "TrueConf Client 8.1",
    "client for trueconf",
    "OpenSSL (git 1.0.2)",
    "@npmcli/openssl",
    "python3-openssl",
    "mail mcp bridge",
    "mail-mcp-bridge 1.0",
    "(cpe:2.3:a:openssl:openssl)",
    "cpe:/a:trueconf:client",
    "cpe:/a:trueconf:client:www.example.com",
    "cpe:2.3:a:openssl:openssl 1.0",
    "cpe::-:trueconf",
    "@cpe-trueconf",
    "https://openssl.example.com",
    "\u5fae\u8f6f",
    "\u5fae\u8f6f 1.0",
    "\u5fae\u8f6f Office",
    "++",
    ".NET",
    "Windows Software Development Kit - Windows 10.0.19041",
    "",
    "  ",
]


def _scan(index: pa.ProductIndex, ref: Any) -> list[str]:
    """What :meth:`ProductIndex.matching` must answer: every value compared."""
    return [v for v in index.values if index._match(v, str(ref or ""))]


def _written(pick: random.Random, size: int) -> list[str]:
    return [pick.choice(_LABELS) + pick.choice(_VERSIONED) for _ in range(size)]


@pytest.mark.parametrize("values_are_refs", [False, True])
def test_the_inventory_match_answers_what_a_scan_of_every_pair_answers(values_are_refs: bool) -> None:
    every = list(dict.fromkeys(label + version for label in _LABELS for version in _VERSIONED))
    index = pa.ProductIndex(every, values_are_refs=values_are_refs)
    for ref in every:
        expected = _scan(index, ref)
        assert index.matching(ref) == expected, ref
        assert index.any_match(ref) == bool(expected), ref


_WRITTEN = [
    "OpenSSL {}",
    "cpe:2.3:a:openssl:openssl:{}:*:*:*:*:*:*:*",
    "cpe:2.3:a:trueconf:client:{}:*:*:*:*:*:*:*",
    "mail-mcp-bridge {}",
    "Microsoft Edge {}",
    "Microsoft Windows 10 Version 22H2 for x64-based Systems 10.0.{}",
]
#: An inventory where 1,000 labels share the first word of each product, and 200 are versions of it.
_INVENTORY = [
    *(f"{first} Tool{n} Suite" for first in ("OpenSSL", "TrueConf", "Mail", "Microsoft") for n in range(1000)),
    *(
        f"{name} 77.{n}"
        for name in ("OpenSSL", "TrueConf Client", "mail-mcp-bridge", "Microsoft Edge")
        for n in range(200)
    ),
    "OpenSSL",
    "TrueConf Client",
    "mail-mcp-bridge",
    "Microsoft Edge",
    "Microsoft Windows 10",
]


@pytest.mark.parametrize("written", _WRITTEN)
@pytest.mark.parametrize("values_are_refs", [False, True])
def test_the_versions_of_one_product_are_not_each_compared_with_the_inventory(
    written: str, values_are_refs: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    compared = 0
    matches = pa.product_matches

    def _counted(*args: Any, **kwargs: Any) -> bool:
        nonlocal compared
        compared += 1
        return matches(*args, **kwargs)

    refs = [written.format(version) for version in _VERSIONS]
    index = pa.ProductIndex(_INVENTORY, values_are_refs=values_are_refs)
    monkeypatch.setattr(pa, "product_matches", _counted)
    found = [index.matching(ref) for ref in refs]
    # Every label sharing the first word is 2,000 comparisons per version or more.
    assert compared <= 10 * len(refs)
    monkeypatch.setattr(pa, "product_matches", matches)
    assert found[0] and found[0] == _scan(index, refs[0])
    assert found[-1] == _scan(index, refs[-1])


def _index(labels: list[list[str]]) -> pa.PrimaryAssetIndex:
    families = ["Windows", "macOS", "Linux", ""]
    return pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[
            pa.Reacher(
                name=f"host-{i}",
                keys={f"host-{i}"},
                products={f"p{n}": label for n, label in enumerate(held)},
                os_family=families[i % 4],
                versioned=set(held[:2]),
                versions={label: {"1.0.2"} for label in held[:2]},
                repository=i % 5 == 0,
                links=[(pa.Link(primary_asset_key=f"asset-{i % 3}", source="manual"), "asset", f"host-{i}")],
            )
            for i, held in enumerate(labels)
        ],
    )


@pytest.mark.parametrize("titles_by_word", [True, False])
def test_what_a_flaw_reaches_is_what_a_scan_of_every_pair_reaches(
    titles_by_word: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    pick = random.Random(73180)  # noqa: S311 - fixed lists, no secret
    cases = [
        ([_written(pick, 6) for _ in range(20)], _written(pick, 20), pick.choice([None, ["host-3"]])) for _ in range(40)
    ]

    def _answers() -> list[Any]:
        out: list[Any] = []
        for labels, software, keys in cases:
            index = _index(labels)
            hops: list[Any] = []

            def _hop(reacher: pa.Reacher, hop: dict[str, Any], hops: list[Any] = hops) -> None:
                hops.append((reacher.name, dict(hop)))

            reached = index.reach(software, keys, fixed_version="1.0.3", titles_by_word=titles_by_word, on_hop=_hop)
            totals = index.totals(software, keys, fixed_version="1.0.3", titles_by_word=titles_by_word)
            out.append((reached, hops, totals))
        return out

    read = _answers()
    assert any(reached for reached, _hops, _totals in read)
    monkeypatch.setattr(pa.ProductIndex, "matching", _scan)
    assert read == _answers()


def test_the_platform_of_each_version_is_not_read_again_for_each_device(monkeypatch: pytest.MonkeyPatch) -> None:
    read = 0
    compatible = pa.platform_compatible

    def _counted(ref: str, os_family: str) -> bool:
        nonlocal read
        read += 1
        return compatible(ref, os_family)

    monkeypatch.setattr(pa, "platform_compatible", _counted)
    refs = [f"Office for Windows {version}" for version in _VERSIONS[:500]]
    index = _index([["Office"]] * 200)
    reached = index.reach(refs)
    assert reached and all(hop["asset"] not in {"host-1", "host-2"} for hop in reached)
    # One read per version and OS family (four here), never one per version and device (100,000).
    assert read <= 4 * len(refs)


def test_a_cve_software_list_keeps_each_name_once_in_order() -> None:
    relations: list[dict[str, Any]] = [
        {"from": {"name": "OpenSSL 1.0", "cpe": "cpe:2.3:a:openssl:openssl:1.0"}},
        {"from": {"name": " OpenSSL 1.1 ", "cpe": None}},
        {"from": {"name": "OpenSSL 1.0", "cpe": ""}},
        {},
    ]
    names = ["nginx 1.2", "OpenSSL 1.1"]
    cve_reads._add_software(names, relations)
    assert names == ["nginx 1.2", "OpenSSL 1.1", "OpenSSL 1.0", "cpe:2.3:a:openssl:openssl:1.0"]
