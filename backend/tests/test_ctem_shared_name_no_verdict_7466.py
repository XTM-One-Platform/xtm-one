# SPDX-License-Identifier: Apache-2.0

"""#7466: a package or an application that only shares the name of a CVE's product gets no version verdict.

An installed version was compared with the range of another product of the same short name: below it a false P1 case
opened, above it the signal was closed as not affected although the product had never been found.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets import product_identity as identity
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

PORTAL = "Customer portal"
NU = ["vnu-jar < 26.12.22", "Nu.Validator", "Nu Html Checker", "validator < 26.12.22"]
BALBOOA = "balbooa.com Balbooa Forms extension for Joomla 1.0-2.4.0"
NO_VERDICT = (False, None, False)
BELOW = (True, "below_fix", False)
NOT_AFFECTED = (False, None, True)


def _asset(label: str, version: str, *, repository: bool = False, os_family: str = "") -> pa.Reacher:
    out = pa.Reacher(name="asset", keys={"asset"}, repository=repository, os_family=os_family)
    pa._add_installed({"asset": out}, [("asset", None, label, version)])
    out.links.append((pa.Link(pa.primary_asset_key(PORTAL), "manual"), "asset", "asset"))
    return out


def _software(name: str, vendor: str = "", cpe: str = "", purl: str = "") -> identity.Software:
    found = identity.identity_of({"name": name, "vendor": vendor, "cpe": cpe, "x_opencti_purl": purl})
    assert found is not None
    return found


def _hop(refs: list[str], asset: pa.Reacher, *rows: identity.InstalledRow, **flaw: Any) -> dict[str, Any]:
    """The one hop of *asset*: a name match always reaches the gate, whatever is known of the product."""
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[asset])
    known = pa.FlawVersions(software=tuple(refs), **flaw)
    keys_of = index.identity_keys(refs)
    named = {ref: known.named_software(ref) for ref in keys_of}
    others = identity.rows_of_other_products(rows, keys_of, named)
    hops = index.reach(refs, fixed_version=replace(known, other_rows=frozenset(others)))
    assert len(hops) == 1
    return hops[0]


def _verdict(hop: dict[str, Any]) -> tuple[bool, str | None, bool]:
    return hop["version_verified"], hop["version_basis"], hop["version_not_affected"]


def _npm(name: str, version: str) -> identity.InstalledRow:
    return identity.InstalledRow(name, version, purl=f"pkg:npm/{name}@{version}")


@pytest.mark.parametrize("version", ["13.15.35", "27.0.0"])
@pytest.mark.parametrize(
    "known",
    [
        (),
        (_software("Nu.Validator", "validator"), _software("validator", "validator"), _software("validator", "nu.validator")),
    ],
    ids=["names", "vendors"],
)  # fmt: skip
def test_the_name_of_a_package_is_whole(known: Any, version: str) -> None:
    """``validator`` is not ``Nu.Validator``, whether or not OpenCTI says who makes it."""
    hop = _hop(NU, _asset("validator", version, repository=True), _npm("validator", version), products=known)
    assert hop["match"] == "name"
    assert _verdict(hop) == NO_VERDICT


@pytest.mark.parametrize("version", ["1.0.0.0", "16.0.1.0"])
@pytest.mark.parametrize("known", [False, True], ids=["names", "vendors"])
def test_a_type_word_after_the_name_makes_a_longer_name(version: str, known: bool) -> None:
    rows = [identity.InstalledRow("microsoft forms", version, "Microsoft Corporation")] if known else []
    products = (_software("Forms", "Balbooa"),) if known else ()
    refs = ["Forms"] if known else ["Forms", BALBOOA]
    hop = _hop(refs, _asset("Microsoft Forms", version), *rows, products=products, ranges=((BALBOOA, "1.0-2.4.0"),))
    assert hop["match"] == "name"
    assert _verdict(hop) == NO_VERDICT


@pytest.mark.parametrize("version", ["0.5.0", "18.0.0"])
def test_a_package_that_adds_a_word_to_a_vendor_s_product_is_another_one(version: str) -> None:
    hop = _hop(
        ["Relay"],
        _asset("relay-runtime", version, repository=True),
        _npm("relay-runtime", version),
        products=(_software("Relay 0", "No-Instructions"), _software("Relay 0.8.0", "No-Instructions")),
        ranges=(("Relay 0", "<0.7.7"), ("Relay 0.8.0", "<0.8.8")),
    )
    assert _verdict(hop) == NO_VERDICT


@pytest.mark.parametrize(("version", "verdict"), [("8.1.0", BELOW), ("8.17.3", NOT_AFFECTED)])
@pytest.mark.parametrize(
    "known",
    [
        (),
        (_software("ws", "websockets"),),
        (_software("ws", purl="pkg:npm/ws"),),
        (_software("ws", cpe="cpe:2.3:a:ws_project:ws:*:*:*:*:*:node.js:*:*"),),
        (_software("ws", "websockets"), _software("ws", purl="pkg:pypi/ws")),
    ],
    ids=["name", "vendor", "purl", "cpe", "one-agrees"],
)
def test_the_package_itself_keeps_its_verdict(known: Any, version: str, verdict: Any) -> None:
    asset = _asset("ws", version, repository=True)
    assert _verdict(_hop(["ws"], asset, _npm("ws", version), products=known, fixes=("8.17.1",))) == verdict


@pytest.mark.parametrize("stated", ["websockets ws", "ws-project ws"], ids=["vendor", "project"])
def test_the_vendor_a_source_writes_first_makes_no_longer_name_of_a_package(stated: str) -> None:
    asset = _asset("ws", "8.1.0", repository=True)
    known = {"products": (_software("ws", "websockets"),), "fixes": ("8.17.1",), "named": ((stated, "8.17.1"),)}
    assert _verdict(_hop(["ws"], asset, _npm("ws", "8.1.0"), **known)) == BELOW


def test_a_package_of_another_registry_is_another_product() -> None:
    asset = _asset("debug", "4.4.1", repository=True)
    products = (_software("debug", purl="pkg:gem/debug"),)
    assert _verdict(_hop(["debug"], asset, _npm("debug", "4.4.1"), products=products, fixes=("1.11.2",))) == NO_VERDICT


@pytest.mark.parametrize(("version", "verdict"), [("120.0", BELOW), ("134.0", NOT_AFFECTED)])
def test_firefox_on_mozilla_firefox_is_unchanged(version: str, verdict: Any) -> None:
    row = identity.InstalledRow("mozilla firefox", version, "Mozilla Corporation")
    products = (_software("Firefox", "mozilla"), _software("Mozilla Firefox", "Mozilla"))
    asset = _asset("Mozilla Firefox", version)
    assert _verdict(_hop(["Firefox"], asset, row, products=products, fixes=("133.0",))) == verdict


def test_the_row_of_another_product_does_not_hide_the_product_beside_it() -> None:
    asset = _asset("Microsoft Forms", "16.0")
    pa._add_installed({"asset": asset}, [("asset", None, "Balbooa Forms", "2.4.5")])
    rows = [
        identity.InstalledRow("microsoft forms", "16.0", "Microsoft Corporation"),
        identity.InstalledRow("balbooa forms", "2.4.5", "Balbooa"),
    ]
    assert _verdict(_hop(["Forms"], asset, *rows, products=(_software("Forms", "Balbooa"),), fixes=("2.4.1",))) == (
        NOT_AFFECTED
    )


def test_a_software_of_another_operating_system_gives_no_verdict() -> None:
    products = (_software("Relay", cpe="cpe:2.3:a:acme:relay:*:*:*:*:*:macos:*:*"),)
    asset = _asset("Relay", "1.0", os_family="Windows")
    assert _verdict(_hop(["Relay"], asset, products=products, fixes=("2.0",))) == NO_VERDICT
    assert _verdict(_hop(["Relay"], _asset("Relay", "1.0", os_family="macOS"), products=products, fixes=("2.0",))) == (
        BELOW
    )


@pytest.mark.parametrize(
    ("entry", "node", "why"),
    [
        # Vendors as two sources write them.
        ({"product": "7-zip", "vendor": "Igor Pavlov"}, {"name": "7 zip", "vendor": "7-zip"}, None),
        ({"product": "node.js", "vendor": "Node.js Foundation"}, {"name": "node js", "vendor": "nodejs"}, None),
        ({"product": "citrix workspace", "vendor": "Cloud Software Group"}, {"name": "workspace", "vendor": "Citrix"}, None),
        ({"product": "chrome", "vendor": "Google LLC"}, {"name": "chrome", "cpe": "cpe:2.3:a:google:chrome:*"}, None),
        ({"product": "acme", "vendor": "Foo Software"}, {"name": "acme", "vendor": "Bar Software"}, "vendor"),
        ({"product": "nvm for windows", "vendor": "Ecor Ventures LLC"}, {"name": "nvm", "vendor": "nvm-sh"}, "vendor"),
        ({"product": "forms"}, {"name": "forms", "vendor": "Balbooa"}, None),
        ({"product": "forms", "vendor": "Microsoft"}, {"name": "forms"}, None),
        # Packages: their registry knows no vendor, their name is whole.
        ({"product": "x", "purl": "pkg:npm/node-forge"}, {"name": "forge", "vendor": "digitalbazaar"}, None),
        ({"product": "x", "purl": "pkg:maven/net.lingala.zip4j/zip4j"}, {"name": "zip4j", "vendor": "srikanth-lingala"}, None),
        ({"product": "x", "purl": "pkg:maven/org.apache.logging.log4j/log4j-core"}, {"name": "log4j", "vendor": "Apache"}, None),
        ({"product": "x", "purl": "pkg:pypi/apache-airflow"}, {"name": "airflow", "vendor": "Apache Software Foundation"}, None),
        ({"product": "x", "purl": "pkg:npm/minio"}, {"name": "minio", "cpe": "cpe:2.3:a:minio:minio:*:*:*:*:*:*:*:*"}, None),
        ({"product": "x", "purl": "pkg:npm/graphql"}, {"name": "graphql", "cpe": "cpe:2.3:a:x:graphql:*:*:*:*:*:drupal:*:*"}, "ecosystem"),
        ({"product": "x", "purl": "pkg:deb/ubuntu/openssl-libs"}, {"name": "openssl", "vendor": "OpenSSL"}, None),
        ({"product": "a", "cpe": "cpe:2.3:a:acme:a:1"}, {"name": "b", "cpe": "cpe:2.3:a:acme:b:1"}, "cpe"),
    ],
)  # fmt: skip
def test_only_what_both_sides_say_removes_a_verdict(entry: Any, node: Any, why: str | None) -> None:
    assert identity.conflict(entry, node, verdict=True) == why


def test_the_signal_s_own_cpe_identifies_a_product_without_opencti() -> None:
    refs = ["Forms", "cpe:2.3:a:balbooa:forms:*:*:*:*:*:joomla\\!:*:*"]
    row = identity.InstalledRow("microsoft forms", "1.0", "Microsoft Corporation")
    assert _verdict(_hop(refs, _asset("Microsoft Forms", "1.0"), row, fixes=("2.4.1",))) == NO_VERDICT


def test_the_identities_of_the_affected_software_leave_their_versions_out(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes: list[Any] = [
        {"name": "Relay 0", "version": "<0.7.7", "vendor": "No-Instructions"},
        {"name": "Relay 0.8.0", "version": "<0.8.8", "vendor": "No-Instructions"},
        {"name": "Nu Html Checker"},
        {"name": "x", "cpe": "cpe:2.3:a:acme:x:1.2:*:*:*:*:node.js:*:*"},
    ]
    relations = [{"from": node} for node in nodes]
    assert cve_reads.affected_identities(relations) == (
        identity.Software("relay", "No-Instructions"),
        identity.Software("x", cpe="cpe:2.3:a:acme:x:*:*:*:*:*:node.js:*:*"),
    )
    monkeypatch.setattr(cve_reads, "MAX_IDENTITIES", 1)
    assert cve_reads.affected_identities(relations) == ()


@pytest.mark.parametrize("version", ["13.15.35", "27.0.0"])
def test_the_gate_opens_no_case_and_closes_nothing(version: str) -> None:
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": PORTAL, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-746600",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-746600", "cvss": 9.8, "kev": True, "software": NU},
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_asset("validator", version, repository=True)])
    decision = gate.decide(profile, facts, today=date(2026, 12, 31), primary_assets=index)
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert len(decision.record["reconcile"]["primary_assets"]) == 1
