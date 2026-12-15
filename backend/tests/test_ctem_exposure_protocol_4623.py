# SPDX-License-Identifier: Apache-2.0

"""#4623: the protocol of an exposed port (``/udp`` vs ``/tcp``) is carried through exposure validation.

- Planning: the exposure proof rule prescribes a UDP-capable check for a UDP port and the
  ticket instead option when the OpenAEV instance holds no UDP-capable inject contract.
- Coverage: a TCP-only recurring scan never covers a UDP port (nor a UDP-only scan a TCP port).
- Recording: a pass whose check never read the exposed port's protocol is recorded inconclusive,
  with a reason naming the mismatch; a TCP case checked over TCP resolves as before.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.agents import builtin_agents as ba
from app.services import ctem_exposure_rescan as rescan
from tests.test_ctem_case_tools import env  # noqa: F401 (fixture)
from tests.test_ctem_exposure_rescan_4301 import (HOST, INTEGRATION, NOW,
                                                  _case, _Session)

# --- Acceptance 1: the plan prescribes a UDP-capable check -----------------------


def test_the_proof_rule_prescribes_a_udp_capable_check_and_the_ticket_fallback() -> None:
    rule = ba.CTEM_EXPOSURE_PROOF_RULE
    assert "Nmap -sU -p and the port number, or a service-specific UDP probe, never a TCP connect" in rule
    assert "a TCP-only recurring scan never covers a UDP port" in rule
    assert "control.ports" in rule and "recorded inconclusive" in rule
    assert "no UDP-capable inject contract" in rule and "ticket_instead" in rule
    # Still one constant, read once by the case listener and once by the reminder (#4306).
    assert ba.CTEM_F1_CASE_ASSIGNMENT["prompt"].count(rule) == 1


def test_the_loop_persona_states_the_protocol_rule() -> None:
    from pathlib import Path

    persona = (
        Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    ).read_text(encoding="utf-8")
    assert "The protocol of each port is carried (#4623)" in persona
    assert "`-sU -p` with the port number" in persona and "ticket instead" in persona


# --- Acceptance 2: a TCP-only recurring scan never covers a UDP port -------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"inject_title": "Nmap SYN port scan"}, {"tcp"}),
        ({"inject_title": "Daily Nmap scan"}, {"tcp"}),
        ({"inject_title": "Nmap -sU scan"}, {"udp"}),
        ({"inject_title": "Nmap UDP port scan"}, {"udp"}),
        ({"inject_title": "Nmap -sS -sU scan"}, {"tcp", "udp"}),
        ({"inject_title": "Nmap TCP and UDP port scan"}, {"tcp", "udp"}),
    ],
)
def test_a_scan_reads_the_protocols_it_names(row: dict[str, Any], expected: set[str]) -> None:
    assert rescan.scan_protocols(row) == expected


def test_signal_evidence_ports_keep_their_protocol() -> None:
    assert rescan.evidence_ports({"new_port": "161/udp"}) == {"161/udp"}
    assert rescan.evidence_ports({"ports": ["443/tcp", "53/UDP"], "port": None}) == {"443/tcp", "53/udp"}
    # A bare port says nothing about its protocol.
    assert rescan.evidence_ports({"ports": [443]}) == set()
    assert rescan.evidence_ports(None) == set()


def _openaev_with(scan_title: str) -> Any:
    async def read(_integration: str, method: str, path: str, _body: Any) -> Any:
        if path == "/api/endpoints/search":
            return {"content": [{"asset_id": "a-1", "asset_hostname": HOST, "asset_ips": ["10.0.0.5"]}]}
        if path == "/api/assets/a-1/injects/search":
            return {"content": [{"inject_title": scan_title, "inject_exercise": "sim-1"}]}
        if path == "/api/exercises/sim-1":
            return {"exercise_id": "sim-1", "exercise_scenario": "S"}
        if path == "/api/scenarios/S":
            return {"scenario_id": "S", "scenario_recurrence": "0 0 3 * * *"}
        return None

    return read


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ports", "scan", "planned"),
    [
        ({"161/udp"}, "Nmap SYN port scan", 0),
        ({"161/udp"}, "Nmap -sU port scan", 1),
        ({"443/tcp"}, "Nmap -sU port scan", 0),
        ({"443/tcp"}, "Nmap SYN port scan", 1),
        (set(), "Nmap SYN port scan", 1),
    ],
)
async def test_a_recurring_scan_covers_a_case_only_over_its_ports_protocol(
    monkeypatch: pytest.MonkeyPatch, ports: set[str], scan: str, planned: int
) -> None:
    async def _ports(_db: Any, _case: Any) -> set[str]:
        return set(ports)

    monkeypatch.setattr(rescan, "case_ports", _ports)
    case = _case()
    count = await rescan.attach_rescan_plans(
        _Session([case]),  # type: ignore[arg-type]
        now=NOW,
        reader=_openaev_with(scan),
        integration_ids=[INTEGRATION],
    )
    assert count == planned
    assert case.validation_plan is bool(planned)


# --- Acceptance 3: a mismatch is recorded inconclusive -----------------------------


def test_the_mismatch_names_the_unread_port() -> None:
    why = rescan.protocol_mismatch({"161/udp"}, {"161/tcp"})
    assert "protocol mismatch" in why and "161/udp" in why and "161/tcp" in why
    assert "protocol not stated" in rescan.protocol_mismatch({"161/udp"}, None)
    assert rescan.protocol_mismatch({"161/udp"}, {"161/udp"}) == ""
    # A TCP case checked with no ports named keeps its existing behaviour (#4300, #4301, #4305, #4306).
    assert rescan.protocol_mismatch({"443/tcp"}, None) == ""
    assert rescan.protocol_mismatch(set(), {"443/tcp"}) == ""


def _exposure_case(seen: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, ports: set[str]) -> None:
    seen.case.remediation_kind = "close_exposure"
    seen.case.keys = [f"close_exposure:asset/{HOST}"]
    seen.case.state = "remediating"

    async def _ports(_db: Any, _case: Any) -> set[str]:
        return set(ports)

    monkeypatch.setattr(rescan, "case_ports", _ports)


@pytest.mark.asyncio
async def test_a_tcp_check_on_a_udp_port_is_recorded_inconclusive(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exposure_case(env, monkeypatch, {"161/udp"})
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref=f"inject-{uuid.uuid4().hex[:6]}",
            result="not_exposed",
            control={"target": "control.example.com:443", "answered": True, "ports": ["161/tcp"]},
        )
    )
    assert env.case.state == "remediating"
    newest = env.case.validations[-1]
    assert newest["result"] == "inconclusive" and newest["reported_result"] == "not_exposed"
    assert "protocol mismatch" in newest["note"] and "161/udp" in newest["note"]
    assert "161/udp" in newest["protocol_mismatch"]
    assert "protocol mismatch" in body["protocol_mismatch"]
    assert "over their own protocol" in body["inconclusive"]


@pytest.mark.asyncio
async def test_the_mismatch_survives_a_long_caller_note(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5154 review: a caller note filling the cap never drops the mismatch reason, kept in its own field."""
    _exposure_case(env, monkeypatch, {"161/udp"})
    await env.call(
        "record_ctem_case_validation",
        case_id=str(env.case.id),
        provider="openaev",
        ref=f"inject-{uuid.uuid4().hex[:6]}",
        result="not_exposed",
        note="verdict " * 80,
        control={"target": "control.example.com:443", "answered": True, "ports": ["161/tcp"]},
    )
    newest = env.case.validations[-1]
    assert newest["result"] == "inconclusive"
    assert "protocol mismatch" in newest["protocol_mismatch"] and "161/udp" in newest["protocol_mismatch"]


