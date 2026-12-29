# SPDX-License-Identifier: Apache-2.0

"""#6854: a member its own source proves ended closes alone, in a case another member keeps open."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets.case_signal_devices import device_id_of, record_ref
from app.services.ctem.cases import case_publish, case_rescope_run
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.risks.accepted_risk_fixed import is_proof
from app.services.ctem.scoping import open_cases
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db, _inventory_signal, _record, world
from tests.test_ctem_case_rescope_blind_spot_4216 import (
    _agent_record,
    _agent_signal,
    _gap_case,
    _run,
    _sensor_signal,
    coverage_world,
)

__all__ = ["coverage_world", "world"]  # the fake sessions of #4181 and #4216, fixtures this module requests

BACK = "asset:back"
SILENT = "asset:silent"


@pytest.fixture
def two(coverage_world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A case of two devices: the sensor of one reported again, the other one is still silent."""

    async def open_members(_db: Any, ids: list[uuid.UUID]) -> Any:
        return {i: [m for m in coverage_world.members.get(i, []) if m.open] for i in ids}

    monkeypatch.setattr(rescope, "_open_members", open_members)
    coverage_world.sensor_seen = {BACK: NOW - timedelta(days=1), SILENT: NOW - timedelta(days=30)}
    coverage_world.back = _sensor_signal("sensor_silent", BACK)
    coverage_world.silent = _sensor_signal("sensor_silent", SILENT)
    coverage_world.case = _gap_case(coverage_world, [coverage_world.back, coverage_world.silent])
    return coverage_world


def _open(world: SimpleNamespace) -> set[str]:
    return {m.external_id for m in world.members[world.case.id] if m.open}


async def test_the_ended_member_closes_with_its_evidence_and_the_case_stays_open(two: SimpleNamespace) -> None:
    db = _Db()
    out = await _run(two, db, dry_run=False)
    assert _open(two) == {str(two.silent.id)} and two.released == [two.back.id]
    (event,) = db.added
    assert (event.kind, event.issue) == ("issue_closed", f"signal:{two.back.id}")
    assert event.reason == f"no longer holds: {rescope.SEEN_AGAIN}" and BACK in event.evidence
    assert two.case.state == "waiting_decision" and not two.cancelled
    assert out["members_closed"] == 1 and out["case_ids_members_closed"] == [str(two.case.id)]
    assert out["closed"] == 0 and out["kept_open_by_reason"] == {rescope.OTHER_MEMBER_HOLDS: 1}
    # A second pass writes nothing more.
    again = _Db()
    assert (await _run(two, again, dry_run=False))["members_closed"] == 0 and again.added == []


async def test_the_dry_run_announces_the_member_and_writes_nothing(two: SimpleNamespace) -> None:
    db = _Db()
    out = await _run(two, db)
    assert out["would_close_members"] == 1 and out["case_ids_members_closing"] == [str(two.case.id)]
    assert db.added == [] and db.rolled_back == 1 and len(_open(two)) == 2 and not two.released


async def test_a_member_of_another_source_keeps_the_case_open_and_the_ended_one_closes(two: SimpleNamespace) -> None:
    two.cases.clear()
    two.case = _gap_case(two, [two.back], others=1)
    out = await _run(two, _Db(), dry_run=False)
    assert out["members_closed"] == 1 and out["closed"] == 0
    (left,) = [m for m in two.members[two.case.id] if m.open]
    assert left.source == "opencti"


async def test_a_case_with_a_validation_plan_keeps_every_member(two: SimpleNamespace) -> None:
    two.case.validation_plan = True
    out = await _run(two, _Db(), dry_run=False)
    assert out["members_closed"] == 0 and len(_open(two)) == 2
    assert out["kept_open_by_reason"] == {rescope.VALIDATION_PLAN: 1}


