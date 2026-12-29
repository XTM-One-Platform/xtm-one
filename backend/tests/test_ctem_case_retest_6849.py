# SPDX-License-Identifier: Apache-2.0

"""#6849: when a case's re-test may start, what its card says, and what each platform's answer means."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.attackiq import retest as attackiq_retest
from app.integrations.providers.attackiq import signals as attackiq
from app.integrations.providers.horizon3 import _common as nodezero_client
from app.integrations.providers.horizon3 import retest as nodezero_retest
from app.integrations.providers.horizon3._common import GqlResult
from app.integrations.providers.picus import retest as picus_retest
from app.services.ctem.core.validation_contract import RetestError, RetestScope, failed_launch, platforms
from app.services.ctem.decisions.validation_leads import LAUNCH_KEY
from app.services.ctem.sources import simulations
from app.services.ctem.validation import retest
from app.services.ctem.validation.copy_simulation import CaseGate, GateItem, oldest_waiting, own_gates

SCOPE = RetestScope("every threat of the simulation Ransomware", ("srv-1", "srv-2"), {"simulation_id": "7"})
WANTED = retest.Wanted("picus", "i-1", "sim-1:1", SCOPE)


def _answered(option: str = "run", **over: Any) -> CaseGate:
    payload = {LAUNCH_KEY: {**WANTED.payload(), **over}, "answer": {"option": option}}
    return CaseGate(GateItem("d-1", "open", payload, None), None)


def _decide(gate: CaseGate | None, *, waits: bool = True, spent: bool = False) -> Any:
    return retest.decide(gate, waits, WANTED, spent)


@pytest.mark.parametrize("waits", [True, False])
def test_an_unread_gate_and_a_waiting_decision_refuse_whatever_the_level_is(waits: bool) -> None:
    assert _decide(None, waits=waits).refused == retest.UNREAD_GATE
    held = CaseGate(None, GateItem("d-9", "open", {}, None))
    assert "d-9" in _decide(held, waits=waits).refused


@pytest.mark.parametrize("other", ["do_not_run", "rescope", "sample", "approve", ""])
def test_only_the_run_option_starts_this_launch(other: str) -> None:
    said = _decide(_answered())
    assert said.launch and said.item == "d-1"
    declined = _decide(_answered(other), waits=False)
    assert not declined.launch and not declined.ask and "d-1" in declined.refused


@pytest.mark.parametrize(
    "other",
    [
        {"provider": "attackiq"},
        {"integration_id": "i-2"},
        {"finding": "sim-2:1"},
        {"assets": ["srv-1"]},
        {"assets": ["srv-1", "srv-2", "srv-3"]},
    ],
)
def test_an_answer_for_another_launch_covers_nothing(other: dict[str, Any]) -> None:
    assert _decide(_answered(**other)).ask
    assert _decide(_answered(**other), waits=False).launch


def test_an_openaev_answer_never_authorises_another_platform_nor_the_reverse() -> None:
    openaev = CaseGate(
        GateItem("d-2", "open", {"approved_inject_ids": ["x"], "answer": {"option": "approve"}}, None), None
    )
    assert _decide(openaev).ask
    row = SimpleNamespace(
        id="d-1",
        status="open",
        needs_human=False,
        owner_agent_id=None,
        payload=_answered().answered.payload,  # type: ignore[union-attr]
    )
    assert own_gates([row]) == []


def test_one_answer_covers_one_launch() -> None:
    assert _decide(_answered(), spent=True).ask


def test_a_decision_older_than_the_answered_one_still_waits() -> None:
    def _row(name: str, needs_human: bool, payload: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(id=name, status="open", needs_human=needs_human, owner_agent_id=None, payload=payload)

    rows = [_row("new", False, {"answer": {"option": "run"}}), _row("old", True, {})]
    found = oldest_waiting(rows)
    assert found is not None and found.id == "old"
    assert oldest_waiting(rows[:1]) is None


def test_the_card_names_the_machines_beyond_the_case() -> None:
    platform = platforms()["picus"]
    beyond = retest.beyond_case(SCOPE.assets, ["SRV-1.corp.example"])
    assert beyond == ["srv-2"]
    card = retest.card(platform, WANTED, "Ransomware reached its objective", beyond)
    assert "srv-1, srv-2" in card["context"] and "1 of these 2 machines is not in this case: srv-2." in card["context"]
    assert "not that the weakness is fixed" in card["context"]
    assert [o["key"] for o in card["options"]] == ["run", "do_not_run"] and card["recommendation"] == "run"


@pytest.mark.parametrize(
    ("assets", "beyond", "said"),
    [
        (("a",), ["a"], "This machine is not in this case."),
        (("a",), [], "This machine is in this case."),
        (("a", "b"), [], "All 2 machines are in this case."),
        (("a", "b"), ["a", "b"], "None of these 2 machines is in this case."),
        (("a", "b", "c"), ["b", "c"], "2 of these 3 machines are not in this case: b, c."),
    ],
)
def test_the_card_reads_right_for_one_machine_and_for_several(
    assets: tuple[str, ...], beyond: list[str], said: str
) -> None:
    wanted = retest.Wanted("picus", "i-1", "sim-1:1", RetestScope("the simulation", assets, {}))
    card = retest.card(platforms()["picus"], wanted, "it", beyond)
    assert said in card["context"]
    these = "this machine" if len(assets) == 1 else "these machines"
    assert f"attacks {these} once, now" in card["options"][0]["effect"]


def test_the_native_platform_is_declared_and_has_no_adapter() -> None:
    native = [p for p in platforms().values() if p.native]
    assert [(p.provider, p.module) for p in native] == [("openaev", "")]
    assert {k for k, p in platforms().items() if p.controls_only} == {"picus", "attackiq"}


@pytest.mark.parametrize(
    ("error", "unknown"),
    [("Error: HTTP 403 refused", False), ("Error: HTTP 408", True), ("Error: HTTP 502", True), ("timed out", True)],
)
def test_only_a_refused_request_is_known_not_to_have_started(error: str, unknown: bool) -> None:
    assert failed_launch(error).unknown is unknown


def test_a_run_goes_inconclusive_after_its_maximum_age() -> None:
    now = datetime(2026, 12, 27, tzinfo=UTC)
    assert retest.expired({"launched_at": (now - retest.MAX_AGE - timedelta(minutes=1)).isoformat()}, now)
    assert not retest.expired({"launched_at": now.isoformat()}, now)
    assert retest.expired({}, now)


# ── NodeZero ────────────────────────────────────────────────────────────

CHECK = {"weakness_uuid": "w-1", "vuln_id": "CVE-2021-44228", "asset": "srv-1", "ip": "10.0.0.5"}
DONE = {"portal_op_state": "done", "etl_completed_at": "x", "one_click_verify_data": {"weakness_uuids": ["w-1"]}}
MITIGATED = {"status": "MITIGATED", "ip": "10.0.0.5", "last_mitigated_op_id": "op-1"}


@pytest.mark.parametrize(
    ("op", "again", "series", "expected"),
    [
        ({"portal_op_state": "running"}, [], [], None),
        ({"portal_op_state": "done"}, [], [], None),
        ({"portal_op_state": "error"}, [], [], "inconclusive"),
        ({**DONE, "one_click_verify_data": {"weakness_uuids": ["w-2"]}}, [], [], "inconclusive"),
        (DONE, [{"ip": "10.0.0.5"}], [], "failed"),
        (DONE, [{"ip": "10.0.0.9"}], [MITIGATED], "passed"),
        (DONE, [], [{**MITIGATED, "last_mitigated_op_id": "op-0"}], "inconclusive"),
        (DONE, [], [{**MITIGATED, "status": "NO_LONGER_FOUND"}], "inconclusive"),
    ],
)
async def test_a_verification_proves_the_fix_only_when_nodezero_says_so(
    monkeypatch: pytest.MonkeyPatch, op: Any, again: Any, series: Any, expected: str | None
) -> None:
    async def _call(_self: Any, document: str, _variables: Any, _action: str, **_kw: Any) -> GqlResult:
        if "weakness_series_page" in document:
            return GqlResult(data={"weakness_series_page": {"weakness_series": series}})
        if "weaknesses_page" in document:
            return GqlResult(data={"weaknesses_page": {"weaknesses": again}})
        return GqlResult(data={"op": op})

    monkeypatch.setattr(nodezero_client.NodeZeroClient, "call", _call)
    found = await nodezero_retest.RETEST.result("us||k", "op-1", CHECK, finding="f", integration_id="i-1")
    assert (found.result if found else None) == expected


async def test_a_verification_with_no_answer_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _call(*_a: Any, write: bool = False, **_kw: Any) -> GqlResult:
        assert write
        return GqlResult(error="Error: timed out", unknown=True)

    monkeypatch.setattr(nodezero_client.NodeZeroClient, "call", _call)
    assert (await nodezero_retest.RETEST.launch("us||k", CHECK)).unknown


# ── the simulation platforms ────────────────────────────────────────────


def _run(outcome: str) -> simulations.TestedRun:
    return simulations.TestedRun(
        "9",
        threats={"m": {"t": simulations.Threat("t", "Ransomware", outcome)}},
        machines={"m": simulations.Machine("m", ("srv-1",))},
    )


def test_a_simulation_verdict_is_read_for_the_finding_alone() -> None:
    finding = simulations.finding_id("sim", "i-1", "7", "m", "t")
    assert simulations.verdict("i-1", "7", _run(simulations.REACHED), finding)[0] == "failed"
    assert simulations.verdict("i-1", "7", _run(simulations.HELD), finding)[0] == "passed"
    assert simulations.verdict("i-1", "7", _run(simulations.HELD), "score-x:1")[0] == "inconclusive"


@pytest.mark.parametrize(
    "test",
    [
        {},
        {"assets": [{"id": "a", "hostname": "srv-1"}], "total_asset_count": 3},
        {"assets": [{"id": "a"}], "total_asset_count": 1},
    ],
)
def test_an_attackiq_scope_that_names_fewer_machines_than_it_counts_is_refused(test: dict[str, Any]) -> None:
    with pytest.raises(RetestError):
        attackiq_retest.assets_of(test)


def test_an_attackiq_scope_names_every_machine() -> None:
    test = {"assets": [{"id": "a", "hostname": "srv-1"}, {"id": "b", "hostname": "srv-2"}], "total_asset_count": 2}
    assert attackiq_retest.assets_of(test) == ["srv-1", "srv-2"]


async def test_an_attackiq_run_still_going_has_no_result(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _running(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(attackiq.Tenant, "running", _running)
    found = await attackiq_retest.RETEST.result(
        "https://x||k", "9", {"assessment_id": "7"}, finding="f", integration_id="i-1"
    )
    assert found is None


@pytest.mark.parametrize(("status", "expected"), [("RUNNING", None), ("STOPPED", "inconclusive")])
async def test_a_picus_run_that_is_not_complete_proves_nothing(
    monkeypatch: pytest.MonkeyPatch, status: str, expected: str | None
) -> None:
    async def _simulation(*_a: Any) -> dict[str, Any]:
        return {"agent": {"id": 1, "name": "srv-1"}, "simulation_run": [{"id": 9, "status": status}]}

    monkeypatch.setattr("app.integrations.providers.picus.signals.Account.simulation", _simulation)
    found = await picus_retest.RETEST.result(
        "https://x||k", "9", {"simulation_id": "7"}, finding="f", integration_id="i-1"
    )
    assert (found.result if found else None) == expected
