# SPDX-License-Identifier: Apache-2.0

"""#4381: a re-scope close proven by its own source resolves the case through a person-held gate.

The deterministic verdicts read from the subject's source (``seen_again``, ``under_threshold``,
``sync_restored``, ``sensor_reporting``, ``agent_reporting``, ``declared_since``, ``excluded_host``,
``out_of_scope``) resolve the case ``not_relevant`` even when its gate waits for a person: the held
decision is cancelled with the evidence line. A verdict that rests on doubt or on an exposure
judgement keeps the #3802 proposal.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import ctem_case_rescope as rescope
from tests.test_ctem_case_rescope_4181 import (NOW, ORG, _case, _Db,
                                               _inventory_signal, _record,
                                               world)
from tests.test_ctem_case_rescope_blind_spot_4216 import (_agent_record,
                                                          _agent_signal, _ctx,
                                                          _gap_case)
from tests.test_ctem_case_rescope_surface_drift_4201 import (_asset, _drift,
                                                             _drift_case,
                                                             _host_signal,
                                                             _row)

__all__ = ["world"]  # the #4181 fake session, a fixture this module requests


# ── the class (pure) ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "reason",
    [
        rescope.SEEN_AGAIN,
        rescope.UNDER_THRESHOLD,
        rescope.SYNC_RESTORED,
        rescope.SENSOR_REPORTING,
        rescope.AGENT_REPORTING,
        rescope.DECLARED,
        rescope.EXCLUDED,
        rescope.OUT_OF_SCOPE,
    ],
)
def test_a_source_verdict_is_proven_by_its_source(reason: str) -> None:
    assert rescope.proven_by_source([rescope.Verdict(False, reason, "e")])


@pytest.mark.parametrize("reason", [rescope.EXPOSURE_GONE, rescope.EXPOSURE_NOT_CURRENT, rescope.NOT_SURFACE])
def test_an_exposure_judgement_is_not(reason: str) -> None:
    assert not rescope.proven_by_source([rescope.Verdict(False, reason, "e")])


def test_one_judged_member_keeps_the_whole_case_proposed() -> None:
    proven = rescope.Verdict(False, rescope.SEEN_AGAIN, "e")
    judged = rescope.Verdict(False, rescope.EXPOSURE_NOT_CURRENT, "e")
    assert rescope.proven_by_source([proven, proven])
    assert not rescope.proven_by_source([proven, judged])
    assert not rescope.proven_by_source([])
    # A member that still holds is never proof of a close.
    assert not rescope.proven_by_source([rescope.Verdict(True, rescope.SEEN_AGAIN, "e")])


# ── the run, over the #4181 fake session ────────────────────────────────


@pytest.fixture
def held_world(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    world.hosts = {}
    world.declared = [_asset("vpn.example.com")]
    world.agents = {}
    world.gated = set()
    world.proposed = []
    world.results = {}

    async def _hosts(_db: Any, _org: Any, _s: Any) -> Any:
        return world.hosts

    async def _ctx_drift(_db: Any, _org: Any, _profile: Any) -> Any:
        return _drift(*world.declared)

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx({}, world.agents)

    async def _gate(_db: Any, case: Any) -> bool:
        return case.id in world.gated

    async def _propose(_db: Any, case: Any, *, reason: str, resolution: str, now: Any) -> bool:
        world.proposed.append((case.id, reason))
        return True

    async def _cancel(_db: Any, case: Any, *, item_result: str, **_kw: Any) -> Any:
        world.cancelled.append(case.id)
        world.results[case.id] = item_result
        return [object()], []

    from app.services import ctem_case_delete, ctem_case_loop

    monkeypatch.setattr(rescope, "_hosts", _hosts)
    monkeypatch.setattr(rescope, "_drift_context", _ctx_drift)
    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    monkeypatch.setattr(rescope, "_gate_holds", _gate)
    monkeypatch.setattr(rescope, "_propose_close", _propose)
    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(ctem_case_loop, "case_data", lambda case: {"id": str(case.id)})
    return world


async def _run(state: SimpleNamespace, **kw: Any) -> dict[str, Any]:
    return await rescope.rescope(_Db(), organization_id=ORG, now=NOW, clock=state.clock, **kw)  # type: ignore[arg-type]


async def test_a_stale_asset_seen_again_resolves_through_the_held_gate(held_world: SimpleNamespace) -> None:
    case = _case(held_world, [0])
    held_world.gated.add(case.id)
    dry = await _run(held_world)
    assert dry["would_close"] == 1 and dry["would_close_through_held_gate"] == 1 and dry["would_propose_close"] == 0
    out = await _run(held_world, dry_run=False)
    assert out["closed"] == 1 and out["closed_through_held_gate"] == 1 and out["close_proposed"] == 0
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert held_world.proposed == []
    result = held_world.results[case.id]
    # The cancelled decision names the evidence: record, source, last seen and the read time.
    assert rescope.SOURCE_CLOSE_LEAD in result and rescope.SEEN_AGAIN in result
    assert "record srv-01 (source intune) last seen" in result and NOW.isoformat() in result


async def test_an_agent_reporting_again_resolves_through_the_held_gate(held_world: SimpleNamespace) -> None:
    held_world.agents["aev-1"] = _agent_record("host-1", hours=2, external_id="aev-1")
    case = _gap_case(held_world, [_agent_signal("host-1", asset_id="aev-1")])
    held_world.gated.add(case.id)
    out = await _run(held_world, trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed_through_held_gate"] == 1 and case.state == "resolved"
    assert rescope.AGENT_REPORTING in held_world.results[case.id]


async def test_the_daily_pass_resolves_a_held_agent_gap(
    held_world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ctem_case_loop

    async def _publish(_pending: Any) -> int:
        return 0

    class _CommitDb(_Db):
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(ctem_case_loop, "publish_pending", _publish)
    held_world.agents["aev-1"] = _agent_record("host-1", hours=2, external_id="aev-1")
    case = _gap_case(held_world, [_agent_signal("host-1", asset_id="aev-1")])
    held_world.gated.add(case.id)
    out = await rescope.daily_blind_spot_pass(_CommitDb(), organization_id=ORG, now=NOW, clock=held_world.clock)  # type: ignore[arg-type]
    assert out["closed"] == 1 and out["closed_through_held_gate"] == 1 and out["close_proposed"] == 0
    assert case.state == "resolved"


async def test_a_drift_host_now_declared_with_no_exposure_resolves_through_the_held_gate(
    held_world: SimpleNamespace,
) -> None:
    case = _drift_case(held_world, [_host_signal("vpn.example.com")])
    held_world.gated.add(case.id)
    out = await _run(held_world, trigger_paths=["surface_drift"], dry_run=False)
    assert out["closed_through_held_gate"] == 1 and case.state == "resolved"
    assert rescope.DECLARED in held_world.results[case.id]


async def test_declared_but_exposed_and_not_readable_stay_with_their_decision(held_world: SimpleNamespace) -> None:
    exposed_signal = _host_signal("vpn.example.com")
    exposed_signal.evidence = {"ports": [443], "last_seen_at": NOW.isoformat()}
    exposed_signal.last_seen_at = NOW
    exposed = _drift_case(held_world, [exposed_signal])
    held_world.hosts["vpn.example.com"] = _row("vpn.example.com")
    unreadable_record = _record(0)
    unreadable = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        state="waiting_decision",
        state_since=None,
        validation_plan=False,
        resolution_kind=None,
        vertical="cyber",
        demo=False,
        accepted_reason=None,
        accepted_until=None,
        title="Stale asset",
        organization_id=ORG,
    )
    signal = _inventory_signal(unreadable_record)  # its record is not in the store: not_readable
    held_world.signals[str(signal.id)] = signal
    held_world.members[unreadable.id] = [
        SimpleNamespace(case_id=unreadable.id, source="signal", external_id=str(signal.id), open=True)
    ]
    held_world.cases.append(unreadable)
    held_world.gated.update({exposed.id, unreadable.id})
    out = await _run(held_world, dry_run=False)
    assert out["closed"] == 0 and out["closed_through_held_gate"] == 0
    assert exposed.state == "waiting_decision" and unreadable.state == "waiting_decision"
    assert held_world.cancelled == []
    assert out["kept_open_by_reason"] == {rescope.DECLARED_BUT_EXPOSED: 1, rescope.NOT_READABLE: 1}


async def test_a_case_proposed_before_the_fix_resolves_on_the_first_run(held_world: SimpleNamespace) -> None:
    """The pre-fix runs left a proposed close note and the decision open; the first run after deploy resolves it."""
    case = _case(held_world, [1])
    held_world.gated.add(case.id)
    first = await _run(held_world, dry_run=False)
    assert first["closed_through_held_gate"] == 1 and case.state == "resolved"
    # A second run reads it closed: nothing to do, no second note.
    second = await _run(held_world, dry_run=False)
    assert second["closed"] == 0 and held_world.proposed == []