async def test_an_offline_device_is_never_said_to_be_covered(
    two: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline = rescope.Verdict(False, rescope.SILENT_EVERYWHERE, "device asset:back: silent in every source")
    holds = rescope.Verdict(True, rescope.STILL_STALE)
    monkeypatch.setattr(rescope, "decide_member", lambda s, **_k: offline if s is two.back else holds)
    db = _Db()
    await _run(two, db, dry_run=False)
    (event,) = db.added
    assert event.reason == "no longer holds: silent_everywhere"
    # #6841: nor is it a proof of a fix, should the risk of the case be accepted later.
    assert not is_proof(event)
    assert "recovered" not in f"{event.reason} {event.evidence}"


@pytest.mark.parametrize("reason", [rescope.EXPOSURE_GONE, rescope.EXPOSURE_NOT_CURRENT, rescope.NOT_SURFACE])
def test_a_judgement_closes_no_member(reason: str) -> None:
    signals: list[Any] = [_sensor_signal("sensor_silent", BACK), _sensor_signal("sensor_silent", SILENT)]
    verdicts = [rescope.Verdict(False, reason, "judged"), rescope.Verdict(True, rescope.STILL_DRIFTING)]
    assert rescope.ended_members(rescope.OTHER_MEMBER_HOLDS, signals, verdicts) == []


async def test_an_unreadable_member_stays_open(two: SimpleNamespace) -> None:
    two.sensor_seen = {SILENT: NOW - timedelta(days=30)}
    out = await _run(two, _Db(), dry_run=False)
    assert out["members_closed"] == 0 and len(_open(two)) == 2


@pytest.mark.parametrize("since", ["closed", "resolved", "alone"])
async def test_what_changed_between_the_read_and_the_lock_is_left_alone(
    two: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    rows = {m.external_id: m for m in two.members[two.case.id]}

    async def locked(_db: Any, _case_id: Any) -> Any:
        if since == "closed":
            rows[str(two.back.id)].open = False
        elif since == "resolved":
            two.case.state = "resolved"
        else:
            # The holding member closed meanwhile: this one is the last, the next pass resolves the case whole.
            rows[str(two.silent.id)].open = False
        return two.case

    monkeypatch.setattr(open_cases, "locked_case", locked)
    db = _Db()
    out = await _run(two, db, dry_run=False)
    assert out["members_closed"] == 0 and out["case_ids_members_closed"] == []
    assert db.added == [] and not two.released
    assert rows[str(two.back.id)].open is (since != "closed")


async def test_the_rule_covers_the_stale_asset_path_within_its_sources(
    two: SimpleNamespace,
) -> None:
    """One generic rule for every path; ``record_sources`` still limits which records may close a member."""
    seen, unseen = _record(0), _record(40)
    two.records = {str(r.id): r for r in (seen, unseen)}
    two.cases.clear()
    two.case = _gap_case(two, [_inventory_signal(seen), _inventory_signal(unseen)])
    two.case.trigger_path = "stale_asset"
    out = await _run(two, _Db(), dry_run=False, record_sources=("defender",))
    assert out["members_closed"] == 0 and len(_open(two)) == 2
    out = await _run(two, _Db(), dry_run=False, record_sources=("intune",))
    assert out["members_closed"] == 1 and len(_open(two)) == 1


async def test_the_daily_totals_keep_the_members_across_a_resume(
    coverage_world: SimpleNamespace, two: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = [_agent_signal("host-1", asset_id="aev-1"), _agent_signal("host-2", asset_id="aev-2")]
    two.agents["aev-1"] = _agent_record("host-1", hours=2, external_id="aev-1")
    two.agents["aev-2"] = _agent_record("host-2", hours=96, external_id="aev-2")
    _gap_case(two, second)

    async def quiet(_pending: Any) -> int:
        return 0

    class CommitDb(_Db):
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(case_publish, "publish_pending", quiet)
    kept: list[dict[str, Any]] = []

    async def keep(position: dict[str, Any]) -> None:
        kept.append(position)

    # The members read moves the clock by one second: each call stops after its first case.
    first = await case_rescope_run.daily_blind_spot_pass(
        CommitDb(),  # type: ignore[arg-type]
        organization_id=ORG,
        now=NOW,
        clock=iter([0.0, 0.0, 9.0, 9.0]).__next__,
        deadline=5.0,
        keep=keep,
    )
    assert first["complete"] is False and first["members_closed"] == 1
    assert kept[-1]["counts"]["totals"]["members_closed"] == 1
    last = await case_rescope_run.daily_blind_spot_pass(
        CommitDb(),  # type: ignore[arg-type]
        organization_id=ORG,
        now=NOW,
        clock=two.clock,
        resume=kept[-1],
    )
    assert last["members_closed"] == 2


async def test_the_decision_of_a_released_signal_says_whether_its_case_closed() -> None:
    for lead in (rescope.CASE_CLOSED, rescope.CASE_STAYS_OPEN):
        signal = _sensor_signal("sensor_silent", BACK)
        await rescope._release(_Db(), ORG, [signal], at=NOW, why="silent_everywhere", lead=lead)  # type: ignore[arg-type]
        assert signal.decision["reason"] == f"{lead}: the member no longer holds (silent_everywhere)"
        assert signal.decision["reason_code"] == rescope.REASON_CODE and ":rescoped:" in signal.dedupe_key


def _pair() -> Any:
    signal = _sensor_signal("merge_candidate", "asset:own")
    signal.evidence |= {"own_asset_id": "own", "matched_asset_id": "other"}
    return signal


def test_a_pair_an_administrator_split_ends_and_any_other_one_holds() -> None:
    def decide(**context: Any) -> rescope.Verdict:
        coverage = rescope.CoverageContext(sensor_seen={}, agents={}, **context)
        return rescope.decide_member(
            _pair(), records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, coverage=coverage
        )

    split = decide(split_from={"asset:own": frozenset({"other"})})
    assert (split.holds, split.reason) == (False, rescope.PAIR_SPLIT)
    assert rescope.proven_by_source([split]) and "asset:other" in split.evidence
    # Split from a third asset, or not split with a match that has no active sensor any more: nothing is proven.
    for context in ({"split_from": {"asset:own": frozenset({"third"})}}, {}):
        verdict = decide(**context)
        assert (verdict.holds, verdict.reason) == (True, rescope.NOT_READABLE)


def test_only_an_inventory_pass_names_the_record_it_was_raised_on() -> None:
    record = str(uuid.uuid4())
    evidence = {"record_id": record, "source": "intune", "external_id": "i:1", "assets": ["laptop"]}
    assert record_ref("xtm_one", evidence) == f"record:{record}:intune:i:1"
    assert device_id_of("xtm_one", None, evidence) == record_ref("xtm_one", evidence)
    assert device_id_of("xtm_one", None, {**evidence, "device_id": "d-1"}) == "d-1"
    assert record_ref("defender", evidence) == "" and record_ref("xtm_one", {"record_id": "not-an-id"}) == ""
