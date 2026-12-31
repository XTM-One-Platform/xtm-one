# SPDX-License-Identifier: Apache-2.0

"""#7535: a recording held for its subject answers how to name the asset, on both tools, from the real gate."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents
from app.services.builtin_tools import ctem_signals as tools
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import unresolved_subject
from app.services.organization import profile as oc

SENTENCE = "Agent token readable in events of host-1"
CVE = "CVE-2025-21333"
PROFILE = {
    "owned_domains": ["example.com"],
    "assets_exposure": [{"name": "host-1", "category": "host"}, {"name": "host-2", "category": "host"}],
    "primary_assets": [{"name": "Payments", "criticality": "critical"}],
}


def _held(subject: str, *, kind: str = "asset", path: str = "new_exposure", **evidence: Any) -> Any:
    """The signal a side finding records, with the verdict of the real gate on it."""
    (finding,) = side.parse([{"subject": subject, "subject_kind": kind, "trigger_path": path, "evidence": evidence}])
    signal = side.signal_input(finding, case_id=None)
    facts = gate.SignalFacts(
        trigger_path=signal.trigger_path,
        lens="inside",
        source_provider=signal.source_provider,
        subject_kind=signal.subject_kind,
        subject_ref=signal.subject_ref,
        evidence=signal.evidence,
    )
    decision = gate.decide(oc.parse_profile(PROFILE), facts, today=date(2026, 12, 30))
    return SimpleNamespace(
        state=decision.state,
        decision=decision.record,
        evidence=signal.evidence,
        subject_ref=signal.subject_ref,
        subject_kind=signal.subject_kind,
        dedupe_key="k",
    )


@pytest.mark.parametrize("path", ["credential_leak", "new_exposure"])
@pytest.mark.parametrize("subject", [SENTENCE, "Tool.app on host-1", "host-1, host-2"])
def test_a_subject_that_names_no_exact_asset_answers_the_keys_to_fill(subject: str, path: str) -> None:
    answer = side.gate_answer(_held(subject, path=path, title="Token readable"))
    assert (answer["state"], answer["reason_code"]) == ("to_validate", "subject_unresolved")
    assert "evidence.assets" in answer["next"] and "evidence.primary_assets" in answer["next"]
    assert subject in answer["next"] and side.SAME_FINDING in answer["next"]


def test_a_cve_in_the_evidence_does_not_hide_the_guidance() -> None:
    row = _held(SENTENCE, title="Token readable", cves=[CVE])
    assert side.gate_answer(row)["next"] == side.gate_answer(_held(SENTENCE, title="Token readable"))["next"]
    assert "evidence.assets" in (tools.signal_hint(row) or "")


@pytest.mark.parametrize("key", ["assets", "hostnames"])
def test_a_name_the_inventory_lacks_is_named_as_missing(key: str) -> None:
    evidence: dict[str, Any] = {key: ["host-9"]}
    answer = side.gate_answer(_held(SENTENCE, **evidence))
    assert 'Not in the inventory: "host-9".' in answer["next"] and "evidence.assets" not in answer["next"]


def test_an_exact_subject_the_inventory_lacks_is_said_missing() -> None:
    assert unresolved_subject.EXACT_ALREADY.strip() in side.gate_answer(_held("host-9"))["next"]


def test_a_primary_asset_the_organization_lacks_is_named() -> None:
    answer = side.gate_answer(_held(SENTENCE, primary_assets=["Billing"]))
    assert 'Not a primary asset of the organization: "Billing".' in answer["next"]


def test_absence_is_never_claimed_when_the_gate_could_not_tell() -> None:
    row = _held(SENTENCE, assets=["host-9"])
    row.decision["reconcile"].update(unmatched_assets=[], unmatched_assets_skipped=True, assets_capped=True)
    text = side.gate_answer(row)["next"]
    assert "Not in the inventory" not in text and "host-9" in text
    bare = _held("host-9")
    bare.decision["reconcile"]["assets_capped"] = True
    assert unresolved_subject.EXACT_ALREADY not in side.gate_answer(bare)["next"]


def test_a_long_list_of_missing_names_is_cut_and_counted() -> None:
    text = side.gate_answer(_held(SENTENCE, assets=[f"ghost-{n}" for n in range(60)]))["next"]
    assert '"ghost-9" and 50 more.' in text and "ghost-10" not in text


@pytest.mark.parametrize("subject", ["ann", "ann, bob"])
def test_an_account_is_asked_by_its_full_sign_in_name(subject: str) -> None:
    assert "full sign-in name" in side.gate_answer(_held(subject, kind="identity"))["next"]


@pytest.mark.parametrize(
    ("subject", "kind", "evidence"),
    [
        ("host-1", "asset", {}),
        (SENTENCE, "asset", {"assets": ["host-1"]}),
        ("host-1, host-2", "asset", {"assets": ["host-1", "host-2"]}),
        (SENTENCE, "asset", {"primary_assets": ["Payments"]}),
        ("ann@example.com", "identity", {}),
    ],
)
def test_a_finding_that_resolves_gets_no_guidance(subject: str, kind: str, evidence: dict[str, Any]) -> None:
    row = _held(subject, kind=kind, **evidence)
    assert row.decision["reason_code"] != "subject_unresolved"
    assert "next" not in side.gate_answer(row) and tools.signal_hint(row) is None


@pytest.mark.parametrize(
    ("subject", "evidence"), [(SENTENCE, {}), (SENTENCE, {"assets": ["host-9"]}), ("host-9", {"cve": CVE})]
)
def test_both_tools_give_the_same_guidance(subject: str, evidence: dict[str, Any]) -> None:
    row = _held(subject, **evidence)
    hint = tools.signal_hint(row)
    assert hint == side.gate_answer(row)["next"].replace(side.SAME_FINDING, "with the same dedupe_key")


def test_the_coverage_rule_says_how_to_name_the_subject() -> None:
    rule = builtin_agents.CTEM_SIDE_FINDING_COVERAGE_RULE
    assert "one exact name" in rule and "evidence.assets" in rule and "evidence.title" in rule
