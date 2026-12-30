# SPDX-License-Identifier: Apache-2.0

"""#7333: a vulnerability another catalogue than CVE names is read by its OpenCTI id, then matched or watched."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from app.integrations.providers.opencti import _common, cve_reads, deliveries
from app.services.ctem.scoping import catalogue_vulnerabilities as catalogue
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signal_listeners
from app.services.organization import profile as oc

TODAY = date(2026, 12, 30)
CVE = "CVE-2026-1234"
STIX = "vulnerability--1f0c6b0e-0000-4000-8000-000000000001"


def _facts(ref: str = "EUVD-2026-9", **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=ref,
        source_provider="opencti",
        source_external_id="octi-1",
        subject_label=ref,
        evidence={"stix_type": "vulnerability", **evidence},
    )


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (_facts(), "octi-1"),
        (_facts("Some common name"), "octi-1"),
        (replace(_facts(), source_external_id=None, evidence={"stix_type": "vulnerability", "stix_id": STIX}), STIX),
        (_facts(STIX, stix_type="relationship:has", target_ref=STIX), STIX),
        (_facts(stix_type="relationship:has", target_ref=STIX, software=["Google Chrome"]), ""),
        (_facts(CVE), ""),
        (_facts(stix_type="malware"), ""),
        (replace(_facts(), source_provider="github"), ""),
        (replace(_facts(), trigger_path="blind_spot"), ""),
    ],
)
def test_the_id_a_vulnerability_without_a_cve_is_read_by(facts: gate.SignalFacts, expected: str) -> None:
    assert catalogue.vulnerability_id(facts) == expected


def test_an_alias_makes_it_the_cve() -> None:
    known = catalogue.known(_facts(), ((CVE,), ("Google Chrome",)), gate.LOOKUP_READ)
    assert gate.matched_cve_ids(known) == [CVE]
    assert known.cve_software == ("Google Chrome",)
    assert catalogue.read_names(known) == [CVE, "EUVD-2026-9"]
    assert catalogue.read_names(_facts(CVE)) == [CVE]


def _decide(facts: gate.SignalFacts, **kw: Any) -> gate.Decision:
    return gate.decide(oc.parse_profile({}), facts, today=TODAY, **kw)


@pytest.mark.parametrize("how", [gate.LOOKUP_READ, gate.LOOKUP_NOT_CONNECTED])
def test_with_neither_cve_nor_product_it_is_watched(how: str) -> None:
    decision = _decide(catalogue.known(_facts(), ((), ()), how))
    assert (decision.state, decision.record["reason_code"]) == ("watchlist", gate.NO_PRODUCT_CODE)
    assert decision.record["incomplete"] is False
    assert decision.record["reconcile"]["vulnerability_lookup"] == how


def test_a_product_nobody_runs_is_unmatched_as_for_a_cve() -> None:
    decision = _decide(catalogue.known(_facts(), ((), ("Some product",)), gate.LOOKUP_READ))
    assert (decision.state, decision.record["reason_code"]) == ("to_validate", "subject_unresolved")


@pytest.mark.parametrize("how", [gate.LOOKUP_NOT_READ, "OpenCTI did not answer", "no reader", "no OpenCTI access"])
def test_an_unanswered_read_decides_nothing(how: str) -> None:
    assert _decide(catalogue.known(_facts(), None, how)).record["incomplete"] is True


def test_a_vulnerability_its_cve_follows_is_closed() -> None:
    decision = _decide(catalogue.known(_facts(), ((CVE,), ()), gate.LOOKUP_READ), followed_as=CVE)
    assert (decision.state, decision.record["reason_code"]) == ("discarded", gate.SAME_VULNERABILITY_CODE)
    assert decision.record["reason_params"] == {"cve": CVE}


def test_a_cve_signal_is_decided_as_before() -> None:
    decision = _decide(replace(_facts(CVE), cve_lookup=gate.LOOKUP_READ))
    assert (decision.state, decision.record["reason_code"]) == ("to_validate", "subject_unresolved")
    assert "vulnerability_lookup" not in decision.record["reconcile"]


@pytest.mark.parametrize(
    ("name", "aliases", "cves"),
    [
        ("EUVD-2026-9", ["GHSA-x", CVE.lower()], [CVE]),
        ("EUVD-2026-9", ["GHSA-x"], None),
        (CVE, ["CVE-2026-9999"], None),
    ],
)
def test_a_delivery_carries_the_cve_aliases(name: str, aliases: list[str], cves: list[str] | None) -> None:
    data = {"type": "vulnerability", "id": STIX, "name": name, "x_opencti_aliases": aliases}
    found = signal_listeners.match("opencti", "new_vulnerability", {"type": "create", "data": data})
    signal = found[1] if found else deliveries.signal(signal_listeners.LISTENERS[0], {"data": data})
    assert signal is not None
    assert signal["evidence"].get("cves") == cves


def _opencti(monkeypatch: pytest.MonkeyPatch, answers: list[tuple[Any, str | None]]) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def graphql(_client: Any, _url: str, _headers: Any, _query: str, variables: dict[str, Any]) -> Any:
        asked.append(variables)
        return answers[len(asked) - 1]

    monkeypatch.setattr(_common, "_graphql", graphql)
    return asked


def _nodes(kind: str, *nodes: dict[str, Any]) -> tuple[Any, None]:
    return {kind: {"edges": [{"node": node} for node in nodes]}}, None


async def test_the_records_are_read_in_two_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _opencti(
        monkeypatch,
        [
            _nodes(
                "vulnerabilities",
                {"id": "a", "name": "EUVD-1", "x_opencti_aliases": [CVE.lower(), "GHSA-1"]},
                {"id": "b", "standard_id": STIX, "name": "EUVD-2", "x_opencti_aliases": None},
            ),
            _nodes("stixCoreRelationships", {"from": {"name": "Google Chrome"}, "to": {"id": "b", "name": "EUVD-2"}}),
        ],
    )
    found = await cve_reads.read_vulnerability_records(None, "", {}, ["a", STIX, "gone"])  # type: ignore[arg-type]
    assert found == {"a": ((CVE,), ()), STIX: ((), ("Google Chrome",)), "gone": ((), ())}
    assert asked[1]["to"] == ["a", "b"]


async def test_a_cut_page_never_says_no_product(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cve_reads, "MAX_RELATIONS", 1)
    named = {"from": {"name": "Google Chrome"}, "to": {"id": "a"}}
    _opencti(
        monkeypatch,
        [
            _nodes("vulnerabilities", {"id": "a", "name": "EUVD-1"}, {"id": "b", "name": "EUVD-2"}),
            _nodes("stixCoreRelationships", named, named),
        ],
    )
    found = await cve_reads.read_vulnerability_records(None, "", {}, ["a", "b"])  # type: ignore[arg-type]
    assert found == {"a": ((), ("Google Chrome",)), "b": None}


async def test_a_failed_read_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti(monkeypatch, [(None, "down")])
    assert await cve_reads.read_vulnerability_records(None, "", {}, ["a"]) is None  # type: ignore[arg-type]
