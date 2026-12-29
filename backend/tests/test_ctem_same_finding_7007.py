# SPDX-License-Identifier: Apache-2.0

"""#7007: on a device, only a signal about the same finding confirms, proves or contradicts another.

An observation about a laptop ("a tunnel client was seen, the owner should confirm it") opened at P1 because the
laptop also had a CVE and a silent sensor, and an unrelated ``not_affected`` verdict could discard it.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 28)
HOST = "lapt-0042"


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Workstations", "criticality": "high", "asset_names": ["Laptops"]}],
            "assets_exposure": [{"name": HOST, "group": "Laptops"}],
            "asset_groups": [{"name": "Laptops"}],
        }
    )


def _facts(path: str = "new_exposure", *, source: str = "scanner-a", **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path=path,
        lens="outside",
        subject_kind="asset",
        subject_ref=HOST,
        source_provider=source,
        evidence=evidence,
    )


def _other(
    signal_id: str,
    path: str = "new_exposure",
    *,
    lens: str = "world",
    source: str = "scanner-b",
    external_id: str | None = None,
    **evidence: Any,
) -> gate.RelatedSignal:
    return gate.RelatedSignal(
        id=signal_id,
        lens=lens,
        source_provider=source,
        verdict=str(evidence.get("verdict") or ""),
        trigger_path=path,
        source_external_id=external_id,
        evidence=evidence,
    )


def _decide(facts: gate.SignalFacts, *related: gate.RelatedSignal) -> gate.Decision:
    return gate.decide(_profile(), facts, related=list(related), today=TODAY)


def _same(facts: gate.SignalFacts, other: gate.RelatedSignal) -> bool:
    return gate.split_related(facts, [other]) == ([other], [])


UNRELATED = (
    _other("cve", "new_vulnerability", lens="world", cves=["CVE-2026-1111"], software=["Browser"]),
    _other("sensor", "blind_spot", lens="inside", summary="sensor silent"),
)


# ── the acceptance of the issue ───────────────────────────────────────────


def test_an_observation_on_a_device_with_unrelated_signals_opens_at_p3() -> None:
    decision = _decide(_facts(summary="a tunnel client was seen"), *UNRELATED)
    assert (decision.outcome, decision.severity) == ("case", "P3")
    assert decision.record["reconcile"]["confidence"] == "low"
    assert decision.record["reconcile"]["lenses"] == ["outside"]
    inputs = decision.record["inputs"]
    assert (inputs["related_signals"], inputs["related_signals_total"]) == ([], 0)
    assert (inputs["context_signals"], inputs["context_signals_total"]) == (["cve", "sensor"], 2)


def test_an_unrelated_verdict_neither_proves_nor_discards() -> None:
    facts = _facts(summary="a tunnel client was seen")
    proof = _decide(facts, _other("x", "new_vulnerability", cves=["CVE-2026-1111"], verdict="exposed"))
    assert proof.record["reconcile"]["proven"] is False and proof.severity == "P3"
    denial = _decide(facts, _other("x", "new_vulnerability", cves=["CVE-2026-1111"], verdict="not_affected"))
    assert denial.outcome == "case" and denial.record["reconcile"]["contradicted_by"] == []


def test_two_lenses_on_one_cve_still_confirm_and_its_verdict_still_discards() -> None:
    facts = _facts(cves=["CVE-2026-1111"])
    seen = _decide(facts, _other("s", "new_vulnerability", cves=["cve-2026-1111"]))
    assert seen.record["reconcile"]["confidence"] == "medium" and seen.severity == "P2"
    denied = _decide(facts, _other("s", "new_vulnerability", cves=["CVE-2026-1111"], verdict="not_affected"))
    assert denied.record["reason_code"] == "contradicted_by_signals"


# ── the three points of the review ────────────────────────────────────────


def test_two_cves_of_one_product_are_two_findings() -> None:
    facts = _facts("new_vulnerability", cves=["CVE-2026-2222"], software=["Browser"])
    other = _other("a", "new_vulnerability", cves=["CVE-2026-1111"], software=["Browser"], verdict="not_affected")
    assert not _same(facts, other)
    assert _decide(facts, other).record["reason_code"] != "contradicted_by_signals"


def test_a_test_of_the_port_on_another_path_still_proves_it() -> None:
    facts = _facts(new_port="8443/tcp", ports=["22/tcp", "8443/tcp"])
    proof = _other("t", "proven_exploitable", lens="inside", port=8443, verdict="exploitable")
    decision = _decide(facts, proof)
    assert decision.record["reconcile"]["proven"] is True and decision.severity == "P1"
    # The verdict weighs the same way where the flaw checks are skipped (``tested``).
    elsewhere = _other("t", "proven_exploitable", lens="inside", port=22, verdict="exploitable")
    assert _decide(facts, elsewhere).record["reconcile"]["proven"] is False


# ── the rule ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mine", "other", "same"),
    [
        # A flaw on one side only is another finding, whatever else they share.
        ({"cve_id": "CVE-2026-1111", "port": 443}, {"port": 443}, False),
        ({"advisory_id": "VENDOR-7"}, {"advisory_id": "vendor-7"}, True),
        ({"advisory_id": "VENDOR-7"}, {"advisory_id": "VENDOR-8"}, False),
        # A port, however it is written; a protocol separates two ports only when both state it.
        ({"ports": ["443/tcp"]}, {"port": "10.0.0.1:443 (https)"}, True),
        ({"ports": ["53/udp"]}, {"ports": ["53/tcp"]}, False),
        ({"new_port": "8443/tcp", "ports": ["443/tcp", "8443/tcp"]}, {"new_port": "443/tcp"}, False),
        ({"services": ["SSH"]}, {"services": ["ssh"]}, True),
        ({"services": ["ssh"]}, {"services": ["rdp"]}, False),
        # The product, on the same path alone (the path case is below).
        ({"software": ["Tunnel Client"]}, {"software": ["tunnel  client"]}, True),
        # Nothing named: nothing shared.
        ({"summary": "seen"}, {"summary": "seen"}, False),
    ],
)
def test_what_two_signals_share(mine: dict[str, Any], other: dict[str, Any], same: bool) -> None:
    assert _same(_facts(**mine), _other("o", **other)) is same


def test_a_product_relates_on_the_same_path_only() -> None:
    facts = _facts(software=["Tunnel Client"])
    assert not _same(facts, _other("o", "control_decay", software=["Tunnel Client"]))


def test_a_finding_id_relates_whatever_the_path_and_only_within_its_source() -> None:
    facts = _facts(source="scanner-a", source_finding_id="f-1")
    assert _same(facts, _other("o", "proven_exploitable", source="scanner-a", source_finding_id="f-1"))
    assert not _same(facts, _other("o", source="scanner-b", source_finding_id="f-1"))


def test_two_checks_of_one_source_on_one_port_are_two_findings() -> None:
    facts = _facts(check_id="weak-cipher", port=443)
    assert not _same(facts, _other("o", source="scanner-a", check_id="expired-certificate", port=443))
    assert _same(facts, _other("o", source="scanner-b", check_id="other-scheme", port=443))


def test_the_id_of_the_device_in_its_source_is_no_finding_id() -> None:
    """Two signals of one source on one device often carry the device's own id: it relates nothing."""
    facts = gate.SignalFacts(**{**_facts(summary="a").__dict__, "source_external_id": "device-9"})
    assert not gate.marks_of(facts).named
    assert not _same(facts, _other("o", source="scanner-a", external_id="device-9", summary="b"))


def test_a_cve_a_coverage_gap_cites_relates_nothing() -> None:
    gap = _other("gap", "blind_spot", lens="inside", cves=["CVE-2026-1111"])
    assert not _same(_facts(cves=["CVE-2026-1111"]), gap)


def test_a_signal_read_as_context_never_counts() -> None:
    """The store leaves the evidence of a dismissed signal out: it is listed, never weighed."""
    dismissed = gate.RelatedSignal(id="d", lens="inside", source_provider="s", trigger_path="new_exposure")
    decision = _decide(_facts(port=443), dismissed)
    assert decision.record["reconcile"]["confidence"] == "low"
    assert decision.record["inputs"]["context_signals"] == ["d"]


def test_a_subject_that_is_the_finding_itself_is_compared_on_its_reference_as_before() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability", lens="world", subject_kind="vulnerability", subject_ref="CVE-2026-1111"
    )
    bare = gate.RelatedSignal(id="o", lens="inside", source_provider="s")
    assert gate.split_related(facts, [bare]) == ([bare], [])