@pytest.mark.asyncio
async def test_a_udp_check_on_a_udp_port_resolves(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exposure_case(env, monkeypatch, {"161/udp"})
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="inject-udp",
            result="not_exposed",
            control={"target": "control.example.com:443", "answered": True, "ports": ["161/udp"]},
        )
    )
    assert env.case.state == "resolved"
    assert "protocol_mismatch" not in body


# --- Acceptance 4: an existing TCP case is unchanged --------------------------------


@pytest.mark.asyncio
async def test_a_tcp_case_with_no_ports_named_resolves_as_before(
    env: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exposure_case(env, monkeypatch, {"443/tcp"})
    body = json.loads(
        await env.call(
            "record_ctem_case_validation",
            case_id=str(env.case.id),
            provider="openaev",
            ref="inject-tcp",
            result="not_exposed",
            control={"target": "control.example.com:443", "answered": True},
        )
    )
    assert env.case.state == "resolved"
    assert "protocol_mismatch" not in body


def test_the_checked_ports_travel_on_the_control_object(env: SimpleNamespace) -> None:  # noqa: F811
    """No new property (schema budget): the ports ride on control, the proof rule names them."""
    tool = next(d for d in env.defs if d.name == "record_ctem_case_validation")
    assert tool.input_schema["properties"]["control"]["type"] == "object"
    assert "checked_ports" not in tool.input_schema["properties"]
    assert "control.ports" in ba.CTEM_EXPOSURE_PROOF_RULE
