# SPDX-License-Identifier: Apache-2.0

"""#4391: an OpenAEV agent gap judged on the executor OpenAEV actually uses (an EDR executor).

- ``executor_mode`` reads ``/api/executors``: an active EDR executor next to an idle ``openaev_agent``
  one means the agent is not in use; any doubt keeps the agent mode (#4216 unchanged).
- In executor mode, a host whose EDR record reported within the threshold no longer holds
  (``executor_reaches``); one that did not holds (``agent_not_in_use``) and its agent-based
  decisions are flagged in one pass, every sibling case at once, with one loop request each.
- ``get_openaev_asset`` prints each agent's executor, active flag, last seen and deployment mode.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.integrations.providers.openaev._common import (_fmt_asset,
                                                        asset_agent_facts)
from app.services import ctem_case_rescope as rescope
from tests.test_ctem_case_rescope_4181 import NOW, _Db, world
from tests.test_ctem_case_rescope_blind_spot_4216 import (_agent_record,
                                                          _agent_signal,
                                                          _gap_case, _run,
                                                          no_case_data)

__all__ = ["no_case_data", "world"]  # fixtures this module requests

LIMIT = NOW - timedelta(days=7)
MDE = {"executor_name": "Microsoft Defender", "executor_type": "openaev_microsoft_defender"}


def _executors(agent_days: int | None, mde_days: int | None = 0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if agent_days is not None:
        rows.append(
            {
                "executor_name": "OpenAEV Agent",
                "executor_type": "openaev_agent",
                "executor_updated_at": (NOW - timedelta(days=agent_days)).isoformat(),
            }
        )
    if mde_days is not None:
        rows.append({**MDE, "executor_updated_at": (NOW - timedelta(days=mde_days)).isoformat()})
    return rows


# ── the executor mode (pure) ────────────────────────────────────────────


def test_an_active_edr_executor_next_to_an_idle_agent_means_the_agent_is_not_in_use() -> None:
    mode = rescope.executor_mode(_executors(agent_days=30), limit=LIMIT)
    assert not mode.agent_in_use and mode.executors == ("Microsoft Defender",)


@pytest.mark.parametrize(
    "executors",
    [
        _executors(agent_days=1),  # the agent executor is active: the #4216 rule
        _executors(agent_days=None, mde_days=None),  # nothing active
        _executors(agent_days=30, mde_days=30),  # every executor idle
        None,  # OpenAEV not read
        {"content": []},  # not a list
    ],
)
def test_any_doubt_keeps_the_agent_mode(executors: Any) -> None:
    assert rescope.executor_mode(executors, limit=LIMIT).agent_in_use


# ── the member rule in executor mode (pure) ─────────────────────────────


def _ctx(edr: dict[str, Any], agents: dict[str, Any] | None = None) -> rescope.CoverageContext:
    mode = rescope.ExecutorMode(agent_in_use=False, executors=("Microsoft Defender",))
    return rescope.CoverageContext(sensor_seen={}, agents=agents or {}, mode=mode, edr_by_host=edr)


def _decide(signal: Any, coverage: rescope.CoverageContext) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, coverage=coverage
    )


def test_a_host_the_edr_executor_reaches_no_longer_holds_whatever_the_agent_heartbeat() -> None:
    signal = _agent_signal("laptop-1", asset_id="aev-1")
    # The OpenAEV record is weeks silent: in agent mode it would hold still_stale.
    agents = {"aev-1": _agent_record("laptop-1", hours=24 * 40, external_id="aev-1")}
    verdict = _decide(signal, _ctx({"laptop-1": NOW - timedelta(days=2)}, agents))
    assert not verdict.holds and verdict.reason == rescope.EXECUTOR_REACHES
    assert "Microsoft Defender" in verdict.evidence and "14-day threshold" in verdict.evidence


def test_a_host_the_executor_does_not_reach_holds_as_agent_not_in_use() -> None:
    signal = _agent_signal("laptop-2", asset_id="aev-2")
    assert _decide(signal, _ctx({"laptop-2": NOW - timedelta(days=30)})).reason == rescope.AGENT_NOT_IN_USE
    # No EDR record of the host at all: holds too, never a close on missing evidence.
    assert _decide(signal, _ctx({})).reason == rescope.AGENT_NOT_IN_USE


def test_the_host_is_found_through_the_openaev_record_name() -> None:
    signal = _agent_signal("aev-host-id-only", asset_id="aev-3")
    agents = {"aev-3": _agent_record("laptop-3", hours=24 * 40, external_id="aev-3")}
    assert not _decide(signal, _ctx({"laptop-3": NOW - timedelta(hours=5)}, agents)).holds


def test_a_sensor_gap_keeps_its_own_rule_in_executor_mode() -> None:
    from tests.test_ctem_case_rescope_blind_spot_4216 import _sensor_signal

    coverage = rescope.CoverageContext(
        sensor_seen={"asset:a1": NOW - timedelta(days=1)},
        agents={},
        mode=rescope.ExecutorMode(agent_in_use=False, executors=("Microsoft Defender",)),
    )
    assert _decide(_sensor_signal("sensor_silent", "asset:a1"), coverage).reason == rescope.SEEN_AGAIN


# ── the run: one pass re-scopes every sibling case ──────────────────────


@pytest.fixture
def executor_world(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    world.edr = {}
    world.flagged = []

    async def _coverage(_db: Any, _org: Any, _signals: Any) -> Any:
        return _ctx(world.edr)

    async def _flag(_db: Any, case: Any, *, executors: tuple[str, ...], now: Any) -> list[Any]:
        if case.id in {c for c, _ in world.flagged}:
            return []  # a decision already flagged is never flagged twice
        world.flagged.append((case.id, executors))
        return [SimpleNamespace(id=case.id)]

    from app.services import ctem_decision_executor

    monkeypatch.setattr(rescope, "_coverage_context", _coverage)
    monkeypatch.setattr(ctem_decision_executor, "flag_agent_decisions", _flag)
    return world


async def test_four_sibling_cases_are_rescoped_in_one_pass(executor_world: SimpleNamespace, no_case_data: None) -> None:
    executor_world.edr = {"host-1": NOW - timedelta(days=1), "host-2": NOW - timedelta(hours=3)}
    reached = [_gap_case(executor_world, [_agent_signal(f"host-{n}", asset_id=f"aev-{n}")]) for n in (1, 2)]
    silent = [_gap_case(executor_world, [_agent_signal(f"host-{n}", asset_id=f"aev-{n}")]) for n in (3, 4)]
    out = await _run(executor_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert out["closed"] == 2 and out["by_reason"] == {rescope.EXECUTOR_REACHES: 2}
    for case in reached:
        assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert out["kept_open_by_reason"] == {rescope.AGENT_NOT_IN_USE: 2}
    assert {c for c, _ in executor_world.flagged} == {c.id for c in silent}
    assert all(names == ("Microsoft Defender",) for _, names in executor_world.flagged)
    assert out["decisions_flagged_for_executor"] == 2
    names = [name for name, _d, _i in out["pending"].items]
    assert names.count("ctem_case.rescope_requested") == 2 and names.count("ctem_case.resolved") == 2
    # The next daily pass flags nothing new.
    again = await _run(executor_world, _Db(), trigger_paths=["blind_spot"], dry_run=False)
    assert again["decisions_flagged_for_executor"] == 0


async def test_a_dry_run_flags_nothing(executor_world: SimpleNamespace) -> None:
    _gap_case(executor_world, [_agent_signal("host-9", asset_id="aev-9")])
    out = await _run(executor_world, _Db(), trigger_paths=["blind_spot"])
    assert out["kept_open_by_reason"] == {rescope.AGENT_NOT_IN_USE: 1} and executor_world.flagged == []


# ── the flag on the decisions ───────────────────────────────────────────


async def test_flag_agent_decisions_notes_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from app.services import ctem_decision_executor as flagger
    from app.services import ctem_decision_retarget

    case = SimpleNamespace(id=uuid.uuid4())
    item = SimpleNamespace(correlation_key=f"ctem:coverage:{case.id}", payload={}, description="Reinstall?")

    async def _open(_db: Any, _case_id: str) -> list[Any]:
        return [item]

    monkeypatch.setattr(ctem_decision_retarget, "open_decisions", _open)
    monkeypatch.setattr(ctem_decision_retarget, "_case_id", lambda key: str(key).rsplit(":", 1)[-1])

    async def _never_refiled(_db: Any, _case: Any) -> Any:
        return None

    monkeypatch.setattr(flagger, "_refiled_at", _never_refiled)
    first = await flagger.flag_agent_decisions(None, case, executors=("Microsoft Defender",), now=NOW)
    assert first == [item] and item.payload[flagger.FLAG_KEY] is True
    assert "Microsoft Defender" in item.description and "accept the gap" in item.description
    assert await flagger.flag_agent_decisions(None, case, executors=("Microsoft Defender",), now=NOW) == []


async def test_a_card_refiled_after_the_refile_request_is_never_flagged_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of #4403: the loop's refiled card carries no flag; the next daily pass must not flag it."""
    import uuid

    from app.services import ctem_cases_store
    from app.services import ctem_decision_executor as flagger
    from app.services import ctem_decision_retarget

    case = SimpleNamespace(id=uuid.uuid4())
    asked = NOW - timedelta(days=1)
    old = SimpleNamespace(
        correlation_key=f"ctem:coverage:{case.id}",
        payload={},
        description="Reinstall?",
        created_at=asked - timedelta(days=3),
    )
    refiled = SimpleNamespace(
        correlation_key=f"ctem:coverage:{case.id}",
        payload={},
        description="Restore the sensor?",
        created_at=asked + timedelta(minutes=2),
    )
    history = [
        SimpleNamespace(kind="loop_requested", at=asked, reason=flagger.refile_reason("Microsoft Defender", 1)),
        SimpleNamespace(kind="loop_requested", at=asked + timedelta(hours=1), reason="approved re-scope"),
    ]

    async def _open(_db: Any, _case_id: str) -> list[Any]:
        return [old, refiled]

    async def _events(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: history}

    monkeypatch.setattr(ctem_decision_retarget, "open_decisions", _open)
    monkeypatch.setattr(ctem_decision_retarget, "_case_id", lambda key: str(key).rsplit(":", 1)[-1])
    monkeypatch.setattr(ctem_cases_store, "events_of", _events)
    assert flagger.newest_refile_request(history) == asked
    flagged = await flagger.flag_agent_decisions(None, case, executors=("Microsoft Defender",), now=NOW)
    assert flagged == [old] and flagger.FLAG_KEY not in refiled.payload
    assert refiled.description == "Restore the sensor?"


