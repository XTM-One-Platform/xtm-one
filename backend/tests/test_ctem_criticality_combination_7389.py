# SPDX-License-Identifier: Apache-2.0

"""#7389: the exposure policy combines the asset's own criticality with the one of its primary assets."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services import domain_settings
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.reporting.funnel import funnel_scope
from app.services.ctem.scoping import criticality_rule as rule
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 30)
COMBINATIONS = ("either", "asset_first", "both")
#: (own, primary asset, primary minimum) -> whether a case opens under each combination, the asset minimum at high.
TABLE = [
    ("very_high", "low", "medium", (True, True, False)),
    ("very_high", None, "medium", (True, True, False)),
    ("low", "critical", "medium", (True, False, False)),
    ("unknown", "critical", "medium", (True, True, False)),
    ("unknown", "medium", "medium", (True, True, False)),
    ("unknown", "medium", "", (False, False, False)),
    ("medium", "low", "", (False, False, False)),
    ("high", None, "", (True, True, True)),
]
ROWS = [
    (own, primary, minimum, combination, opens)
    for own, primary, minimum, results in TABLE
    for combination, opens in zip(COMBINATIONS, results, strict=True)
]


def _asset(name: str, own: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "category": "host", "criticality": own, "source": "manual", **extra}


def _primary(name: str, criticality: str, *assets: str) -> dict[str, Any]:
    return {"name": name, "criticality": criticality, "asset_names": list(assets)}


def _profile(assets: list[dict[str, Any]], primaries: list[dict[str, Any]], **policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {"assets_exposure": assets, "primary_assets": primaries, "prioritization_policy": policy},
    )


def _decide(profile: oc.OrganizationProfile, *assets: str, index: pa.PrimaryAssetIndex | None = None) -> gate.Decision:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-7389",
        source_provider="defender",
        source_external_id="finding-1",
        evidence={"assets": list(assets), "cvss": 8.8, "kev": True, "running_version": "1.0"},
    )
    return gate.decide(profile, facts, primary_assets=index or pa.PrimaryAssetIndex(loaded=True), today=TODAY)


def _check(decision: gate.Decision) -> dict[str, Any]:
    check: dict[str, Any]
    (check,) = [c for c in decision.record["policy_checks"] if c["rule"] == "criticality"]
    return check


@pytest.mark.parametrize(("own", "primary", "minimum", "combination", "opens"), ROWS)
def test_every_row_of_the_table_on_the_real_gate(
    own: str, primary: str | None, minimum: str, combination: str, opens: bool
) -> None:
    primaries = [_primary("Payments", primary or "critical", *(["srv-1"] if primary else []))]
    profile = _profile(
        [_asset("srv-1", own)],
        primaries,
        min_primary_asset_criticality=minimum,
        criticality_combination=combination,
    )
    decision = _decide(profile, "srv-1")
    assert (decision.outcome == "case") is opens, decision.reason
    check = _check(decision)
    assert (check["passed"], check["combination"]) == (opens, combination)
    assert (check["asset_minimum"], check["primary_asset_minimum"]) == ("high", minimum or None)
    assert (check["asset"], check["primary_asset"]) == (gate.ASSET_TO_SCOPE.get(own), primary)
    if not opens:
        assert decision.outcome == "watchlist"


@pytest.mark.parametrize(
    ("own", "primary", "minimum", "combination", "opens"), [row for row in ROWS if row[1] is not None]
)
def test_the_funnel_answers_as_the_gate_does(
    own: str, primary: str, minimum: str, combination: str, opens: bool
) -> None:
    """The rows with a primary asset: the policy layer narrows the assets that support one."""
    link = (pa.Link(pa.primary_asset_key("Payments"), "manual", ()), "asset", "srv-1")
    index = pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[pa.Reacher(name="srv-1", keys={"srv-1"}, products={"nginx": "nginx"}, stated=own, links=[link])],
    )
    profile = _profile(
        [],
        [_primary("Payments", primary)],
        min_primary_asset_criticality=minimum,
        criticality_combination=combination,
        cvss_min=7.0,
    )
    stack = [{"product": "nginx", "label": "nginx", "cpe": "", "vendor": "f5"}]
    policy = funnel_scope(profile=profile, index=index, stack=stack)["policy"]
    assert (policy["labels"] == ["nginx"]) is opens
    assert "criticality" in policy["rules"]


@pytest.mark.parametrize("combination", COMBINATIONS)
@pytest.mark.parametrize("minimum", ["", "low", "critical"])
def test_without_a_primary_asset_the_asset_minimum_decides_alone(combination: str, minimum: str) -> None:
    for own, opens in (("very_high", True), ("high", True), ("medium", False), ("unknown", False)):
        profile = _profile(
            [_asset("srv-1", own)], [], min_primary_asset_criticality=minimum, criticality_combination=combination
        )
        decision = _decide(profile, "srv-1")
        assert (decision.outcome == "case") is opens, decision.reason
        assert _check(decision)["primary_assets_configured"] is False
        assert "primary asset" not in decision.reason


def test_the_default_policy_asks_nothing_of_the_primary_asset_and_takes_either() -> None:
    for policy in (oc.PrioritizationPolicy(), oc.PrioritizationPolicy.model_validate(oc.RECOMMENDED_POLICY)):
        assert policy.scope_min_criticality == "high"
        assert policy.min_primary_asset_criticality == ""
        assert policy.criticality_combination == "either"
    assert oc.criticality_settings(None) == ("high", "", "either")
    assert "prioritization_policy.criticality_combination" in oc.POLICY_SETTABLE_PATHS


def test_both_needs_one_asset_that_meets_the_two_minimums() -> None:
    assets = [_asset("srv-1", "very_high"), _asset("srv-2", "low")]
    policy = {"min_primary_asset_criticality": "medium", "criticality_combination": "both"}
    split = _decide(_profile(assets, [_primary("Payments", "critical", "srv-2")], **policy), "srv-1", "srv-2")
    assert split.outcome == "watchlist"
    assert "no single asset meets both minimums" in split.reason
    same = _decide(_profile(assets, [_primary("Payments", "critical", "srv-1")], **policy), "srv-1", "srv-2")
    assert same.outcome == "case" and _check(same)["decided_by"] == "both"


@pytest.mark.parametrize(("combination", "opens"), zip(COMBINATIONS, (True, True, False), strict=True))
def test_a_derived_level_is_never_an_own_level(combination: str, opens: bool) -> None:
    origin = {"declared": "unknown", "criterion": "availability", "primary_assets": ["Payments"]}
    asset = _asset("srv-1", "very_high", source="opencrq", external_id="crq-1", criticality_derived=origin)
    profile = _profile(
        [asset],
        [_primary("Payments", "critical")],
        min_primary_asset_criticality="medium",
        criticality_combination=combination,
    )
    decision = _decide(profile, "srv-1")
    check = _check(decision)
    assert check["asset"] is None and check["primary_asset"] == "critical"
    assert (decision.outcome == "case") is opens


def test_the_level_that_let_the_signal_in_gives_the_severity() -> None:
    """Own low, primary asset critical: the critical one opened the case, so it is the one weighed."""
    profile = _profile([_asset("srv-1", "low")], [_primary("Payments", "critical", "srv-1")])
    decision = _decide(profile, "srv-1")
    check = _check(decision)
    assert (check["value"], check["decided_by"]) == ("critical", "primary_asset")
    alone = _decide(_profile([_asset("srv-1", "very_high")], []), "srv-1")
    assert decision.severity == alone.severity


def test_the_reason_names_what_each_side_lacks() -> None:
    profile = _profile([_asset("srv-1", "medium")], [_primary("Payments", "critical", "other")])
    decision = _decide(profile, "srv-1")
    assert decision.record["reason_code"] == "below_scope_threshold"
    assert "asset criticality medium, below high; no primary asset linked" in decision.reason
    params = decision.record["reason_params"]
    assert (params["asset"], params["primary_asset"], params["combination"]) == ("medium", None, "either")


def test_the_level_of_an_inventory_asset_is_its_own_not_the_highest_it_reaches() -> None:
    """The asset the software of a signal reaches is judged on the level its inventory record settled."""
    link = (pa.Link(pa.primary_asset_key("Payments"), "manual", ()), "asset", "srv-1")
    reacher = pa.Reacher(name="srv-1", keys={"srv-1"}, products={}, stated="low", links=[link])
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])
    profile = _profile(
        [_asset("srv-1", "low")],
        [_primary("Payments", "critical")],
        min_primary_asset_criticality="medium",
        criticality_combination="asset_first",
    )
    assert _decide(profile, "srv-1", index=index).outcome == "watchlist"
    either = profile.model_copy(
        update={
            "prioritization_policy": profile.prioritization_policy.model_copy(
                update={"criticality_combination": "either"}
            )
        }
    )
    assert _decide(either, "srv-1", index=index).outcome == "case"


def test_a_named_primary_asset_no_asset_supports_yields_to_a_known_own_level() -> None:
    first = rule.CriticalityPolicy("high", "medium", "asset_first", True)
    assert not rule.judge(first, [rule.AssetLevels(own="low")], named="critical").passed
    assert rule.judge(first, [rule.AssetLevels()], named="critical").decided_by == "primary_asset"


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    [
        ({}, {"prioritization_policy": {"scope_min_criticality": "high"}}, False),
        ({}, {"prioritization_policy": {"criticality_combination": "both"}}, True),
        (
            {"prioritization_policy": {"min_primary_asset_criticality": "low"}},
            {"prioritization_policy": {"min_primary_asset_criticality": ""}},
            True,
        ),
        ({"prioritization_policy": {"cvss_min": 7}}, {"prioritization_policy": {"cvss_min": 8}}, False),
    ],
)
def test_only_a_change_of_the_three_settings_decides_held_signals_again(
    before: dict[str, Any], after: dict[str, Any], changed: bool
) -> None:
    assert domain_settings._changes_criticality(before, after) is changed
