# SPDX-License-Identifier: Apache-2.0

"""#4876: a CVE signal whose recorder inferred the running version never opens a KEV case.

An agent recorded a ``new_vulnerability`` signal naming one inventory host and a KEV CVE, with a
version it deduced from release notes. The evidence-named host made the reach count as verified, so
``kev_always_in`` opened a P1 case and a decision. A signal whose evidence carries ``version_basis``
``inferred`` (or ``version_verified`` false) with no versioned installed row on the host now goes to
``to_validate`` with ``version_not_verified``; a versioned row or a proving verdict keeps the case.
The vulnerability policy backfill closes the open cases built only from such signals at the next boot.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from app.services.builtin_tools import ctem_signals as tools
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets import stated_versions
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 11)
WORKSTATIONS = "Employee workstations"
HOST = "WS-01"
CVE = "CVE-2025-6218"


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "software": [{"product": "WinRAR"}],
            "assets_exposure": [{"name": HOST, "category": "host", "products": ["WinRAR"]}],
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", "kev_always_in": True},
        }
    )


def _device(*versions: str) -> pa.Reacher:
    label = "winrar"
    reacher = pa.Reacher(
        name=HOST,
        keys={HOST.lower()},
        products={label: label},
        os_family="",
        versioned={label} if versions else set(),
        versions={label: set(versions)} if versions else {},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", HOST))
    return reacher


def _signal(**evidence: object) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="xtm_one",
        evidence={
            "hostnames": [HOST],
            "software": ["winrar"],
            "cve": CVE,
            "kev": True,
            "cvss": 7.0,
            "fixed_version": "7.12",
            **evidence,
        },
        cve_kev=True,
    )


def test_the_named_host_alone_reads_as_a_verified_reach() -> None:
    """The #4876 premise: without the new field, the host the evidence names hides the inferred version."""
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device()])
    resolution = gate.resolve(_profile(), _signal(), index)
    assert [a.name for a in resolution.assets] == [HOST]
    assert not gate.version_unverified_reach(_signal(), resolution)
    assert gate.inferred_version_reach(_signal(version_basis="inferred"), resolution)


def _decide(facts: gate.SignalFacts, *versions: str) -> gate.Decision:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device(*versions)])
    return gate.decide(_profile(), facts, primary_assets=index, today=TODAY)


def _rules(decision: gate.Decision) -> list[str]:
    return [c.get("rule") for c in decision.record.get("policy_checks") or []]


@pytest.mark.parametrize("evidence", [{"version_basis": "inferred"}, {"version_verified": False}])
def test_an_inferred_version_on_a_named_host_is_to_validate_with_no_case(evidence: dict[str, object]) -> None:
    decision = _decide(_signal(running_version="7.11", **evidence))
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reconcile"]["version_basis"] == "inferred"
    assert decision.record["reconcile"]["proven"] is False
    assert "kev_always_in" not in _rules(decision)
    assert decision.severity is None


def test_a_versioned_installed_row_in_the_range_keeps_the_kev_case() -> None:
    decision = _decide(_signal(version_basis="inferred"), "7.10")
    assert decision.outcome == "case"
    assert "kev_always_in" in _rules(decision)


def test_a_proving_verdict_keeps_the_kev_case() -> None:
    decision = _decide(_signal(version_basis="inferred", verdict="exploitable"))
    assert decision.outcome == "case"


def test_a_read_version_is_not_held_by_the_new_rule() -> None:
    decision = _decide(_signal(version_basis="read"))
    assert decision.outcome == "case"
    assert "version_basis" not in decision.record["reconcile"]


def test_free_text_is_never_read_as_an_inference() -> None:
    assert not stated_versions.version_inferred({"summary": "version inferred, unverified"})
    assert stated_versions.version_inferred({"version_basis": " Inferred "})
    assert not stated_versions.version_inferred({"version_verified": None})
    assert not stated_versions.version_inferred(None)


def test_the_signal_tool_documents_the_version_basis() -> None:
    assert "version_basis" in tools.EVIDENCE_DESCRIPTION
    assert "version_basis" in tools.facts_read({"version_basis": "inferred"})


def _decision(code: str, *, basis: str | None = None) -> SimpleNamespace:
    reconcile = {"score_lookup": gate.LOOKUP_READ}
    if basis:
        reconcile["version_basis"] = basis
    return SimpleNamespace(outcome="to_validate", record={"reason_code": code, "reconcile": reconcile})


def test_the_backfill_closes_a_case_built_only_from_inferred_version_signals() -> None:
    row = SimpleNamespace(id="s1")
    assert backfill.policy_closes([(row, _decision("version_not_verified", basis="inferred"))])
    # A name-only reach the boot pass could misread stays a person's call.
    assert not backfill.policy_closes([(row, _decision("version_not_verified"))])
    assert backfill.case_verdict([("to_validate", "version_not_verified")]) == ("to_validate", "version_not_verified")
    assert backfill.case_verdict([("to_validate", "version_not_verified"), ("case", "in_scope")]) is None
    assert backfill.UPGRADE_REPAIR_VERSION not in ("4444", "4442", "4644")