def test_newest_refile_request_ignores_other_loop_requests() -> None:
    from app.services import ctem_decision_executor as flagger

    assert flagger.newest_refile_request([SimpleNamespace(kind="loop_requested", at=NOW, reason="retry")]) is None
    assert flagger.newest_refile_request([]) is None


# ── the asset read prints which executor reaches the asset (criterion 7) ─


def test_the_asset_read_prints_each_agent_executor_and_the_last_seen_source() -> None:
    asset = {
        "asset_id": "a1",
        "asset_name": "laptop-1",
        "asset_last_seen_source": "Microsoft Defender",
        "asset_agents": [
            {
                "agent_executor": {"executor_id": "e1", **MDE},
                "agent_active": False,
                "agent_last_seen": "2026-12-01T10:00:00Z",
                "agent_deployment_mode": "service",
            }
        ],
    }
    out = _fmt_asset(asset)
    assert "Last seen by: Microsoft Defender" in out
    assert "executor Microsoft Defender (type openaev_microsoft_defender)" in out
    assert "inactive" in out and "last seen 2026-12-01T10:00:00Z" in out and "deployment service" in out


def test_an_asset_with_no_agent_says_so_and_a_search_row_prints_nothing() -> None:
    assert "Agents: none" in _fmt_asset({"asset_id": "a1", "asset_agents": []})
    assert "Agents" not in _fmt_asset({"asset_id": "a1"})


def test_asset_agent_facts_reads_epoch_and_bad_input() -> None:
    facts = asset_agent_facts([{"agent_executor": MDE, "agent_active": True, "agent_last_seen": 0}, "x"])
    assert facts == [
        {
            "executor_name": "Microsoft Defender",
            "executor_type": "openaev_microsoft_defender",
            "active": True,
            "last_seen": "1970-01-01T00:00:00Z",
            "deployment_mode": "",
        }
    ]
    assert asset_agent_facts(None) == []
