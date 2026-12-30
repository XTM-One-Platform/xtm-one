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
