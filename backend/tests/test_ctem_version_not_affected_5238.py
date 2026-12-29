# SPDX-License-Identifier: Apache-2.0

"""#5238: a CVE matched by software name is checked against the running versions the inventory holds.

Three outcomes of a name-only reach on a ``new_vulnerability`` signal:

- an installed version below the CVE's fix (or in its range): verified, the normal gate (unchanged);
- every installed version at or above the fix (or outside the range): ``discarded``,
  ``version_not_affected``, never held as an unknown version;
- no version read, no fix known, or one asset unknown: ``to_validate``, ``version_not_verified``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 12)
WORKSTATIONS = "Employee workstations"
LABEL = "Google Chrome"
FIX = "157.0.8103.50"


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, *versions: str) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={LABEL.lower(): LABEL, "windows": "Windows"},
        os_family="Windows",
        versioned={LABEL} if versions else set(),
        versions={LABEL: set(versions)} if versions else {},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", name))
    return reacher


def _index(*reachers: pa.Reacher) -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(loaded=True, reachers=list(reachers))


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )


def _cve(ref: str = "Google Chrome", *, fixed_version: str | None = FIX) -> gate.SignalFacts:
    evidence: dict[str, object] = {"software": [ref], "cve": "CVE-2026-523801", "cvss": 8.8}
    if fixed_version:
        evidence["fixed_version"] = fixed_version
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-523801",
        source_provider="opencti",
        evidence=evidence,
    )


def _decide(facts: gate.SignalFacts, *reachers: pa.Reacher) -> gate.Decision:
    return gate.decide(_profile(), facts, primary_assets=_index(*reachers), today=TODAY)


# ── the pure proof ─────────────────────────────────────────────────────────


#: The affected range a source states for the CVE: it says the later majors are not affected.
STATED = pa.FlawVersions((FIX,), ranges=((f"Chrome {FIX}", f"<{FIX}"),))


def test_versions_at_or_above_the_fix_are_not_affected() -> None:
    assert pa.versions_not_affected({"157.0.8103.60", FIX}, LABEL, fixed_version=FIX)
    assert pa.versions_not_affected({"158.0.8200.10", FIX}, LABEL, fixed_version=STATED)


def test_a_later_major_is_unknown_beside_one_fix_and_no_range() -> None:
    # #6750: one fix does not say whether the later major is its own release line.
    assert not pa.versions_not_affected({"158.0.8200.10"}, LABEL, fixed_version=FIX)
    assert pa.version_basis(LABEL, {"158.0.8200.10"}, LABEL, fixed_version=FIX) == ""


def test_one_version_below_the_fix_is_affected() -> None:
    assert not pa.versions_not_affected({"158.0.8200.10", "156.0.1"}, LABEL, fixed_version=FIX)


def test_no_fix_proves_nothing_on_a_versionless_reference() -> None:
    assert not pa.versions_not_affected({"158.0"}, LABEL, fixed_version=None)


def test_a_version_that_does_not_compare_proves_nothing() -> None:
    assert not pa.versions_not_affected({"latest"}, LABEL, fixed_version=FIX)


def test_a_range_reference_outside_its_range_is_not_affected() -> None:
    assert pa.versions_not_affected({"2.5.0"}, "acme widget >= 2.0, < 2.4.1", fixed_version=None)
    assert not pa.versions_not_affected({"2.3.0"}, "acme widget >= 2.0, < 2.4.1", fixed_version=None)


def test_an_exact_affected_version_run_is_affected_whatever_the_fix() -> None:
    assert not pa.versions_not_affected({"6.0.425.0"}, "google chrome 6.0.425.0", fixed_version=FIX)


def test_one_fix_per_branch_reads_each_version_on_its_branch() -> None:
    fixes = ["156.0.8078.90", FIX]
    assert pa.versions_not_affected({"156.0.8078.95", "157.1"}, LABEL, fixed_version=fixes)
    assert not pa.versions_not_affected({"156.0.8078.79"}, LABEL, fixed_version=fixes)


# ── the hop ────────────────────────────────────────────────────────────────


def test_a_hop_on_a_fixed_version_says_not_affected() -> None:
    for version, fix in (("157.0.8103.60", FIX), ("158.0.8200.10", STATED)):
        hops = _index(_device("WS-02", version)).reach([LABEL], fixed_version=fix)
        assert [(h["version_verified"], h["version_not_affected"]) for h in hops] == [(False, True)]


def test_a_hop_with_no_version_read_is_not_not_affected() -> None:
    hops = _index(_device("WS-03")).reach([LABEL], fixed_version=FIX)
    assert [(h["version_verified"], h["version_not_affected"]) for h in hops] == [(False, False)]


def test_a_chain_is_not_affected_only_when_every_asset_is() -> None:
    hops = _index(_device("WS-02", "158.0.8200.10"), _device("WS-03")).reach([LABEL], fixed_version=FIX)
    assert hops and not any(h["version_not_affected"] for h in hops if h["asset"] == "WS-03")
    assert not gate.version_not_affected_reach(gate.Resolution(primary_assets=hops))


# ── the three outcomes at the gate ─────────────────────────────────────────


def test_a_vulnerable_version_goes_through_the_normal_gate() -> None:
    decision = _decide(_cve(), _device("WS-01", "156.0.8078.79"))
    assert decision.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}
    assert decision.record["reconcile"]["primary_assets"][0]["version_verified"] is True


def test_a_fixed_version_closes_the_signal_not_affected() -> None:
    decision = _decide(replace(_cve(), cve_ranges=STATED.ranges), _device("WS-02", "158.0.8200.10"))
    assert decision.outcome == "discarded"
    assert decision.record["reason_code"] == gate.VERSION_NOT_AFFECTED_CODE
    assert decision.record["reason_params"] == {"assets": 1}
    assert decision.record["reconcile"]["version_not_affected"] is True
    # #5700 bumped the rule again (endpoint finding versions); a later rule only moves it forward.
    assert decision.record["version_rule"] == gate.VERSION_RULE >= 5238


def test_an_unknown_version_stays_unverified_with_its_reason() -> None:
    decision = _decide(_cve(), _device("WS-03"))
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reconcile"]["fixed_versions"] == [FIX]


def test_no_fix_known_stays_unverified() -> None:
    decision = _decide(_cve(fixed_version=None), _device("WS-02", "158.0.8200.10"))
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"


def test_one_fixed_asset_and_one_unknown_stay_unverified() -> None:
    decision = _decide(_cve(), _device("WS-02", "158.0.8200.10"), _device("WS-03"))
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"


def test_one_vulnerable_asset_beside_a_fixed_one_keeps_the_normal_gate() -> None:
    decision = _decide(_cve(), _device("WS-01", "156.0.8078.79"), _device("WS-02", "158.0.8200.10"))
    assert decision.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}


def test_a_threat_path_signal_is_never_closed_by_a_version() -> None:
    facts = gate.SignalFacts(**{**_cve().__dict__, "trigger_path": "relevant_threat", "subject_kind": "threat"})
    decision = _decide(facts, _device("WS-02", "158.0.8200.10"))
    assert decision.record["reason_code"] != gate.VERSION_NOT_AFFECTED_CODE
