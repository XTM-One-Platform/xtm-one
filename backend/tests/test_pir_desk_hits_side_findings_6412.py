# SPDX-License-Identifier: Apache-2.0

"""#6412: a non-benign side finding of the PIR desk's own hits triage is a signal of its own.

When the desk triages hunt hits itself (fleet gate ``pir.hunt_hits_triage`` without approval), a row it
judges not benign but unrelated to the hunted threat (an account under attack seen in the hits of a rule
hunting another threat) used to live only as free text in the evidence of the threat's ``:triage``
signal: no case, no owner, and closed with the threat's case. The prompt now records each such finding
with its own ``record_ctem_signal`` on that account, host or IP, with no ``pir-desk:`` key, so the scope
gate opens its own case with its own owner.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.agents import opencti_pir_desk as desk
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signals
from app.services.organization import profile as oc

TODAY = date(2026, 12, 21)
ACCOUNT = "jdoe@corp.example"
SIDE_EVIDENCE = {
    "rule": "Identity sign-in baseline",
    "time_window": "2026-12-20T00:00Z/2026-12-21T00:00Z",
    "failed_sign_ins": 42,
    "accounts": [ACCOUNT],
    "ips": ["203.0.113.7"],
}


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile({"owned_domains": ["corp.example"], "prioritization_policy": {}})


def test_the_self_triage_branch_records_each_side_finding_as_its_own_signal() -> None:
    hits = desk._HITS
    assert "A side finding" in hits
    assert "is never only in that triage evidence: record each with its own record_ctem_signal" in hits
    assert "trigger_path credential_leak for an account under attack or new_exposure" in hits
    assert "subject_kind identity for an account or asset for a host or IP" in hits
    assert "no dedupe_key (pir-desk: keys belong to the threat)" in hits
    assert "lists those subjects under side_findings" in hits
    assert "Benign rows record nothing more" in hits
    # The side-finding rule sits in the self-triage branch, before the branch that waits for a person.
    assert hits.index("A side finding") < hits.index("When it waits")


def test_every_desk_prompt_carrying_the_hits_rule_carries_the_side_finding_rule() -> None:
    prompts = [str(a.get("prompt") or "") for a in desk.PIR_DESK_ASSIGNMENTS]
    with_hits = [p for p in prompts if "dedupe_key pir-desk:hits:" in p]
    assert with_hits
    assert all("A side finding" in p for p in with_hits)


def test_a_side_finding_signal_is_not_folded_into_the_threat_case() -> None:
    key = signals.default_dedupe_key("credential_leak", "opencti", None, "identity", ACCOUNT)
    assert not key.startswith("pir-desk:")
    assert not gate.pir_desk_hits("opencti", "identity", key)
    facts = gate.SignalFacts(
        trigger_path="credential_leak",
        lens="inside",
        subject_kind="identity",
        subject_ref=ACCOUNT,
        source_provider="opencti",
        evidence=dict(SIDE_EVIDENCE),
        dedupe_key=key,
    )
    decision: Any = gate.decide(_profile(), facts, today=TODAY)
    assert decision.record.get("reason_code") not in (gate.PIR_DESK_HITS_NO_CASE_CODE, gate.PIR_DESK_HUNT_CODE)
    assert decision.outcome == "case"
