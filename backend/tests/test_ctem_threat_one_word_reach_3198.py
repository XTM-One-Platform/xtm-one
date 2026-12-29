# SPDX-License-Identifier: Apache-2.0

"""#3198: on the relevant_threat path a one-word label never reaches a multi-word title by one of its
words, and a reach with no hop version verified goes to validation.

An OpenCTI malware whose software list held ``NGINX Open Source``, ``React Server Components`` and a
Java runtime opened a P3 case on 10 assets: an installed row ``open`` (3 laptops), an npm dependency
``react`` (2 repositories) and 5 Java runtimes matched by vendor and product, none version verified.
"""

from __future__ import annotations

from datetime import date

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 11, 30)
CODE = "Source code"
LAPTOPS = "Laptops"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": CODE, "criticality": "critical"},
                {"name": LAPTOPS, "criticality": "high"},
            ],
        }
    )


def _reacher(
    name: str,
    labels: list[str],
    primary_asset: str,
    *,
    repository: bool = False,
    os_family: str = "",
    versions: dict[str, set[str]] | None = None,
) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={label.lower(): label for label in labels},
        repository=repository,
        os_family=os_family,
    )
    for label, found in (versions or {}).items():
        reacher.versioned.add(label)
        reacher.versions[label] = set(found)
    reacher.links.append((pa.Link(pa.primary_asset_key(primary_asset), "rule", ("used_by",)), "asset", name))
    return reacher


def _threat(*software: str) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref="Malware-X",
        subject_label="Malware-X",
        source_provider="opencti",
        evidence={"stix_type": "malware"},
        threat_software=tuple(software),
        threat_lookup="read",
    )


def _cve(*software: str) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"software": list(software), "cvss": 9.8},
    )


def _index(*, java_versions: dict[str, set[str]] | None = None) -> pa.PrimaryAssetIndex:
    reachers = [
        _reacher("LAPTOP-1", ["open"], LAPTOPS, os_family="Windows"),
        _reacher("filigran/web", ["react"], CODE, repository=True),
        _reacher("LAPTOP-2", ["OpenJDK Runtime"], LAPTOPS, os_family="Windows", versions=java_versions),
    ]
    return pa.PrimaryAssetIndex(loaded=True, reachers=reachers)


def test_one_word_in_title_shapes() -> None:
    assert pa.one_word_in_title("open", "NGINX Open Source")
    assert pa.one_word_in_title("react", "React Server Components")
    assert not pa.one_word_in_title("nginx", "NGINX Open Source")
    assert not pa.one_word_in_title("open", "Open")
    assert not pa.one_word_in_title("nginx", "nginx_plus")


def test_the_threat_reach_takes_no_one_word_hop_but_keeps_the_product_word() -> None:
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[
            _reacher("LAPTOP-1", ["open"], LAPTOPS, os_family="Windows"),
            _reacher("filigran/web", ["react"], CODE, repository=True),
            _reacher("SRV-1", ["nginx"], LAPTOPS, os_family="Linux"),
        ],
    )
    hops = index.reach(["NGINX Open Source", "React Server Components"], titles_by_word=False)
    assert {h["asset"] for h in hops} == {"SRV-1"}
    totals = index.totals(["NGINX Open Source", "React Server Components"], titles_by_word=False)
    assert sum(t["assets"] for t in totals.values()) == 1


def test_the_vulnerability_reach_is_unchanged() -> None:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_reacher("filigran/web", ["react"], CODE, repository=True)])
    assert [h["asset"] for h in index.reach(["React Server Components"])] == ["filigran/web"]
    decision = gate.decide(_profile(), _cve("React Server Components"), primary_assets=index, today=TODAY)
    assert [h["asset"] for h in decision.record["reconcile"]["primary_assets"]] == ["filigran/web"]


def test_the_reproduction_goes_to_validation() -> None:
    decision = gate.decide(
        _profile(),
        _threat("NGINX Open Source", "React Server Components", "OpenJDK Runtime"),
        primary_assets=_index(),
        today=TODAY,
    )
    hops = decision.record["reconcile"]["primary_assets"]
    assert {h["asset"] for h in hops} == {"LAPTOP-2"}
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"] == {"assets": 1, "kind": "unverified_threat_reach"}
    assert decision.severity is None


def test_a_verified_affected_version_keeps_the_threat_in_scope() -> None:
    decision = gate.decide(
        _profile(),
        _threat("NGINX Open Source", "React Server Components", "OpenJDK Runtime 17.0.1"),
        primary_assets=_index(java_versions={"OpenJDK Runtime": {"17.0.1"}}),
        today=TODAY,
    )
    hops = decision.record["reconcile"]["primary_assets"]
    assert [h["version_verified"] for h in hops] == [True]
    assert decision.record["reason_code"] != "version_not_verified"
    assert decision.record["scope"]["criticality"] == "high"


def _record(path: str) -> dict[str, object]:
    name_hop = {"asset": "LAPTOP-1", "reference": "Citrix Analytics", "match": "name", "version_verified": False}
    java_hop = {"asset": "LAPTOP-2", "reference": "OpenJDK Runtime", "match": "vendor_product"}
    return {
        "inputs": {"trigger_path": path},
        "reconcile": {"assets": [], "primary_assets": [name_hop, {**java_hop, "version_verified": True}]},
    }


def test_a_threat_case_counts_no_name_only_hop_as_its_asset() -> None:
    assert pa.decision_assets(_record("relevant_threat")) == ["LAPTOP-2"]
    # #3949: a vulnerability case keeps a name-only hop out of its assets too.
    assert pa.decision_assets(_record("new_vulnerability")) == ["LAPTOP-2"]
    # #4420: every other path too: a rule hop with no version verified is never a case asset.
    assert pa.decision_assets(_record("control_decay")) == ["LAPTOP-2"]
