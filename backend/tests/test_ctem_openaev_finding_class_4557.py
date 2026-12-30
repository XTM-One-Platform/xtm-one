# SPDX-License-Identifier: Apache-2.0

"""#4557: an OpenAEV finding opens a case only when it is a read, active weakness linked to something.

A daily discovery scenario emitted hundreds of ``text`` notes (``tls_findings``, ``<ip>:443: leaf key
RSA 2048 below the RSA 3072 transition floor``); each opened a P1 or P2 case per host on the
criticality of a primary asset reached through an inferred rule. The gate now reads the finding's
class: a note, a passive observation, a finding linked to nothing or one never read goes to the
watchlist with its reason code; a weakness keeps the normal path, its own severity weighed on the
policy floor, and an inferred link never lifts it above that severity.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.openaev._common import parse_finding
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners as listeners
from app.services.organization import profile as oc
from tests.ctem_related import echo

TODAY = date(2026, 12, 10)
HOST = "tenant-7.example.com"


def _profile() -> oc.OrganizationProfile:
    # The primary asset is reached by its group name only: an inferred link, as in the cases seen.
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Customer SaaS", "criticality": "critical", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": HOST, "group": "DMZ", "internet_facing": "yes"}],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
        }
    )


def _fields(raw: dict[str, Any]) -> dict[str, Any]:
    payload = openaev_resync.finding_delivery({"finding_assets": [{"asset_id": "a-1", "asset_name": HOST}], **raw}, "")
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]


def _decide(
    evidence: dict[str, Any], related: list[gate.RelatedSignal] | None = None, subject: str = HOST
) -> gate.Decision:
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=subject,
        source_provider="openaev",
        evidence=evidence,
    )
    if related is None:
        # Two lenses on the finding: medium confidence, so a critical scope is 5 points, P1, before any cap.
        related = [echo(facts)] if gate.marks_of(facts).named else []
    return gate.decide(_profile(), facts, related=related, today=TODAY)


TLS_NOTE = {
    "finding_id": "f-1",
    "finding_type": "text",
    "finding_name": "tls_findings",
    "finding_value": "203.0.113.7:443: leaf key RSA 2048 below the RSA 3072 transition floor",
}


def test_a_text_note_on_a_critical_inferred_host_is_watched_not_a_case() -> None:
    decision = _decide(_fields(TLS_NOTE)["evidence"])
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == "finding_note"
    assert decision.record["reason_params"] == {"type": "text"}
    assert decision.record["finding_class"] == "note"
    assert decision.severity is None or decision.severity == ""


@pytest.mark.parametrize("kind", ["text", "number", "port", "portscan", "ipv4", "action_output", "username"])
def test_every_type_that_is_no_weakness_is_a_note(kind: str) -> None:
    evidence = {"resource_type": "finding", "finding_type": kind, "assets": [HOST]}
    assert gate.finding_class(_facts(evidence)) == "note"


def _facts(evidence: dict[str, Any]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=HOST,
        source_provider="openaev",
        evidence=evidence,
    )


def test_a_cve_finding_of_the_same_scan_opens_the_case() -> None:
    decision = _decide(
        _fields({"finding_id": "f-2", "finding_type": "cve", "finding_value": "CVE-2026-1234"})["evidence"]
    )
    assert decision.outcome == "case"
    assert decision.record["finding_class"] == "weakness"


def test_a_passive_weakness_is_watched_whatever_its_type() -> None:
    raw = {
        "finding_id": "f-3",
        "finding_type": "cve",
        "finding_value": "CVE-2026-1234",
        "finding_observation": "PASSIVE",
    }
    fields = _fields(raw)
    assert fields["evidence"]["finding_observation"] == "PASSIVE"
    decision = _decide(fields["evidence"])
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "finding_passive"


def test_the_same_finding_observed_active_is_in_scope() -> None:
    raw = {
        "finding_id": "f-3",
        "finding_type": "cve",
        "finding_value": "CVE-2026-1234",
        "finding_observation": "ACTIVE",
    }
    assert _decide(_fields(raw)["evidence"]).outcome == "case"


def test_a_finding_linked_to_nothing_is_watched() -> None:
    raw: dict[str, Any] = {
        "finding_id": "f-4",
        "finding_type": "vulnerability",
        "finding_value": "key below transition floor",
        "finding_assets": [],
        "finding_inject_id": None,
    }
    finding = parse_finding(raw)
    assert finding is not None and finding.orphan
    meta = openaev.finding_meta(finding)
    assert meta["finding_orphan"] is True
    evidence = {"resource_type": "finding", "finding_type": "vulnerability", "finding_orphan": True}
    # On a host of the inventory, and on one it does not hold (#7317).
    for subject in (HOST, "unknown.example.net"):
        decision = _decide(evidence, subject=subject)
        assert (decision.outcome, decision.record["reason_code"]) == ("watchlist", "finding_orphan")


def test_a_censys_finding_with_no_asset_and_a_live_inject_is_a_host_to_review() -> None:
    raw = {
        "finding_id": "f-11",
        "finding_type": "cve",
        "finding_value": "CVE-2026-1234",
        "finding_assets": [],
        "finding_inject_id": ["inj-censys"],
    }
    finding = parse_finding(raw)
    assert finding is not None and finding.unlinked and not finding.orphan
    assert openaev.finding_meta(finding)["finding_unlinked"] is True
    # A host the inventory does not hold: watched as a host to review, no case.
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref="unknown.example.net",
        source_provider="openaev",
        evidence={"resource_type": "finding", "finding_type": "cve", "finding_unlinked": True},
    )
    assert gate.finding_class(facts) == "unlinked"
    decision = gate.decide(_profile(), facts, today=TODAY)
    assert (decision.outcome, decision.record["reason_code"]) == ("watchlist", "finding_unlinked")
    # Its host matched exactly in the inventory: decided as the weakness it is.
    assert gate.finding_class(facts, host_matched=True) == "weakness"
    matched = _decide(
        {"resource_type": "finding", "finding_type": "cve", "finding_unlinked": True, "hostnames": [HOST]}
    )
    assert matched.record["finding_class"] == "weakness"


def test_an_answer_that_says_nothing_of_the_inject_is_never_orphan() -> None:
    finding = parse_finding({"finding_id": "f-5", "finding_type": "cve", "finding_value": "CVE-1"})
    assert finding is not None and not finding.orphan


def test_an_unread_finding_is_held_not_decided_on_asset_criticality() -> None:
    evidence = {"resource_type": "finding", "event": "finding_created", "assets": [HOST]}
    decision = _decide(evidence)
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "finding_unread"


def test_a_weakness_below_the_severity_floor_is_watched_on_its_own_severity() -> None:
    raw = {
        "finding_id": "f-6",
        "finding_type": "weakness",
        "finding_value": "weak cipher",
        "finding_severity": "medium",
    }
    fields = _fields(raw)
    assert fields["evidence"]["finding_severity"] == "medium"
    decision = _decide(fields["evidence"])
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "below_severity_floor"
    assert decision.record["reason_params"] == {"severity": "medium", "minimum": "high"}


def test_an_inferred_link_never_lifts_a_weakness_above_its_own_severity() -> None:
    raw = {
        "finding_id": "f-7",
        "finding_type": "weakness",
        "finding_value": "weak protocol",
        "finding_severity": "high",
    }
    decision = _decide(_fields(raw)["evidence"])
    assert decision.outcome == "case"
    assert decision.record["scope"]["primary_asset_basis"] == "inferred"
    assert decision.severity == "P2"
    assert decision.record["severity_capped_by"] == gate.INFERRED_LINK_CAP
    assert decision.record["severity_uncapped"] == "P1"


def test_a_weakness_with_no_stated_severity_on_an_inferred_link_is_p3() -> None:
    decision = _decide(_fields({"finding_id": "f-8", "finding_type": "cve", "finding_value": "CVE-2026-9"})["evidence"])
    assert decision.severity == "P3" and decision.record["severity_capped_by"] == gate.INFERRED_LINK_CAP


def test_a_signal_of_another_source_has_no_finding_class() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=HOST,
        source_provider="attack_surface",
        evidence={"finding_type": "text"},
    )
    assert gate.finding_class(facts) == ""


def test_observation_tags_location_and_severity_reach_the_evidence() -> None:
    raw = {
        "finding_id": "f-9",
        "finding_type": "vulnerability",
        "finding_value": "203.0.113.7:443: key RSA 2048 below the RSA 3072 transition floor",
        "finding_observation": "ACTIVE",
        "finding_tags": ["t-1", {"tag_id": "t-2", "tag_name": "pqc"}],
        "finding_severity": "Medium",
        "finding_assets": ["a-1"],
        "finding_location": {"target_name": HOST, "target_category": "asset"},
    }
    finding = parse_finding(raw)
    assert finding is not None
    assert finding.asset_labels == (HOST,)
    assert finding.tags == ("t-1", "pqc") and finding.severity == "medium"
    payload = openaev_resync.finding_delivery(raw, "")
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    evidence = found[1]["evidence"]
    assert evidence["finding_observation"] == "ACTIVE"
    assert evidence["finding_tags"] == ["t-1", "pqc"]
    assert evidence["finding_severity"] == "medium"
    assert evidence["finding_location_name"] == HOST
    # #4557: a vulnerability finding keeps its value (a weakness in words, never a secret).
    assert evidence["finding_value"].startswith("203.0.113.7:443")


def test_an_older_openaev_with_no_observation_reads_active() -> None:
    finding = parse_finding({"finding_id": "f-10", "finding_type": "cve", "finding_value": "CVE-1"})
    assert finding is not None and finding.observation == "ACTIVE"
    assert openaev.finding_meta(finding)["finding_observation"] == "ACTIVE"


# Sam, 10 Dec 2026: passive by source contract (Censys, Shodan) when OpenAEV stamped no observation.


def _from_source(raw: dict[str, Any], source: str) -> dict[str, Any]:
    payload = openaev_resync.finding_delivery(
        {"finding_assets": [{"asset_id": "a-1", "asset_name": HOST}], **raw}, "", source
    )
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]["evidence"]


@pytest.mark.parametrize("source", ["openaev_censys", "openaev_shodan"])
def test_a_censys_or_shodan_finding_with_no_observation_is_passive(source: str) -> None:
    raw = {"finding_id": "f-20", "finding_type": "cve", "finding_value": "CVE-2026-1234"}
    evidence = _from_source(raw, source)
    assert evidence["finding_observation"] == "PASSIVE" and evidence["finding_source"] == source
    decision = _decide(evidence)
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "finding_passive"


def test_a_censys_text_note_carrying_the_active_default_is_passive() -> None:
    # OpenAEV #10424 stamps the observation on port scan and CVE outputs only: a text note answers the default.
    evidence = _from_source({**TLS_NOTE, "finding_observation": "ACTIVE"}, "openaev_censys")
    assert evidence["finding_observation"] == "PASSIVE"
    assert _decide(evidence).outcome == "watchlist"


def test_a_censys_cve_openaev_stamped_active_stays_active() -> None:
    raw = {
        "finding_id": "f-21",
        "finding_type": "cve",
        "finding_value": "CVE-2026-1234",
        "finding_observation": "ACTIVE",
    }
    evidence = _from_source(raw, "openaev_censys")
    assert evidence["finding_observation"] == "ACTIVE"
    assert _decide(evidence).outcome == "case"


def test_an_active_source_with_no_observation_stays_active() -> None:
    raw = {"finding_id": "f-22", "finding_type": "cve", "finding_value": "CVE-2026-1234"}
    evidence = _from_source(raw, "openaev_nuclei")
    assert evidence["finding_observation"] == "ACTIVE"
    assert _decide(evidence).outcome == "case"


@pytest.mark.asyncio
async def test_live_intake_reads_the_inject_for_its_source(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import openaev_events as events

    async def _read(_iid: str, path: str) -> Any:
        assert path == "/api/injects/inj-1"
        return {"inject_id": "inj-1", "inject_type": "openaev_censys"}

    monkeypatch.setattr(events, "_read_object", _read)
    finding = parse_finding(
        {"finding_id": "f-23", "finding_type": "cve", "finding_value": "CVE-1", "finding_inject_id": "inj-1"}
    )
    assert finding is not None
    sourced = await events.with_inject_source("i-1", finding)
    assert sourced.source == "openaev_censys" and sourced.passive


@pytest.mark.asyncio
async def test_an_unread_inject_leaves_the_finding_as_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import openaev_events as events

    async def _read(_iid: str, _path: str) -> Any:
        return None

    monkeypatch.setattr(events, "_read_object", _read)
    finding = parse_finding(
        {"finding_id": "f-24", "finding_type": "cve", "finding_value": "CVE-1", "finding_inject_id": "inj-2"}
    )
    assert finding is not None
    assert (await events.with_inject_source("i-1", finding)) is finding
