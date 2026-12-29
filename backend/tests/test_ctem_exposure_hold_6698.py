# SPDX-License-Identifier: Apache-2.0

"""#6698: an asset OpenAEV listed as exposed opens no case before a port was read open on it (pure rules)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.services.ctem.scoping import exposure_codes
from app.services.ctem.scoping import exposure_hold as hold
from app.services.ctem.scoping import exposure_read as read
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import listed_assets, signals
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.listed_assets import OPEN_PORT_UNNAMED
from app.services.organization import profile as oc
from tests.ctem_related import echo

TODAY = date(2026, 12, 26)
NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
WIDE = {"protocols": ["tcp"], "ports": "top 1000", "count": 1000, "wide": True}


def _profile(**over: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": "Customer SaaS", "criticality": "critical", "asset_names": ["DMZ"]}],
            "assets_exposure": [{"name": "app.example.com", "group": "DMZ", "internet_facing": "yes"}],
            "asset_groups": [{"name": "DMZ", "internet_facing": "yes"}],
            **over,
        }
    )


def _listed(provider: str = "openaev", **evidence: Any) -> gate.SignalFacts:
    base: dict[str, Any] = {
        "event": "asset_created",
        "asset_category": "HOST",
        "hostnames": ["app.example.com"],
        "ips": ["203.0.113.7"],
        "internet_facing": True,
    }
    return gate.SignalFacts(
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref="app.example.com",
        source_provider=provider,
        source_external_id="asset-1",
        evidence={**base, **evidence},
    )


def _decide(facts: gate.SignalFacts, profile: Any = None) -> Any:
    related = [echo(facts)] if gate.marks_of(facts).named else []
    return gate.decide(profile or _profile(), facts, related=related, today=TODAY)


@pytest.mark.parametrize("category", ["HOST", "WEB_APPLICATION"])
def test_a_listed_asset_with_no_port_read_waits(category: str) -> None:
    decision = _decide(_listed(asset_category=category, urls=["https://app.example.com"]))
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE


def test_an_open_port_opens_the_case_on_the_severity_table() -> None:
    decision = _decide(_listed(ports=["443/tcp"]))
    assert decision.outcome == "case" and "severity_capped_by" not in decision.record
    assert decision.severity in {"P1", "P2"}


def test_a_web_application_on_a_web_port_opens_at_p3_with_the_cap_named() -> None:
    table = _decide(_listed(ports=["8080/tcp"]))
    for ports in (["443/tcp"], ["80/tcp", "443"]):
        web = _decide(_listed(asset_category="WEB_APPLICATION", ports=ports))
        assert (web.outcome, web.severity) == ("case", "P3")
        assert web.record["severity_capped_by"] == gate.WEB_PORTS_CAP
        assert web.record["severity_uncapped"] == table.severity
    for ports in (["8080/tcp"], ["443/tcp", "8080/tcp"]):
        other = _decide(_listed(asset_category="WEB_APPLICATION", ports=ports))
        assert other.severity == table.severity and "severity_capped_by" not in other.record


def test_a_clean_wide_scan_settles_and_a_narrow_or_silent_one_does_not() -> None:
    clean = read.with_scan_read({}, "i1", read.NONE_OPEN, WIDE, NOW)[listed_assets.SCAN_READS]
    settled = _decide(_listed(port_scan_reads=clean))
    assert settled.outcome == "discarded"
    assert settled.record["reason_code"] == exposure_codes.NO_OPEN_PORT_CODE
    for result, wide in ((read.NONE_OPEN, False), (read.NO_ANSWER, True)):
        reads = read.with_scan_read({}, "i1", result, {**WIDE, "wide": wide}, NOW)[listed_assets.SCAN_READS]
        assert _decide(_listed(port_scan_reads=reads)).outcome == "to_validate"


def test_a_port_read_after_a_clean_scan_wins() -> None:
    evidence = read.with_scan_read({}, "i1", read.NONE_OPEN, WIDE, NOW)
    evidence = read.with_ports(evidence, [read.parse_port_value("203.0.113.7:8443/tcp") or {}]) or {}
    assert _decide(_listed(**evidence)).outcome == "case"


def test_an_asset_the_gate_refuses_keeps_its_own_reason() -> None:
    strict = _profile(
        primary_assets=[{"name": "Lab", "criticality": "low", "asset_names": ["DMZ"]}],
        prioritization_policy={"min_primary_asset_criticality": "high"},
    )
    decision = _decide(_listed(), strict)
    exposed = _decide(_listed(ports=["443/tcp"]), strict)
    assert decision.outcome == exposed.outcome != "case"
    assert decision.record["reason_code"] == exposed.record["reason_code"] != exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE


def test_another_surface_signal_is_decided_as_before() -> None:
    assert _decide(_listed(provider="attack_surface", detail="new_host", ports=[])).severity == "P3"
    assert _decide(_listed(event="", source="attack_surface")).outcome == "case"
    assert (
        _decide(_listed(cves=["CVE-2026-1000"])).record.get("reason_code") != exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("203.0.113.7:443 (http)", ("203.0.113.7", 443, "", "http")),
        ("203.0.113.7:443", ("203.0.113.7", 443, "", "")),
        ("443", ("", 443, "", "")),
        ("App.Example.com:8443/tcp (https)", ("app.example.com", 8443, "tcp", "https")),
        ("[2001:db8::1]:53/udp", ("2001:db8::1", 53, "udp", "")),
    ],
)
def test_a_port_value_is_read_whole(value: str, expected: tuple[str, int, str, str]) -> None:
    found = read.parse_port_value(value)
    assert found is not None
    assert (found["host"], found["port"], found["protocol"], found["service"]) == expected


@pytest.mark.parametrize("value", ["", None, "0", "70000", "host only", "a b:443", "443,80"])
def test_a_value_that_names_no_port_is_refused(value: Any) -> None:
    assert read.parse_port_value(value) is None


def test_a_port_finding_keeps_its_host_whatever_follows_the_port() -> None:
    meta = {"finding_type": "portscan", "finding_value": "203.0.113.7:443 (http)", "finding_assets": ["web-1"]}
    assert openaev.finding_evidence(meta)["ips"] == ["203.0.113.7"]


def test_the_protocol_is_the_one_of_the_scan_and_never_guessed() -> None:
    base = {"finding_type": "portscan", "finding_value": "203.0.113.7:53 (domain)"}
    udp = read.with_ports({}, hold.finding_ports({**base, listeners.FINDING_PROTOCOL: "udp"})) or {}
    assert udp[listed_assets.PORTS] == ["53/udp"] and listed_assets.PORTS_WITHOUT_PROTOCOL not in udp
    unknown = read.with_ports({}, hold.finding_ports(base)) or {}
    assert unknown[listed_assets.PORTS] == ["53"] and unknown[listed_assets.PORTS_WITHOUT_PROTOCOL] == ["53"]
    known = read.with_ports(unknown, hold.finding_ports({**base, listeners.FINDING_PROTOCOL: "tcp"})) or {}
    assert known[listed_assets.PORTS] == ["53/tcp"] and listed_assets.PORTS_WITHOUT_PROTOCOL not in known
    assert hold.finding_ports({**base, "finding_observation": "PASSIVE"}) == []


def _scan(title: str, **content: Any) -> dict[str, Any]:
    return {"inject_id": "i1", "inject_title": title, "inject_content": content}


def test_the_width_of_a_scan() -> None:
    assert read.scan_width(_scan("Nmap - SYN Scan"))["wide"] is True
    udp = read.scan_width(_scan("Nmap - UDP Scan"))
    assert (udp["protocols"], udp["wide"]) == (["udp"], False)
    assert read.scan_width(_scan("Nmap - FIN Scan"))["wide"] is False
    few = read.scan_width(_scan("Nmap - SYN Scan", ports="80,443,8000-8010"))
    assert (few["count"], few["wide"]) == (13, False)
    assert read.scan_width(_scan("Nmap - SYN Scan", ports="1-65535"))["wide"] is True
    assert read.scan_width(_scan("Port check"))["wide"] is False


def _trace(message: str, status: str = "EXECUTED") -> dict[str, Any]:
    return {"execution_status": status, "execution_message": message}


@pytest.mark.parametrize(
    ("traces", "expected"),
    [
        ([], None),
        ([_trace("Nmap started", "INFO")], None),
        ([_trace("203.0.113.7 (asset web-1): host up, no open port")], read.NONE_OPEN),
        ([_trace("203.0.113.7: host up, 1 open port")], read.OPEN),
        ([_trace("203.0.113.7: host up, 3 open ports")], read.OPEN),
        ([_trace("203.0.113.7: host down or no response", "WARNING")], read.NO_ANSWER),
        ([_trace("203.0.113.7: not scanned, the scan timed out", "WARNING")], read.NO_ANSWER),
        (
            [
                _trace("203.0.113.7: host up, no open port"),
                _trace("203.0.113.8: host down or no response", "WARNING"),
            ],
            read.NO_ANSWER,
        ),
    ],
)
def test_what_a_scan_read_on_the_asset(traces: list[dict[str, Any]], expected: str | None) -> None:
    assert read.trace_result(traces) == expected


def test_a_new_delivery_keeps_the_port_written() -> None:
    before = {"event": "asset_created", "ports": ["443/tcp"], "port_services": {"443/tcp": "http"}}
    merged = signals.merge_evidence(before, {"event": "asset_created", "ips": ["203.0.113.7"]})
    assert merged["ports"] == ["443/tcp"] and merged["port_services"] == {"443/tcp": "http"}


def test_the_scan_that_settled_the_asset_outlives_later_silent_ones() -> None:
    evidence = read.with_scan_read({}, "clean", read.NONE_OPEN, WIDE, NOW)
    for n in range(read.READS_KEPT + 3):
        evidence = read.with_scan_read(evidence, f"silent-{n}", read.NO_ANSWER, WIDE, NOW)
    assert len(evidence[listed_assets.SCAN_READS]) == read.READS_KEPT
    assert (read.clean_read(evidence) or {})["inject_id"] == "clean"


def test_open_ports_openaev_never_names_stop_the_wait_on_the_second_read() -> None:
    look = hold._Look(reads=[("i1", read.OPEN, WIDE)], unnamed=["i1"])
    first = hold.apply_look({"event": "asset_created"}, look, NOW)
    assert read.due_scans(first) == ["i1"] and OPEN_PORT_UNNAMED not in first
    waiting = _decide(_listed(**first))
    assert (waiting.outcome, waiting.record["reason_code"]) == (
        "to_validate",
        exposure_codes.EXPOSURE_NOT_CONFIRMED_CODE,
    )
    assert waiting.record["reason_params"] == {"open_port": "unnamed"}
    second = hold.apply_look(first, look, NOW)
    assert second[OPEN_PORT_UNNAMED] is True and not read.awaits_port_name(second)
    assert _decide(_listed(open_port_unnamed=True)).outcome == "case"
