"""One effective CVSS (v4, then v3, then v2; 0 is no score) for the scope gate and the OpenCTI tools (#4442).

The case read moved to this order with the shared helper; the scope gate's OpenCTI score read and
the OpenCTI entity text read only ``x_opencti_cvss_base_score`` (v3), so a CVE scored only in v4
reached ``cvss_min`` as "no score read" and agents saw no CVSS on it.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.opencti import cvss as shared
from app.integrations.providers.opencti._common import (_ENTITY_FIELDS,
                                                        _format_entity)
from app.services import ctem_cve_software
from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store


def _facts(**kw: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="code_flaw", lens="cyber", subject_kind="vulnerability", subject_ref="CVE-2026-0102", **kw
    )


def test_effective_cvss_reads_v4_then_v3_then_v2() -> None:
    assert shared.effective_cvss({"4": 8.4, "3": 9.1, "2": 10}, "advisory") == shared.Cvss(8.4, "4", "advisory")
    assert shared.effective_cvss({"4": 0.0, "3": 7.5}, "opencti") == shared.Cvss(7.5, "3", "opencti")
    assert shared.effective_cvss({"3": "0", "2": "5.0"}, "opencti") == shared.Cvss(5.0, "2", "opencti")
    assert shared.effective_cvss({"4": True, "3": 11, "2": None}, "opencti") == shared.NO_CVSS
    assert shared.highest_cvss([shared.NO_CVSS, shared.Cvss(8.2, "4", "x"), shared.Cvss(8.4, "3", "y")]).score == 8.4
    assert shared.highest_cvss([]) == shared.NO_CVSS


def test_the_gate_score_read_takes_a_v4_only_cve_with_its_version() -> None:
    nodes = [
        {"name": "CVE-2026-0101", "x_opencti_cvss_v4_base_score": 8.2, "x_opencti_cvss_base_score": 0},
        {"name": "CVE-2026-0102", "x_opencti_cvss_v4_base_score": 8.4, "x_opencti_epss_score": 0.0052},
    ]
    assert ctem_cve_software.highest_scores(nodes) == (8.4, 0.0052, False)
    assert ctem_cve_software.highest_cvss_of(nodes) == shared.Cvss(8.4, "4", "opencti")
    assert "x_opencti_cvss_v4_base_score" in ctem_cve_software._OCTI_VULN_SCORES
    assert "x_opencti_cvss_v2_base_score" in ctem_cve_software._OCTI_VULN_SCORES


def test_cvss_min_weighs_a_v4_only_cve_on_its_v4_score_and_records_the_version() -> None:
    facts = _facts(cve_cvss=8.4, cve_cvss_source="opencti", cve_cvss_version="4")
    scores = gate.signal_scores(facts)
    assert (scores["cvss"], scores["cvss_source"], scores["cvss_version"]) == (8.4, "opencti", "4")


def test_an_evidence_cvss_of_zero_never_hides_the_opencti_score() -> None:
    facts = _facts(evidence={"cvss_base_score": 0.0}, cve_cvss=8.2, cve_cvss_version="4")
    scores = gate.signal_scores(facts)
    assert (scores["cvss"], scores["cvss_source"], scores["cvss_version"]) == (8.2, "opencti", "4")
    advisory = _facts(evidence={"cvss_base_score": 8.4, "cvss_version": "4"})
    assert gate.signal_scores(advisory)["cvss_version"] == "4"


def test_the_store_carries_the_version_of_the_opencti_read() -> None:
    assert store._RESOLVE_IGNORED_FACTS["cve_cvss_version"] == ""
    opencrq = store.with_opencrq_scores(_facts(), (7.0, None), "read")
    assert (opencrq.cve_cvss, opencrq.cve_cvss_source, opencrq.cve_cvss_version) == (7.0, "opencrq", "")


def test_the_opencti_tools_print_every_cvss_version_with_its_vector() -> None:
    assert "x_opencti_cvss_v4_base_score" in _ENTITY_FIELDS and "x_opencti_cvss_v2_base_score" in _ENTITY_FIELDS
    text = _format_entity(
        {
            "entity_type": "Vulnerability",
            "name": "CVE-2026-0102",
            "x_opencti_cvss_v4_base_score": 8.4,
            "x_opencti_cvss_v4_base_severity": "HIGH",
            "x_opencti_cvss_v4_vector_string": "CVSS:4.0/AV:N",
            "x_opencti_cvss_base_score": 0,
            "x_opencti_cvss_v2_base_score": 5.0,
        }
    )
    assert "CVSS v4: 8.4 (HIGH) CVSS:4.0/AV:N" in text
    assert "CVSS v2: 5" in text
    assert "CVSS v3" not in text
