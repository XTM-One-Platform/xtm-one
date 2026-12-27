# SPDX-License-Identifier: Apache-2.0

"""#6849: what the NodeZero, Picus and AttackIQ reads make of the documented answers.

The bodies follow each vendor's published shapes; no live tenant was read.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from app.integrations.providers.attackiq import signals as attackiq
from app.integrations.providers.horizon3 import _common as nodezero_client
from app.integrations.providers.horizon3 import signals as nodezero
from app.integrations.providers.horizon3._common import GqlResult
from app.integrations.providers.picus import signals as picus
from app.services.ctem.sources import simulations
from app.services.ctem.sources.contract import SourceRead
from app.services.ctem.sources.reads import readings

ALL = (nodezero.PROVEN_PATH, nodezero.VULNERABILITY_PATH, nodezero.CREDENTIAL_PATH)
SECRET = "Summ3r-2026-secret"


def _series(**over: Any) -> dict[str, Any]:
    return {
        "name": "Log4Shell on 10.0.0.5",
        "last_weakness_uuid": "w-1",
        "first_seen_at": "2026-12-01T00:00:00Z",
        "last_seen_at": "2026-12-20T00:00:00Z",
        "vuln_id": "CVE-2021-44228",
        "vuln_name": "Log4Shell",
        "vuln_aliases": [],
        "status": "OPEN",
        "severity": "CRITICAL",
        "affected_asset_name": "10.0.0.5:8080",
        "ip": "10.0.0.5",
        "port": 8080,
        "protocol": "tcp",
        "last_found_op_id": "op-1",
        "last_mitigated_op_id": None,
        "annotation_status": None,
        "attack_paths_count": 2,
        **over,
    }


def _nodezero(
    monkeypatch: pytest.MonkeyPatch,
    *,
    series: list[dict[str, Any]] | None = None,
    weaknesses: list[dict[str, Any]] | None = None,
    ops: dict[str, dict[str, Any]] | None = None,
    rapid: list[dict[str, Any]] | None = None,
    credentials: list[dict[str, Any]] | None = None,
    fail: str = "",
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _call(_self: Any, document: str, variables: dict[str, Any] | None, action: str, **_kw: Any) -> GqlResult:
        sent = variables or {}
        calls.append((document, sent))
        if fail and fail in document:
            return GqlResult(error="Error: Horizon3 NodeZero could not list")
        page = (sent.get("page_input") or {}).get("page_num", 1)
        rows: Callable[[list[Any] | None], list[Any]] = lambda r: (r or [])[(page - 1) * 100 : page * 100]  # noqa: E731
        if "weakness_series_page" in document:
            return GqlResult(data={"weakness_series_page": {"weakness_series": rows(series)}})
        if "weaknesses_page" in document:
            wanted = sent["page_input"]["filter_by_inputs"][0]["values"]
            return GqlResult(
                data={"weaknesses_page": {"weaknesses": [w for w in weaknesses or [] if w["uuid"] in wanted]}}
            )
        if "one_click_verify_data" in document:
            return GqlResult(data={"op": (ops or {}).get(sent["id"])})
        if "has_rapid_response_access" in document:
            return GqlResult(data={"session_user_account": {"has_rapid_response_access": rapid is not None}})
        if "rapid_response_assets_page" in document:
            return GqlResult(data={"rapid_response_assets_page": {"rapid_response_assets": rows(rapid)}})
        if "pentests_page" in document:
            return GqlResult(data={"pentests_page": {"pentests": [{"op_id": "op-9"}, {"op_id": "op-8"}]}})
        if "credentials_page" in document:
            return GqlResult(data={"credentials_page": {"credentials": rows(credentials)}})
        raise AssertionError(document)

    monkeypatch.setattr(nodezero_client.NodeZeroClient, "call", _call)
    return calls


def _only(read: SourceRead, spec: str) -> dict[str, Any]:
    assert not read.errors
    (items,) = read.findings[spec].values()
    fields = nodezero.SPECS[spec].fields(items[0])
    assert fields is not None
    return fields


async def test_a_weakness_with_proof_is_proven_on_the_cve(monkeypatch: pytest.MonkeyPatch) -> None:
    proof = {"uuid": "w-1", "has_proof": True, "affected_host": {"host_name": "srv-app-1", "host_names": []}}
    _nodezero(monkeypatch, series=[_series()], weaknesses=[proof])
    fields = _only(await nodezero.read_account("us||k", ALL, "i-1"), "proven_cve")
    assert (fields["ref"], fields["label"]) == ("CVE-2021-44228", "CVE-2021-44228 on srv-app-1")
    evidence = fields["evidence"]
    assert evidence["proof_of_exploitation"] is True and evidence["cve_id"] == "CVE-2021-44228"
    assert evidence["assets"] == ["srv-app-1", "10.0.0.5", "10.0.0.5:8080"]
    assert nodezero.SPECS["proven_cve"].subject_kind == "vulnerability"


@pytest.mark.parametrize("weaknesses", [[], [{"uuid": "w-1", "has_proof": False}], [{"uuid": "w-1"}]])
async def test_a_weakness_without_proof_is_never_proven(
    monkeypatch: pytest.MonkeyPatch, weaknesses: list[dict[str, Any]]
) -> None:
    _nodezero(monkeypatch, series=[_series()], weaknesses=weaknesses)
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert set(read.findings) == {"unproven_cve"}
    assert nodezero.SPECS["unproven_cve"].trigger_path == "new_vulnerability"
    assert _only(read, "unproven_cve")["evidence"]["proof_of_exploitation"] is False


async def test_a_weakness_of_nodezero_s_own_has_the_asset_as_its_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _series(vuln_id="H3-2022-0001", vuln_name="Weak SMB configuration")
    _nodezero(monkeypatch, series=[row], weaknesses=[{"uuid": "w-1", "has_proof": True}])
    fields = _only(await nodezero.read_account("us||k", ALL, "i-1"), "proven_weakness")
    assert fields["ref"] == "10.0.0.5" and "cve_id" not in fields["evidence"]
    assert fields["evidence"]["vulnerability_id"] == "H3-2022-0001"


async def test_a_regressed_weakness_is_listed_again_under_the_same_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _nodezero(monkeypatch, series=[_series()])
    first = await nodezero.read_account("us||k", ALL, "i-1")
    _nodezero(monkeypatch, series=[_series(status="REGRESSED", last_weakness_uuid="w-7")])
    again = await nodezero.read_account("us||k", ALL, "i-1")
    assert _only(first, "unproven_cve")["external_id"] == _only(again, "unproven_cve")["external_id"]
    assert _only(again, "unproven_cve")["evidence"]["nodezero_status"] == "REGRESSED"


def _verify(state: str = "done", uuids: tuple[str, ...] = ("w-1",)) -> dict[str, Any]:
    return {"op_id": "op-v", "portal_op_state": state, "one_click_verify_data": {"weakness_uuids": list(uuids)}}


async def test_only_a_completed_verification_of_the_weakness_closes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _series(status="MITIGATED", last_mitigated_op_id="op-v")
    _nodezero(monkeypatch, series=[row], ops={"op-v": _verify()})
    read = await nodezero.read_account("us||k", ALL, "i-1")
    group = nodezero.series_id(row, "i-1").split(":")[0]
    assert {name: groups[group] for name, groups in read.findings.items()} == {
        "proven_cve": [],
        "proven_weakness": [],
        "unproven_cve": [],
        "unproven_weakness": [],
    }
    assert read.observations == []


@pytest.mark.parametrize(
    "op",
    [
        _verify("ended"),
        _verify("error"),
        _verify("running"),
        _verify(uuids=("w-2",)),
        {"op_id": "op-v", "portal_op_state": "done", "one_click_verify_data": None},
        None,
    ],
)
async def test_mitigated_without_that_verification_is_said_and_closes_nothing(
    monkeypatch: pytest.MonkeyPatch, op: dict[str, Any] | None
) -> None:
    row = _series(status="MITIGATED", last_mitigated_op_id="op-v")
    _nodezero(monkeypatch, series=[row], ops={"op-v": op} if op else {})
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert read.findings == {}
    assert [o.external_id for o in read.observations] == [nodezero.series_id(row, "i-1")]
    assert "not proven" in read.observations[0].reason


async def test_no_longer_found_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _nodezero(monkeypatch, series=[_series(status="NO_LONGER_FOUND")])
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert read.findings == {} and "does not prove it fixed" in read.observations[0].reason


async def test_a_status_a_person_gave_in_nodezero_is_shown_and_decides_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status in ("RISK_ACCEPTED", "MUTE", "FIXED", "CLOSED"):
        _nodezero(monkeypatch, series=[_series(annotation_status=status)])
        fields = _only(await nodezero.read_account("us||k", ALL, "i-1"), "unproven_cve")
        assert fields["evidence"]["marked_as"] == status


def _rapid(status: str, asset: str = "10.0.0.9", cve: str = "CVE-2026-1111") -> dict[str, Any]:
    return {
        "asset_name": asset,
        "exposure_status": status,
        "is_external": True,
        "rapid_response": {"name": "Edge gateway RCE", "config": {"vuln_ids": [cve]}},
    }


async def test_a_rapid_response_asset_is_recorded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _rapid("EXPLOITABLE"),
        _rapid("POTENTIALLY_RELEVANT", "10.0.0.10"),
        _rapid("NOT_EXPLOITABLE", "10.0.0.11"),
        # The same weakness on the same asset as the series: the series already is the subject.
        _rapid("VULNERABLE", "10.0.0.5", "CVE-2021-44228"),
    ]
    _nodezero(monkeypatch, series=[_series()], rapid=rows)
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert {name: len(groups) for name, groups in read.findings.items()} == {"unproven_cve": 1, "proven_cve": 1}
    assert _only(read, "proven_cve")["label"] == "CVE-2026-1111 on 10.0.0.9"


async def test_a_credential_is_a_leak_only_once_used_and_its_secret_is_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = {"uuid": "c-1", "cred_type": "NTLM", "user_name": "CORP\\svc-sql", "ip": "10.0.0.7", "product": "SMB"}
    rows = [
        {**base, "is_validated": True, "cleartext": SECRET, "hash": SECRET},
        {**base, "user_name": "unused", "is_validated": False},
        {**base, "user_name": "given", "is_validated": True, "is_injected": True},
    ]
    calls = _nodezero(monkeypatch, series=[], credentials=rows)
    read = await nodezero.read_account("us||k", ALL, "i-1")
    fields = _only(read, "credential")
    assert fields["ref"] == "CORP\\svc-sql" and nodezero.SPECS["credential"].subject_kind == "identity"
    assert SECRET not in json.dumps(fields) and SECRET not in repr(read)
    assert not any(name in document for document, _v in calls for name in ("cleartext", "hash", "secret", "proofs"))


@pytest.mark.parametrize("fail", ["weakness_series_page", "weaknesses_page", "rapid_response_assets_page"])
async def test_a_failed_page_voids_the_read(monkeypatch: pytest.MonkeyPatch, fail: str) -> None:
    _nodezero(monkeypatch, series=[_series()], rapid=[_rapid("EXPLOITABLE")], fail=fail)
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert read.errors and not read.findings and not read.observations


async def test_a_read_past_its_bound_is_cut_and_a_full_page_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_series(port=n, last_weakness_uuid=f"w-{n}") for n in range(1, 151)]
    _nodezero(monkeypatch, series=rows)
    read = await nodezero.read_account("us||k", ALL, "i-1")
    assert len(read.findings["unproven_cve"]) == 150
    monkeypatch.setattr(nodezero, "MAX_PAGES", 1)
    assert (await nodezero.read_account("us||k", ALL, "i-1")).errors


def test_every_source_files_its_findings_under_the_machine_and_never_under_a_finding_id() -> None:
    """UX round 1, B1: a finding filed under its own id became a machine of the case."""
    for reading in readings():
        assert all(spec.asset_of is not None for spec in reading.specs.values()), reading.provider
    simulated = {"external_id": "reg-1:1", "names": ["", "web-01.lab.example", "10.0.0.1"]}
    for provider in ("picus", "attackiq"):
        for spec in simulations.specs(provider).values():
            assert spec.asset_of is not None and spec.asset_of(simulated) == "web-01.lab.example"


@pytest.mark.parametrize(
    ("over", "host", "machine"),
    [
        ({}, {"host_name": "srv-app-1"}, "srv-app-1"),
        ({}, {}, "10.0.0.5"),
        ({"ip": None, "affected_asset_name": "srv-9:8080/tcp"}, {}, "srv-9"),
        ({"ip": None, "port": None, "affected_asset_name": "shop.example.com"}, {}, "shop.example.com"),
    ],
)
def test_a_nodezero_weakness_names_its_machine_first(over: dict[str, Any], host: dict[str, Any], machine: str) -> None:
    finding = nodezero.series_finding(_series(**over), {"affected_host": host}, "i-1")
    assert nodezero.asset_of(finding) == machine


def test_a_credential_without_a_machine_names_none() -> None:
    row = {"user_name": "svc", "is_validated": True, "cred_type": "NTLM"}
    finding = nodezero.credential_finding(row, "op-1", "i-1")
    assert finding is not None and nodezero.asset_of(finding) == ""


# ── Picus ────────────────────────────────────────────────────────────────


def _threat(prevention: str, objective: str, actions: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "threat_id": 4168,
        "threat_name": "Mimikatz",
        "prevention": prevention,
        "objectives": [
            {
                "objective_id": 1,
                "prevention": objective,
                "actions": [{"action_name": n, "prevention": p} for n, p in (actions or {}).items()],
            }
        ],
    }


def _picus(
    monkeypatch: pytest.MonkeyPatch, runs: list[tuple[str, str, float, list[dict[str, Any]]]], *, fail: str = ""
) -> None:
    """*runs*: ``(id, status, score, threats)``, newest first."""

    async def _api(_method: str, path: str, _action: str, *, params: Any = None, json: Any = None) -> Any:
        if fail and fail in path:
            return None, "Error: Picus Security could not answer"
        if path == "/v1/simulations":
            return {"simulations": [{"simulation_id": 7}] if not (params or {}).get("offset") else []}, None
        if path == "/v1/simulations/7":
            history = [{"id": r[0], "status": r[1], "completed_at": 100 - i} for i, r in enumerate(runs)]
            agent = {"id": 3, "name": "WS-FIN-07"}
            return {
                "simulation_id": 7,
                "simulation_name": "Ransomware",
                "agent": agent,
                "simulation_run": history,
            }, None
        if path == "/v1/agents/3":
            return {"name": "WS-FIN-07", "id": 3, "ip": "10.2.0.7"}, None
        run = next(r for r in runs if f"/run/{r[0]}" in path)
        if path.endswith("/threats"):
            return {"threats": run[3]}, None
        return {"status": run[1], "results": {"prevention": {"security_score": run[2]}}}, None

    monkeypatch.setattr("app.integrations.providers.picus.api_client", lambda _token: _api)


def _signals(read: SourceRead, name: str) -> list[dict[str, Any]]:
    fields = [simulations.signal_fields(i) for items in read.findings.get(name, {}).values() for i in items]
    return [f for f in fields if f is not None]


ACHIEVED = _threat("unblocked", "achieved", {"Dump LSASS": "unblocked", "DPAPI module": "unblocked"})
BLOCKED = _threat("blocked", "unachieved", {"Dump LSASS": "blocked", "DPAPI module": "blocked"})


async def test_the_first_picus_run_proves_and_has_no_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    _picus(monkeypatch, [("2", "COMPLETED", 40, [ACHIEVED])])
    read = await picus.read_account("t", (), "i-1")
    (proven,) = _signals(read, "proven")
    assert proven["ref"] == "WS-FIN-07" and proven["evidence"]["assets"] == ["WS-FIN-07", "10.2.0.7"]
    assert proven["evidence"]["steps_not_prevented"] == ["Dump LSASS", "DPAPI module"]
    assert "cve_id" not in proven["evidence"] and _signals(read, "regression") == []


async def test_a_picus_attack_stopped_before_is_a_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    _picus(monkeypatch, [("2", "COMPLETED", 40, [ACHIEVED]), ("1", "COMPLETED", 90, [BLOCKED])])
    read = await picus.read_account("t", (), "i-1")
    (regressed,) = _signals(read, "regression")
    assert regressed["label"] == "Mimikatz was stopped before and no longer is on WS-FIN-07"
    assert regressed["evidence"]["steps_no_longer_prevented"] == ["Dump LSASS", "DPAPI module"]


async def test_one_more_step_getting_through_is_a_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _threat("unblocked", "achieved", {"Dump LSASS": "blocked", "DPAPI module": "unblocked"})
    _picus(monkeypatch, [("2", "COMPLETED", 88, [ACHIEVED]), ("1", "COMPLETED", 90, [before])])
    (regressed,) = _signals(await picus.read_account("t", (), "i-1"), "regression")
    assert regressed["evidence"]["steps_no_longer_prevented"] == ["Dump LSASS"]


@pytest.mark.parametrize(("score", "dropped"), [(79, True), (85, False), (95, False)])
async def test_a_score_that_dropped_is_a_regression(
    monkeypatch: pytest.MonkeyPatch, score: float, dropped: bool
) -> None:
    _picus(monkeypatch, [("2", "COMPLETED", score, [ACHIEVED]), ("1", "COMPLETED", 90, [ACHIEVED])])
    found = _signals(await picus.read_account("t", (), "i-1"), "regression")
    assert [f["evidence"]["event"] for f in found] == (["simulation_score_dropped"] if dropped else [])


async def test_a_control_that_holds_is_said_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _picus(monkeypatch, [("2", "COMPLETED", 90, [BLOCKED]), ("1", "COMPLETED", 40, [ACHIEVED])])
    read = await picus.read_account("t", (), "i-1")
    assert read.findings == {}
    assert {o.reason for o in read.observations} == {"Picus Security: Mimikatz was stopped on WS-FIN-07 in Ransomware"}
    assert {o.evidence["run"] for o in read.observations} == {"2"}


@pytest.mark.parametrize("status", ["RUNNING", "STOPPED", "NOT STARTED", "SCHEDULED", "WAITING FOR THE FIRST RUN"])
async def test_an_unfinished_picus_run_says_nothing(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    _picus(monkeypatch, [("2", status, 10, [ACHIEVED])])
    read = await picus.read_account("t", (), "i-1")
    assert not read.findings and not read.observations and not read.errors


@pytest.mark.parametrize(
    "threat", [_threat("unblocked", "unachieved"), _threat("not tested", "not tested"), _threat("", "achieved")]
)
def test_a_threat_the_run_does_not_settle_has_no_outcome(threat: dict[str, Any]) -> None:
    assert picus.outcome(threat) == ""


@pytest.mark.parametrize("fail", ["/v1/simulations", "/run/2", "/threats", "/v1/agents"])
async def test_a_failed_picus_answer_voids_the_read(monkeypatch: pytest.MonkeyPatch, fail: str) -> None:
    _picus(monkeypatch, [("2", "COMPLETED", 40, [ACHIEVED])], fail=fail)
    read = await picus.read_account("t", (), "i-1")
    assert read.errors and not read.findings


# ── AttackIQ ─────────────────────────────────────────────────────────────


def _result(outcome: str, scenario: str = "Dump LSASS", host: str = "ec2-app") -> dict[str, Any]:
    asset = {"id": f"a-{host}", "hostname": host, "ipv4_address": "172.31.39.254"}
    return {"id": "r", "outcome_name": outcome, "scenario": {"name": scenario}, "asset": asset}


def _attackiq(
    monkeypatch: pytest.MonkeyPatch, runs: dict[str, list[dict[str, Any]]], *, running: Any = False, fail: str = ""
) -> None:
    """*runs*: results per run id, newest first."""

    async def _api(_method: str, path: str, _action: str, *, params: Any = None, json_body: Any = None) -> Any:
        if fail and fail in path:
            return None, "Error: AttackIQ could not answer"
        if path == "/v1/assessments":
            return {"count": 1, "next": None, "results": [{"id": "as-1", "name": "Ransomware"}]}, None
        if path.endswith("/runs"):
            rows = [{"id": r, "created": f"2026-12-{20 - i}"} for i, r in enumerate(runs)]
            return {"count": len(rows), "next": None, "results": rows}, None
        if path.endswith("is_on_demand_running"):
            return {"message": running}, None
        return {"count": 1, "next": None, "results": runs[params["run_id"]]}, None

    monkeypatch.setattr("app.integrations.providers.attackiq.api_client", lambda _token: _api)


async def test_an_assessment_not_prevented_is_one_finding_per_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_result("Not Prevented"), _result("Not Prevented", "Credential vault"), _result("Prevented", "Beacon")]
    _attackiq(monkeypatch, {"run-2": [*rows, _result("Not Prevented", host="ec2-db")]})
    read = await attackiq.read_account("t", (), "i-1")
    found = {f["ref"]: f["evidence"] for f in _signals(read, "proven")}
    assert set(found) == {"ec2-app", "ec2-db"}
    assert found["ec2-app"]["steps_not_prevented"] == ["Dump LSASS", "Credential vault"]
    assert _signals(read, "regression") == []


async def test_an_attackiq_scenario_prevented_before_is_a_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    _attackiq(monkeypatch, {"run-2": [_result("Not Prevented")], "run-1": [_result("Prevented")]})
    (regressed,) = _signals(await attackiq.read_account("t", (), "i-1"), "regression")
    assert regressed["evidence"]["steps_no_longer_prevented"] == ["Dump LSASS"]
    assert (regressed["evidence"]["run"], regressed["evidence"]["before"]) == ("run-2", "run-1")


@pytest.mark.parametrize("other", ["Errored", "Requirements Not Met", "", "Passed", "Failed"])
async def test_an_outcome_attackiq_does_not_define_says_nothing(monkeypatch: pytest.MonkeyPatch, other: str) -> None:
    _attackiq(monkeypatch, {"run-2": [_result("Prevented"), _result(other, "Beacon")]})
    read = await attackiq.read_account("t", (), "i-1")
    assert not read.findings and not read.observations and not read.errors


async def test_every_scenario_prevented_is_said_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _attackiq(monkeypatch, {"run-2": [_result("Prevented"), _result("Prevented", "Beacon")]})
    read = await attackiq.read_account("t", (), "i-1")
    assert not read.findings and len(read.observations) == 2
    assert {o.reason for o in read.observations} == {"AttackIQ: Ransomware was stopped on ec2-app"}
    assert {o.evidence["run"] for o in read.observations} == {"run-2"}


@pytest.mark.parametrize("running", [True, None, "queued"])
async def test_an_assessment_still_running_says_nothing(monkeypatch: pytest.MonkeyPatch, running: Any) -> None:
    _attackiq(monkeypatch, {"run-2": [_result("Not Prevented")]}, running=running)
    read = await attackiq.read_account("t", (), "i-1")
    assert not read.findings and not read.errors


@pytest.mark.parametrize("fail", ["/v1/assessments", "/runs", "/v1/results"])
async def test_a_failed_attackiq_answer_voids_the_read(monkeypatch: pytest.MonkeyPatch, fail: str) -> None:
    _attackiq(monkeypatch, {"run-2": [_result("Not Prevented")]}, fail=fail)
    read = await attackiq.read_account("t", (), "i-1")
    assert read.errors and not read.findings


def test_two_integrations_never_share_a_finding() -> None:
    row = _series()
    assert nodezero.series_id(row, "i-1") != nodezero.series_id(row, "i-2")
    assert simulations.finding_id("sim", "i-1", "s", "m", "t") != simulations.finding_id("sim", "i-2", "s", "m", "t")
