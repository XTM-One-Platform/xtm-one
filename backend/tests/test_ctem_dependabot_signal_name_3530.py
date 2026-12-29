"""A Dependabot signal reads as advisory, package and repository (#3530).

A Dependabot alert's signal was named by its package alone (``tar``), so the
Signals list read as a wall of duplicates. The label now names the advisory
(the CVE id, else the GHSA id) and the repository; the subject reference stays
the package, so dedupe and case keys do not move. The one-off rename of the
signals recorded before is idempotent and touches only the label.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.github.deliveries import dependabot_signal_name
from app.services.ctem.scoping import scope_gate as ctem_scope_gate
from app.services.ctem.signals import signal_listeners as listeners


def _alert(**advisory: str) -> dict[str, Any]:
    return {
        "action": "created",
        "alert": {
            "number": 7,
            "html_url": "https://github.com/filigran/xtm-one/security/dependabot/7",
            "dependency": {"package": {"ecosystem": "npm", "name": "tar"}, "manifest_path": "package-lock.json"},
            "security_advisory": advisory,
            "security_vulnerability": {
                "severity": "high",
                "vulnerable_version_range": "< 7.5.2",
                "first_patched_version": {"identifier": "7.5.2"},
            },
        },
        "repository": {"id": 991, "full_name": "filigran/xtm-one"},
    }


def _signal(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("github", "dependabot_alert.created", payload)
    assert found is not None
    return found[1]


def _label(payload: dict[str, Any]) -> tuple[str, str]:
    found = listeners.match("github", "dependabot_alert.created", payload)
    assert found is not None
    return found[1]["ref"], found[1]["label"]


def test_the_name_puts_the_cve_first() -> None:
    assert dependabot_signal_name("tar", "filigran/xtm-one", cve_id="cve-2026-1234", ghsa_id="GHSA-a") == (
        "CVE-2026-1234: tar in xtm-one"
    )


def test_the_name_falls_back_to_the_ghsa_id() -> None:
    assert dependabot_signal_name("tar", "filigran/xtm-one", ghsa_id="GHSA-abcd-efgh-ijkl") == (
        "GHSA-abcd-efgh-ijkl: tar in xtm-one"
    )


def test_the_name_without_an_advisory_is_package_in_repository() -> None:
    assert dependabot_signal_name("tar", "filigran/xtm-one") == "tar in xtm-one"
    assert dependabot_signal_name("@scope/pkg", "") == "@scope/pkg"
    assert dependabot_signal_name("", "filigran/xtm-one", cve_id="CVE-2026-1") == ""


def test_a_dependabot_signal_keeps_its_package_reference_and_reads_distinctly() -> None:
    cve = _label(_alert(cve_id="CVE-2026-1234", ghsa_id="GHSA-x"))
    ghsa = _label(_alert(ghsa_id="GHSA-x"))
    bare = _label(_alert())
    assert cve[0] == ghsa[0] == bare[0] == "tar"
    assert (cve[1], ghsa[1], bare[1]) == (
        "CVE-2026-1234: tar in xtm-one",
        "GHSA-x: tar in xtm-one",
        "tar in xtm-one",
    )


def test_the_gate_reads_no_cve_out_of_the_display_label() -> None:
    """The scope gate's CVE inputs are those of the package-named signal (Aikido review on #3531).

    The advisory CVE in ``cve_id`` names no software (#4125); the case reads it (#4362), never the label.
    """
    signal = _signal(_alert(cve_id="CVE-2026-1234", ghsa_id="GHSA-x"))
    assert signal["evidence"][listeners.DISPLAY_LABEL] is True
    assert listeners.DISPLAY_LABEL == ctem_scope_gate.DISPLAY_LABEL
    named = ctem_scope_gate.signal_cve_ids(signal["ref"], signal["label"], signal["evidence"])
    before = ctem_scope_gate.signal_cve_ids(
        signal["ref"], signal["ref"], {k: v for k, v in signal["evidence"].items() if k != listeners.DISPLAY_LABEL}
    )
    assert named == before == []
    assert ctem_scope_gate.case_cve_ids(signal["ref"], signal["label"], signal["evidence"]) == ["CVE-2026-1234"]
    no_cve = _signal(_alert(ghsa_id="GHSA-x"))
    assert ctem_scope_gate.case_cve_ids(no_cve["ref"], "CVE-2026-9999: tar", no_cve["evidence"]) == []


def test_a_label_without_the_flag_is_still_read() -> None:
    assert ctem_scope_gate.signal_cve_ids("pkg", "CVE-2026-7001: pkg", {}) == ["CVE-2026-7001"]
