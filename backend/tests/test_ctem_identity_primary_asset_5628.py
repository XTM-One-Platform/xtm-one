# SPDX-License-Identifier: Apache-2.0

"""#5628: an identity subject gives the criticality check a real value, never a structural null."""

from __future__ import annotations

from datetime import date
from typing import Any

from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 15)


def _profile(**policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "owned_domains": ["corp.example"],
            "primary_assets": [
                {"name": "Customer SaaS", "criticality": "critical", "asset_names": ["Acme Hosting"]},
            ],
            "assets_exposure": [
                {"name": "Acme Hosting", "category": "saas_application", "criticality": "high", "source": "manual"},
                {"name": "lab-box", "category": "host", "criticality": "low", "source": "manual"},
            ],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", **policy},
        }
    )


def _facts(kind: str, ref: str, **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="credential_leak",
        lens="world",
        subject_kind=kind,
        subject_ref=ref,
        source_provider="opencti",
        evidence=evidence,
    )


def _check(decision: Any) -> dict[str, Any] | None:
    found = [c for c in decision.record["policy_checks"] if c["rule"] == "criticality"]
    return found[0] if found else None


def test_an_account_of_an_owned_domain_takes_the_owned_domain_criticality() -> None:
    decision = gate.decide(_profile(), _facts("identity", "jdoe@corp.example"), today=TODAY)
    check = _check(decision)
    assert check is not None
    assert check["value"] == "high"
    assert check["basis"] == "owned_domain"
    assert check["domains"] == ["corp.example"]
    assert check["passed"] is True
    assert check["decided_by"] == "context" and check["threshold"] == "high"
    assert decision.outcome == "case"


def test_an_owned_domain_below_the_minimum_fails_on_a_real_value() -> None:
    decision = gate.decide(_profile(identity_criticality="low"), _facts("identity", "jdoe@corp.example"), today=TODAY)
    check = _check(decision)
    assert check is not None and check["value"] == "low" and check["passed"] is False
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == "below_scope_threshold"


def test_a_primary_asset_the_account_reaches_wins_over_the_owned_domain() -> None:
    decision = gate.decide(_profile(), _facts("identity", "jdoe@corp.example", assets=["Acme Hosting"]), today=TODAY)
    check = _check(decision)
    assert check is not None
    assert check["value"] == "critical"
    assert check["basis"] in ("proven", "inferred")
    assert "domains" not in check
    assert decision.outcome == "case"


def test_an_account_of_a_domain_not_owned_never_passes_the_check() -> None:
    decision = gate.decide(_profile(), _facts("identity", "jdoe@notcorp.example"), today=TODAY)
    assert decision.outcome != "case"
    check = _check(decision)
    assert check is None or (check["passed"] is False and check["value"] is None)


def test_a_host_subject_with_no_primary_asset_is_decided_on_its_own_level() -> None:
    """#7389: the primary minimum no longer holds an asset that meets the asset minimum on its own."""
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="lab-box",
        source_provider="manual",
        evidence={},
    )
    decision = gate.decide(_profile(scope_min_criticality="low"), facts, today=TODAY)
    check = _check(decision)
    assert check is not None and "domains" not in check
    assert (check["asset"], check["primary_asset"], check["decided_by"]) == ("low", None, "asset")
    assert decision.outcome == "case"
    # Both required: the asset supports no primary asset.
    held = gate.decide(_profile(scope_min_criticality="low", criticality_combination="both"), facts, today=TODAY)
    assert (held.outcome, held.record["reason_code"]) == ("watchlist", "below_scope_threshold")
