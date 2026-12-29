"""A remediation option that cites a version the case does not carry is refused (partner 0ae1fa2e).

The Loop wrote "upgrade to 9.10.0 or later" and "residual risk none on the 9.10.0 fix" on a case
whose fixed version is unknown, and recommended closing on it. The option must cite the case's
fixed version, give the source it read (version_source), or name no version.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.ctem.decisions import remediation_decision as decision_rules
from tests.test_ctem_case_tools import SUMMARY, env  # noqa: F401 - fixture


def test_versions_the_case_does_not_carry_are_named() -> None:
    options = [
        {"key": "A", "label": "Upgrade the Macs to 9.10.0 or later", "residual_risk": "none on the 9.10.0 fix"},
        {"key": "B", "label": "Disable HTTP/2 on the frontends"},
    ]
    assert decision_rules.unverified_versions(options, []) == ["9.10.0"]
    assert decision_rules.unverified_versions(options, ["9.10.0"]) == []
    assert decision_rules.unverified_versions(options, ["", "v9.10.0"]) == []
    backed = [{**options[0], "version_source": "vendor release notes 9.10.0"}]
    assert decision_rules.unverified_versions(backed, []) == []
    assert decision_rules.unverified_versions("not a list", []) == []


def test_a_version_ending_a_sentence_is_named() -> None:
    options = [{"key": "A", "label": "Patch", "runbook": "Upgrade to 9.10.0.", "residual_risk": "none on 7.2.6."}]
    assert decision_rules.unverified_versions(options, []) == ["7.2.6", "9.10.0"]
    assert decision_rules.unverified_versions([{"key": "B", "label": "Address 1.2.3.4.5"}], []) == []


async def test_the_tool_refuses_an_unbacked_version(env: SimpleNamespace) -> None:  # noqa: F811
    env.case.fixed_version = None
    env.case.fixed_versions = {}
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=[{"key": "A", "label": "Upgrade to 9.10.0"}, {"key": "B", "label": "Accept"}],
        recommendation="A",
    )
    assert answer.startswith("Refused: the options cite version(s) 9.10.0") and "version_source" in answer
    assert env.db.commits == 0


def test_addresses_and_dates_are_not_versions() -> None:
    """An IPv4 literal, a CIDR, a host:port and a dd.mm.yyyy date are not versions (#2898)."""
    for label in (
        "Install the agent on 10.20.30.40",
        "Scan 192.168.1.0/24",
        "Connect to host 10.0.0.5:443",
        "Isolate 172.16.0.0/12 and 10.1.2.3.",
        "Rotate the keys by 28.11.2026",
    ):
        assert decision_rules.unverified_versions([{"key": "A", "label": label}], []) == [], label
    mixed = [{"key": "A", "label": "Upgrade the host 10.20.30.40 to 9.10.1"}]
    assert decision_rules.unverified_versions(mixed, ["9.10.1"]) == []
    assert decision_rules.unverified_versions(mixed, []) == ["9.10.1"]


def test_the_guard_reads_versioned_kinds_only() -> None:
    assert decision_rules.checks_versions("upgrade") and decision_rules.checks_versions("patch")
    for kind in ("restore_control", "config", "manual", "course_of_action", None):
        assert not decision_rules.checks_versions(kind), kind


async def test_the_tool_skips_the_guard_on_a_non_upgrade_case(env: SimpleNamespace) -> None:  # noqa: F811
    env.case.remediation_kind = "restore_control"
    env.case.fixed_version = None
    env.case.fixed_versions = {}
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=[{"key": "A", "label": "Restore the agent 7.2.6 on 10.20.30.40"}, {"key": "B", "label": "Accept"}],
        recommendation="A",
    )
    assert "cite version(s)" not in answer


async def test_the_tool_accepts_an_address_on_an_upgrade_case(env: SimpleNamespace) -> None:  # noqa: F811
    env.case.fixed_version = "9.10.1"
    env.case.fixed_versions = {}
    answer = await env.call(
        "decide_ctem_case_remediation",
        case_id=str(env.case.id),
        summary=SUMMARY,
        options=[{"key": "A", "label": "Upgrade the host 10.20.30.40 to 9.10.1"}, {"key": "B", "label": "Accept"}],
        recommendation="A",
    )
    assert "cite version(s)" not in answer
