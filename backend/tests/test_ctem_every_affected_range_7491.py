# SPDX-License-Identifier: Apache-2.0

"""#7491: a product a CVE states several affected ranges of is judged on every one of them (pure).

A CVE often states one range per release branch. Each asset was judged on the first range alone, so a version another
range covers was called not affected and the signal was discarded.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_flaw, case_versions, version_verdict
from app.services.ctem.assets import device_versions as dv
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets.product_identity import Software
from app.services.ctem.cases import case_fixes
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

ACME = "acme-sockets"
RANGES = [(">= 6.0.0", "< 6.2.9"), (">= 2.0.0", "< 5.2.10"), (">= 8.0.0", "< 8.23.4"), (">= 7.0.0", "< 7.5.16")]
REFS = [f"{ACME} {low}, {end}" for low, end in RANGES]
STATED = tuple((f"{ACME} {low[3:]}", end.replace(" ", "")) for low, end in RANGES)
COVERS = {"6.2.0": REFS[0], "5.2.0": REFS[1], "8.18.0": REFS[2], "7.5.0": REFS[3]}
CLOSED = ("discarded", "version_not_affected")
HELD = ("to_validate", "version_not_verified")


def _asset(*rows: tuple[str, str | None], repository: bool = False, os_family: str = "") -> pa.Reacher:
    out = pa.Reacher(name="asset-1", keys={"asset-1"}, repository=repository, os_family=os_family)
    for label, version in rows:
        out.products[label.lower()] = label
        if version is not None:
            out.versioned.add(label)
            out.versions.setdefault(label, set()).add(version)
    out.links.append((pa.Link(pa.primary_asset_key("Portal"), "manual"), "asset", out.name))
    return out


def _hop(asset: pa.Reacher, refs: list[str], flaw: pa.Fixes = None) -> dict[str, Any]:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[asset])
    [hop] = index.reach(refs, fixed_version=flaw)
    return hop


def _verdict(hop: dict[str, Any]) -> str:
    assert not (hop["version_verified"] and hop["version_not_affected"])
    return "affected" if hop["version_verified"] else "not affected" if hop["version_not_affected"] else "unverified"


def _flaw(refs: list[str], **facts: Any) -> pa.FlawVersions:
    return pa.FlawVersions(ranges=STATED, software=tuple(refs), **facts)


@pytest.mark.parametrize("repository", [True, False])
@pytest.mark.parametrize("installed", COVERS)
def test_a_version_any_range_covers_is_affected_in_every_order(installed: str, repository: bool) -> None:
    for refs in map(list, itertools.permutations(REFS)):
        for flaw in (None, _flaw(refs)):
            hop = _hop(_asset((ACME, installed), repository=repository), refs, flaw)
            assert (_verdict(hop), hop["version_basis"], hop["reference"]) == ("affected", "range", COVERS[installed])


@pytest.mark.parametrize("repository", [True, False])
@pytest.mark.parametrize("installed", ["8.23.4", "7.5.16", "6.2.9", "5.2.10", "9.0.0"])
def test_a_version_every_range_excludes_is_not_affected_in_every_order(installed: str, repository: bool) -> None:
    for refs in map(list, itertools.permutations(REFS)):
        assert _verdict(_hop(_asset((ACME, installed), repository=repository), refs, _flaw(refs))) == "not affected"


@pytest.mark.parametrize("bare", [ACME, f"cpe:2.3:a:acme:{ACME}:*:*:*:*:*:*:*:*"])
@pytest.mark.parametrize("known", [True, False])
def test_a_reference_with_no_version_changes_no_answer(bare: str, known: bool) -> None:
    for refs in ([bare, *REFS], [*REFS, bare]):
        flaw = _flaw(refs) if known else None
        for installed, cited in COVERS.items():
            hop = _hop(_asset((ACME, installed)), refs, flaw)
            assert (_verdict(hop), hop["reference"]) == ("affected", cited)
        assert _verdict(_hop(_asset((ACME, "8.23.4")), refs, flaw)) == "not affected"


def test_an_unread_version_stays_unverified() -> None:
    assert _verdict(_hop(_asset((ACME, None)), REFS, _flaw(REFS))) == "unverified"


def test_an_affected_and_a_fixed_version_on_one_asset_is_affected() -> None:
    asset = _asset((ACME, "8.23.4"), (ACME, "7.5.0"))
    assert _verdict(_hop(asset, REFS, _flaw(REFS))) == "affected"


def test_a_version_on_another_numbering_than_one_range_stays_unverified() -> None:
    refs = ["Acme Suite >= 6.0, < 6.2.9", "Acme Suite >= 10.0.20000.1, < 10.0.20000.900"]
    for ordered in (refs, refs[::-1]):
        assert _verdict(_hop(_asset(("Acme Suite", "nightly")), ordered)) == "unverified"
        assert _verdict(_hop(_asset(("Acme Suite", "6.1")), ordered)) == "affected"
    numbered = ["Acme Suite < 2.4", "Acme Suite < 20348.900"]
    assert version_verdict.other_scale("3.1", "20348.900")
    for ordered in (numbered, numbered[::-1]):
        assert _verdict(_hop(_asset(("Acme Suite", "3.1")), ordered)) == "unverified"


def test_each_listed_version_is_read_when_no_fix_is_known() -> None:
    refs = ["acme 8.0.1", "acme 8.1.0"]
    for ordered in (refs, refs[::-1]):
        hop = _hop(_asset(("acme", "8.1.0")), ordered)
        assert (hop["version_basis"], hop["reference"]) == ("exact", "acme 8.1.0")
        # Listed versions alone never prove that another one is safe (#5238).
        assert _verdict(_hop(_asset(("acme", "8.2.0")), ordered)) == "unverified"


def test_the_range_of_another_product_says_nothing() -> None:
    refs = ["Acme Reader >= 1.0, < 2.0", "Acme Writer >= 3.0, < 4.0"]
    for ordered in (refs, refs[::-1]):
        assert _verdict(_hop(_asset(("Acme Reader", "3.5")), ordered)) == "not affected"
        assert _verdict(_hop(_asset(("Acme Writer", "3.5")), ordered)) == "affected"


def test_two_vendors_of_one_product_name_are_two_products() -> None:
    one, two = (f"cpe:2.3:a:{vendor}:forms:{v}:*:*:*:*:*:*:*" for vendor, v in (("acme", "1.0.1"), ("globex", "2.0.1")))
    assert pa.same_products([one, two, "forms < 3.0"], pa.FlawVersions()) == {}
    products = (Software("forms", "Acme"), Software("forms", "Globex"))
    assert pa.same_products([one, "forms < 3.0"], pa.FlawVersions(products=products)) == {}
    assert set(pa.same_products([one, "forms < 3.0"], pa.FlawVersions())) == {one, "forms < 3.0"}


def test_a_release_of_an_operating_system_is_judged_on_its_own_build() -> None:
    refs = ["Windows 10 Version 1607 < 10.0.14393.9234", "Windows 10 Version 1809 < 10.0.17763.9487"]
    for ordered in (refs, refs[::-1]):
        for installed, said in {
            "10.0.17763.9000": "affected",
            "10.0.17763.9487": "not affected",
            "10.0.14393.9000": "affected",
            # Below the end of the 1809 range, which is not its own.
            "10.0.14393.9234": "not affected",
        }.items():
            asset = _asset(("Windows 10", installed), os_family="Windows")
            asset.os_builds = {installed}
            assert _verdict(_hop(asset, ordered)) == said, (ordered, installed)


def test_a_build_before_the_release_is_not_its_whole_line() -> None:
    refs = ["Acme Shell 7.6 7.6.0", *(f"cpe:2.3:a:acme:shell:7.6:{u}:*:*:*:*:*:*" for u in ("preview4", "rc1"))]
    flaw = pa.FlawVersions(fixes=("7.6.5",), ranges=((refs[0], "<7.6.5"),), software=tuple(refs))
    for ordered in map(list, itertools.permutations(refs)):
        assert _verdict(_hop(_asset(("Acme Shell", "7.6.11.0")), ordered, flaw)) == "not affected"
        assert _verdict(_hop(_asset(("Acme Shell", "7.6.2")), ordered, flaw)) == "affected"
    assert pa.reference_versions("cpe:2.3:a:acme:shell:7.6:sp1:*:*:*:*:*:*") == (("=", "7.6"),)


def test_a_listed_version_another_goes_on_from_is_not_its_whole_line() -> None:
    refs = [f"cpe:2.3:a:acme:{ACME}:{v}:*:*:*:*:*:*" for v in ("7.6:-", "7.6.1:*", "7.6.2:*")]
    known = pa.FlawVersions(fixes=("7.6.5",), software=tuple(refs))
    for ordered in map(list, itertools.permutations(refs)):
        assert _verdict(_hop(_asset((ACME, "7.6.11")), ordered, known)) == "not affected"
        assert _verdict(_hop(_asset((ACME, "7.6.11")), ordered)) == "unverified"
        for installed in ("7.6", "7.6.0", "7.6.2"):
            assert _verdict(_hop(_asset((ACME, installed)), ordered)) == "affected"


def test_every_release_of_one_system_is_read_on_its_own_fix() -> None:
    ranges = (
        ("Windows 11 Version 23H2 10.0.22631.0", "<10.0.22631.7900"),
        ("Windows 11 Version 25H2 10.0.26200.0", "<10.0.26200.10248"),
    )
    refs = [name for name, _end in ranges]
    flaw = pa.FlawVersions(fixes=("10.0.22631.7900", "10.0.26200.10248"), ranges=ranges, software=tuple(refs))
    for ordered in (refs, refs[::-1]):
        for installed, said in {
            "10.0.22631.7711": "affected",
            "10.0.22631.7900": "not affected",
            "10.0.26200.9911": "affected",
            "10.0.26200.10248": "not affected",
        }.items():
            asset = _asset(("windows_11", installed), os_family="Windows")
            asset.os_builds = {installed}
            assert _verdict(_hop(asset, ordered, flaw)) == said, (ordered, installed)


def test_a_release_line_the_product_names_is_judged_on_its_own_range() -> None:
    refs = ["Acme Shell 7.7 1.0.0", "Acme Shell 7.6 7.6.0"]
    ends = ("<7.7.0", "<7.6.10")
    flaw = pa.FlawVersions(
        fixes=("7.6.10", "7.7.0"),
        named=(("Acme Shell 7.7", "7.7.0"), ("Acme Shell 7.6", "7.6.10")),
        ranges=tuple(zip(refs, ends, strict=True)),
        software=tuple(refs),
    )
    for ordered in (refs, refs[::-1]):
        for installed, said in {"7.6.11": "not affected", "7.6.9": "affected", "7.7.0": "not affected"}.items():
            assert _verdict(_hop(_asset(("Acme Shell", installed)), ordered, flaw)) == said, (ordered, installed)


def test_a_range_written_in_the_name_is_no_part_of_the_product() -> None:
    texts = ("< 5.2.9", ">= 8.0.0, < 8.23.2")
    ranges = tuple((f"acme {text}", text) for text in texts)
    assert [version_verdict.stated_ranges(*pair) for pair in ranges] == [("acme", [text]) for text in texts]
    for stated in (ranges, ranges[::-1]):
        flaw = pa.FlawVersions(fixes=("5.2.9", "8.23.2"), ranges=stated, software=("acme",))
        for installed, said in {"8.23.1": "affected", "8.23.2": "not affected", "5.2.8": "affected"}.items():
            assert _verdict(_hop(_asset(("acme", installed), repository=True), ["acme"], flaw)) == said, installed


def _group(*rows: tuple[str, str], repository: bool = False) -> dv.DeviceGroup:
    return dv.DeviceGroup(
        rows=tuple((dv.INSTALLED, label, v) for label, v in rows),
        count=1,
        devices=((0, uuid.UUID(int=7491)),),
        repository=repository,
        os_family="",
        os_version="",
        os_build="",
    )


@pytest.mark.parametrize("repository", [True, False])
def test_every_inventory_device_is_judged_on_every_range(repository: bool) -> None:
    old = [_group((ACME, v), repository=repository) for v in COVERS]
    fixed = _group((ACME, "8.23.4"), repository=repository)
    for refs in map(list, itertools.permutations(REFS)):
        names = {ref: frozenset({ACME}) for ref in refs}
        assert pa.judge_groups([*old, fixed], refs, _flaw(refs), names) == (old, [], [fixed])


def test_a_second_product_of_the_device_is_judged_on_every_range() -> None:
    refs = ["Acme Reader < 2.0", *REFS]
    device = _group(("Acme Reader", "2.1"), (ACME, "7.5.0"))
    names = {ref: frozenset({"Acme Reader" if ref == refs[0] else ACME}) for ref in refs}
    assert pa.judge_groups([device], refs, _flaw(refs), names)[0] == [device]


def _decide(
    installed: str, refs: list[str], *, label: str = ACME, ranges: tuple[tuple[str, str], ...] = STATED, **evidence: Any
) -> gate.Decision:
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": "Portal", "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-749100",
        source_provider="opencti",
        evidence={"software": refs, "cve": "CVE-2026-749100", "kev": True, "cvss": 9.8, **evidence},
        cve_ranges=ranges,
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_asset((label, installed), repository=True)])
    return gate.decide(profile, facts, primary_assets=index, today=date(2026, 12, 31))


@pytest.mark.parametrize("installed", COVERS)
def test_the_gate_opens_a_case_whatever_the_order(installed: str) -> None:
    for refs in map(list, itertools.permutations(REFS)):
        decision = _decide(installed, refs, fixed_version="6.2.9")
        assert decision.outcome == "case", decision.reason
        [hop] = decision.record["reconcile"]["primary_assets"]
        assert hop["reference"] == COVERS[installed]


def test_the_gate_still_closes_a_version_every_range_excludes() -> None:
    for refs in map(list, itertools.permutations(REFS)):
        decision = _decide("8.23.4", refs, fixed_version="6.2.9")
        assert (decision.outcome, decision.record["reason_code"]) == CLOSED


def test_a_held_signal_opens_on_the_listed_version_it_runs() -> None:
    refs = ["acme 8.0.1", "acme 8.1.0"]
    for ordered in (refs, refs[::-1]):
        assert _decide("8.1.0", ordered, label="acme", ranges=()).outcome == "case"
        held = _decide("8.2.0", ordered, label="acme", ranges=())
        assert (held.outcome, held.record["reason_code"]) == HELD
        assert held.record["version_rule"] == gate.VERSION_RULE


BRANCH_FIXES = ["5.2.10", "6.2.9", "7.5.16", "8.23.4"]


def _signal(ranges: tuple[tuple[str, str], ...] = STATED, **evidence: Any) -> Any:
    return SimpleNamespace(
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-749100",
        subject_label="CVE-2026-749100",
        source_provider="opencti",
        source_external_id=None,
        evidence={"software": [ACME], "cve": "CVE-2026-749100", **evidence},
        decision={"reconcile": {"affected_ranges": [list(pair) for pair in ranges]}},
    )


@pytest.mark.parametrize(
    "named", [{"fixed_version": "6.2.9"}, {"fixes": [{"product": ACME, "fixed_version": "6.2.9"}]}, {}]
)
def test_a_case_holds_the_fix_of_every_branch(named: dict[str, Any]) -> None:
    fix = fix_resolution.fix_of(_signal(**named))
    assert (fix.title, fix.fixed_version) == ("Patch CVE-2026-749100", None)
    assert fix.fixed_versions == {ACME: BRANCH_FIXES}


def test_a_fix_read_later_never_leaves_a_branch_out() -> None:
    opencti = {"CVE-2026-749100": [{"product": ACME, "fixed_version": "6.2.9"}]}
    fixes = case_fixes.case_product_fixes({}, [_signal()], opencti)
    assert fixes == {ACME: BRANCH_FIXES}
    assert case_fixes.case_product_fixes(fixes, [_signal()], opencti) == fixes
    # A case no source names a fix of stays as it was.
    assert case_fixes.case_product_fixes({}, [_signal()]) == {}


def test_one_range_keeps_the_update_its_source_names() -> None:
    fix = fix_resolution.fix_of(_signal(STATED[:1], fixed_version="6.2.9"))
    assert fix.title == f"Apply 6.2.9 to {ACME}"
    named = fix_resolution.fix_of(_signal(recommended_update="KB5099001"))
    assert named.title == f"Apply KB5099001 to {ACME}"


@pytest.mark.parametrize("fixes", [["6.2.9"], BRANCH_FIXES])
def test_the_case_reads_each_version_on_its_own_branch(fixes: list[str]) -> None:
    flaw = case_flaw.CaseFlaw(case_versions.stated_ranges([_signal()]))
    for installed, end in {"5.2.0": "5.2.10", "6.2.0": "6.2.9", "7.5.0": "7.5.16", "8.18.0": "8.23.4"}.items():
        status, _reason, fix = case_versions.status_on_own_line(ACME, installed, fixes, flaw)
        assert (status, fix) == ("below_fixed", end)
        assert case_versions.status_on_own_line(ACME, end, fixes, flaw)[0] == "fixed"


def test_the_signals_of_the_previous_rule_are_decided_again() -> None:
    assert gate.VERSION_RULE >= 7491 and gate.HELD_VERSION_RULE >= 7491


def test_thousands_of_references_and_assets_are_read_once_per_version(monkeypatch: pytest.MonkeyPatch) -> None:
    versions = [f"{a}.{b}.{c}" for a in range(1, 13) for b in range(20) for c in range(20)][:4778]
    refs = [f"{ACME} {v}" for v in versions] + [f"{ACME} >= {n}.0.0, < {n}.5.0" for n in range(20, 220)]
    compared = 0
    satisfies = pa._satisfies

    def _counted(*args: Any) -> bool:
        nonlocal compared
        compared += 1
        return satisfies(*args)

    monkeypatch.setattr(pa, "_satisfies", _counted)
    installed = [versions[-1], "20.1.0", "20.5.0", "219.4.9"]
    assets = [_asset((ACME, installed[n % 4])) for n in range(2000)]
    for n, asset in enumerate(assets):
        asset.name, asset.links = f"asset-{n}", [(pa.Link("portal", "manual"), "asset", f"asset-{n}")]
    index = pa.PrimaryAssetIndex(loaded=True, reachers=assets)
    hops = {hop["asset"]: _verdict(hop) for hop in index.reach(refs)}
    assert [hops[f"asset-{n}"] for n in range(4)] == ["affected", "affected", "not affected", "affected"]
    # Every reference on every asset is 10 million comparisons.
    assert compared <= 20 * (len(refs) + len(assets))
