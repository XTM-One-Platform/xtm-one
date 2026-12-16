# SPDX-License-Identifier: Apache-2.0

"""#5890: a one-word SBOM package never reaches a CVE of an OS component by name.

A CVE on the Windows kernel driver ``HTTP.sys`` (CPE ``microsoft:windows_11``) reached a code
repository whose SBOM holds the ``http`` package, with ``match: "name"``, and linked the repository
to a Windows patch case it could never close by re-test. A repository runs no operating system: a
reference built for an OS platform, or a CVE whose CPEs are all of part ``o``, never reaches it, and
a one-word package names a dotted reference only before an ecosystem suffix (``Express.js``).
"""

from __future__ import annotations

from app.services import ctem_primary_assets as pa

CODE = "Source code"
WORKSTATIONS = "Employee workstations"
HTTP_SYS = ["HTTP.sys", "cpe:2.3:o:microsoft:windows_11:*"]


def _reacher(name: str, products: dict[str, str], *, os_family: str = "", repository: bool = False) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name, keys={name.lower()}, products=dict(products), os_family=os_family, repository=repository
    )
    target = CODE if repository else WORKSTATIONS
    reacher.links.append((pa.Link(pa.primary_asset_key(target), "rule", ("used_by",)), "asset", name))
    return reacher


def _index() -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[
            _reacher("filigran/api", {"http": "http 0.2.12"}, repository=True),
            _reacher(
                "LAPTOP-W11",
                {"w": "Microsoft Windows 11", "h": "http"},
                os_family="Windows",
            ),
        ],
    )


def test_the_issue_reproduction_reaches_no_repository_and_keeps_the_device() -> None:
    hits = _index().reach(HTTP_SYS)
    assert "filigran/api" not in [h["asset"] for h in hits]
    assert [h["asset"] for h in hits] == ["LAPTOP-W11"]


def test_a_dotted_os_component_name_alone_reaches_no_repository() -> None:
    hits = _index().reach(["HTTP.sys"])
    assert "filigran/api" not in [h["asset"] for h in hits]


def test_a_package_cve_still_reaches_the_repository() -> None:
    hits = _index().reach(["http", "cpe:2.3:a:http_project:http:0.2.12:*:*:*:*:rust:*:*"])
    assert "filigran/api" in [h["asset"] for h in hits]


def test_an_os_named_reference_reaches_no_repository() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True, reachers=[_reacher("filigran/api", {"http": "http"}, repository=True)]
    )
    assert index.reach(["Windows HTTP Protocol Stack"]) == []


def test_the_repository_guard_reads_the_reference_shape() -> None:
    assert not pa.repository_reach_allowed("HTTP.sys", "http")
    assert not pa.repository_reach_allowed("cpe:2.3:o:microsoft:windows_11:*", "http")
    assert pa.repository_reach_allowed("Express.js", "express")
    assert pa.repository_reach_allowed("http", "http")
    assert pa.repository_reach_allowed("react-native-android", "react-native-android")


def test_an_os_only_cpe_list_is_told_from_an_application_one() -> None:
    assert pa.os_only_refs(HTTP_SYS)
    assert not pa.os_only_refs(["http", "cpe:2.3:a:http_project:http:*"])
    assert not pa.os_only_refs(["HTTP.sys"])
    assert not pa.os_only_refs(["cpe:2.3:o:microsoft:windows_11:*", "cpe:2.3:a:microsoft:edge:*"])
