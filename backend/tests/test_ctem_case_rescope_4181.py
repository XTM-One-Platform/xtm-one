# SPDX-License-Identifier: Apache-2.0

"""#4181: re-scope open CTEM cases; a stale_asset case whose asset is seen again closes not_relevant."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run

NOW = datetime(2026, 12, 8, 8, 0, tzinfo=UTC)
ORG = uuid.uuid4()


def _record(days: int | None, sync_id: str = "") -> Any:
    seen = None if days is None else NOW - timedelta(days=days)
    return SimpleNamespace(id=uuid.uuid4(), name="srv-01", source="intune", sync_id=sync_id, last_seen_at=seen)


def _inventory_signal(record: Any, *, detail: str = "unseen", recorded_days: int = 20, label: str = "") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key=f"stale_asset:xtm_one:{detail}:{record.id}",
        evidence={
            "record_id": str(record.id),
            "detail": detail,
            "last_seen_at": (NOW - timedelta(days=recorded_days)).isoformat(),
        },
        subject_label=label or f"{record.name}: not seen by its source for 20 days (threshold 14)",
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _decide(signal: Any, *, records: dict[str, Any], stale_days: int = 14, hosts: Any = None, syncs: Any = None) -> Any:
    return rescope.decide_member(
        signal, records=records, sync_ids=set(syncs or ()), hosts=hosts or {}, now=NOW, stale_days=stale_days
    )


def test_a_record_seen_today_no_longer_holds_with_evidence() -> None:
    record = _record(0)
    verdict = _decide(_inventory_signal(record), records={str(record.id): record})
    assert not verdict.holds
    assert verdict.reason == rescope.SEEN_AGAIN
    assert "srv-01" in verdict.evidence and "14-day threshold" in verdict.evidence


def test_a_record_still_unseen_holds() -> None:
    record = _record(20)
    assert _decide(_inventory_signal(record), records={str(record.id): record}).reason == rescope.STILL_STALE


def test_a_raised_threshold_releases_the_records_under_it() -> None:
    # The issue comment: unseen 18, 25 and 40 days, threshold raised from 14 to 30.
    verdicts = []
    for days in (18, 25, 40):
        record = _record(days)
        verdicts.append(
            _decide(_inventory_signal(record, recorded_days=days), records={str(record.id): record}, stale_days=30)
        )
    assert [v.holds for v in verdicts] == [False, False, True]
    assert verdicts[0].reason == rescope.UNDER_THRESHOLD


def test_an_unreadable_record_holds_never_a_close_on_missing_evidence() -> None:
    record = _record(0)
    assert _decide(_inventory_signal(record), records={}).reason == rescope.NOT_READABLE


def test_an_orphaned_record_holds_until_its_sync_exists_again() -> None:
    record = _record(0, sync_id="s1")
    signal = _inventory_signal(record, detail="orphaned")
    assert _decide(signal, records={str(record.id): record}).holds
    assert _decide(signal, records={str(record.id): record}, syncs={"s1"}).reason == rescope.SYNC_RESTORED


def test_an_attack_surface_host_seen_again_no_longer_holds() -> None:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key="stale_asset:attack_surface:www.example.com:unseen",
        evidence={"last_seen_at": (NOW - timedelta(days=30)).isoformat()},
    )
    host = SimpleNamespace(host="www.example.com", last_seen_at=NOW - timedelta(hours=2))
    assert not _decide(signal, records={}, hosts={"www.example.com": host}).holds
    stale = SimpleNamespace(host="www.example.com", last_seen_at=NOW - timedelta(days=30))
    assert _decide(signal, records={}, hosts={"www.example.com": stale}).holds


def test_a_member_of_another_path_holds() -> None:
    signal = SimpleNamespace(id=uuid.uuid4(), trigger_path="new_vulnerability", dedupe_key="x", evidence={})
    assert _decide(signal, records={}).reason == rescope.NO_RULE


def test_the_case_closes_only_when_every_member_no_longer_holds() -> None:
    gone = rescope.Verdict(False, rescope.SEEN_AGAIN, "e")
    holds = rescope.Verdict(True, rescope.STILL_STALE)
    assert rescope.case_outcome(False, [gone, gone], 0) == (True, rescope.SEEN_AGAIN)
    assert rescope.case_outcome(False, [gone, holds], 0) == (False, rescope.OTHER_MEMBER_HOLDS)
    assert rescope.case_outcome(False, [gone], 1) == (False, rescope.OTHER_MEMBER_HOLDS)
    assert rescope.case_outcome(False, [holds], 0) == (False, rescope.STILL_STALE)
    assert rescope.case_outcome(False, [], 0) == (False, rescope.NO_RULE)


def test_a_case_with_a_validation_plan_is_never_closed() -> None:
    gone = rescope.Verdict(False, rescope.SEEN_AGAIN, "e")
    assert rescope.case_outcome(True, [gone], 0) == (False, rescope.VALIDATION_PLAN)


def test_the_rekey_frees_the_key_and_fits_the_column() -> None:
    key = "stale_asset:xtm_one:unseen:" + "a" * 190
    new = rescope._rekeyed(key, NOW)
    assert new != key and len(new) <= 200 and new.endswith(f":rescoped:{int(NOW.timestamp())}")


def test_a_kept_signal_loses_the_threshold_in_its_label() -> None:
    # #4210: the day count and the threshold moved to the evidence.
    record = _record(40)
    signal = _inventory_signal(record)
    label = rescope._refreshed_label(signal, record, NOW, 30)
    assert label == "srv-01: not seen by its source"
    signal.subject_label = label
    assert rescope._refreshed_label(signal, record, NOW, 30) is None


# ── the run, over a fake session ────────────────────────────────────────


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.rolled_back = 0
        self.flushed = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def rollback(self) -> None:
        self.rolled_back += 1

    async def flush(self) -> None:
        self.flushed += 1


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from app.services.ctem.cases import case_delete as ctem_case_delete
    from app.services.ctem.cases import close_cancel, side_finding_record
    from app.services.ctem.scoping import open_cases
    from app.services.organization import profile as org_context

    state = SimpleNamespace(cases=[], members={}, signals={}, records={}, cancelled=[], released=[], clock=_Clock())

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(version=7), SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=14))

    async def _page(
        _db: Any, *, organization_id: Any, paths: Any, states: Any, case_ids: Any, after: Any, size: int
    ) -> Any:
        rows = sorted(state.cases, key=lambda c: c.id)
        if case_ids:
            rows = [c for c in rows if c.id in case_ids]
        rest = [c for c in rows if after is None or c.id > after]
        return len(rows), rest[:size]

    async def _members(_db: Any, ids: list[uuid.UUID]) -> Any:
        state.clock.now += 1.0
        return {i: state.members.get(i, []) for i in ids}

    async def _signals(_db: Any, _ids: Any) -> Any:
        return state.signals

    async def _records(_db: Any, _org: Any, _s: Any) -> Any:
        return state.records

    async def _empty(*_a: Any, **_k: Any) -> Any:
        return {}

    async def _syncs(_db: Any) -> set[str]:
        return set()

    async def _locked(_db: Any, case_id: uuid.UUID) -> Any:
        return next(c for c in state.cases if c.id == case_id)

    async def _cancel(_db: Any, case: Any, **_kw: Any) -> Any:
        state.cancelled.append(case.id)
        return [object()], []

    async def _answer(*_a: Any, **_k: Any) -> int:
        return 0

    async def _no_gate(_db: Any, _case: Any) -> bool:
        return False

    async def _release(_db: Any, _org: Any, signals: Any, *, at: Any, why: str, lead: str = "") -> None:
        state.released.extend(s.id for s in signals)

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(rescope, "_case_page", _page)
    monkeypatch.setattr(rescope, "_open_members", _members)
    monkeypatch.setattr(rescope, "_signals", _signals)
    monkeypatch.setattr(rescope, "_records", _records)
    monkeypatch.setattr(rescope, "_hosts", _empty)
    monkeypatch.setattr(rescope, "_sync_ids", _syncs)

    async def _no_looks(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(rescope, "_looks", _no_looks)  # #7327: its reads are covered on PostgreSQL
    monkeypatch.setattr(rescope, "_release", _release)
    monkeypatch.setattr(rescope, "_gate_holds", _no_gate)

    async def _no_side_findings(*_a: Any, **_k: Any) -> list[str]:
        return []  # #4994: these cases hold no side finding (test_ctem_case_side_findings_4994 covers the guard)

    monkeypatch.setattr(side_finding_record, "record_pending_before_close", _no_side_findings)
    monkeypatch.setattr(open_cases, "locked_case", _locked)
    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    return state


def _case(
    state: SimpleNamespace, days: list[int], *, validation_plan: bool = False, state_name: str = "waiting_decision"
) -> Any:
    case = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        state=state_name,
        state_since=None,
        validation_plan=validation_plan,
        resolution_kind=None,
        vertical="cyber",
        demo=False,
        accepted_reason=None,
        accepted_until=None,
        title="Stale asset",
        organization_id=ORG,
    )
    rows = []
    for d in days:
        record = _record(d)
        signal = _inventory_signal(record)
        state.records[str(record.id)] = record
        state.signals[str(signal.id)] = signal
        rows.append(SimpleNamespace(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    state.cases.append(case)
    state.members[case.id] = rows
    return case


async def _run(state: SimpleNamespace, db: _Db, **kw: Any) -> dict[str, Any]:
    return await case_rescope_run.rescope(db, organization_id=ORG, now=NOW, clock=state.clock, **kw)  # type: ignore[arg-type]


@pytest.fixture
def no_case_data(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import pending_events

    monkeypatch.setattr(pending_events, "case_data", lambda case: {"id": str(case.id)})


async def test_dry_run_counts_two_of_three_and_writes_nothing(world: SimpleNamespace) -> None:
    seen = [_case(world, [0]), _case(world, [1])]
    _case(world, [30])
    db = _Db()
    out = await _run(world, db)
    assert out["would_close"] == 2 and out["kept_open"] == 1
    assert set(out["case_ids_closing"]) == {str(c.id) for c in seen}
    assert out["kept_open_by_reason"] == {rescope.STILL_STALE: 1}
    assert db.added == [] and db.rolled_back == 1 and not world.cancelled
    assert all(c.state == "waiting_decision" for c in world.cases)


async def test_the_real_run_resolves_two_not_relevant_and_raises_resolved(
    world: SimpleNamespace, no_case_data: None
) -> None:
    seen = [_case(world, [0]), _case(world, [1])]
    stale = _case(world, [30])
    out = await _run(world, _Db(), dry_run=False)
    assert out["closed"] == 2 and out["gates_cancelled"] == 2
    for case in seen:
        assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert stale.state == "waiting_decision"
    assert set(world.cancelled) == {c.id for c in seen}
    names = [name for name, _data, _id in out["pending"].items]
    assert names == ["ctem_case.resolved", "ctem_case.resolved"]
    assert all(not m.open for c in seen for m in world.members[c.id])


async def test_a_closed_case_and_its_released_signals_lose_the_old_count_4308(
    world: SimpleNamespace, no_case_data: None
) -> None:
    case = _case(world, [0])
    case.title = "Stale asset srv-01: not seen by its source for 20 days (threshold 14)"
    out = await _run(world, _Db(), dry_run=False)
    assert out["closed"] == 1 and case.state == "resolved"
    (signal,) = world.signals.values()
    assert signal.subject_label == "srv-01: not seen by its source"
    assert case.title == "Stale asset srv-01: not seen by its source"
    assert out["labels_refreshed"] == 2 and world.released == [signal.id]


async def test_a_case_whose_second_member_holds_stays_open(world: SimpleNamespace) -> None:
    _case(world, [0, 30])
    out = await _run(world, _Db())
    assert out["would_close"] == 0
    assert out["kept_open_by_reason"] == {rescope.OTHER_MEMBER_HOLDS: 1}


async def test_a_remediating_case_with_a_validation_plan_is_never_closed(world: SimpleNamespace) -> None:
    case = _case(world, [0], validation_plan=True, state_name="remediating")
    out = await _run(world, _Db(), dry_run=False)
    assert out["closed"] == 0 and case.state == "remediating"
    assert out["kept_open_by_reason"] == {rescope.VALIDATION_PLAN: 1}


async def test_paging_walks_every_case_with_next_cursor(world: SimpleNamespace) -> None:
    for _ in range(600):
        _case(world, [0])
    seen: list[str] = []
    cursor = None
    calls = 0
    while True:
        out = await _run(world, _Db(), cursor=cursor)
        calls += 1
        seen.extend(out["case_ids_closing"])
        cursor = out["next_cursor"]
        if cursor is None:
            break
    assert calls == 3 and len(seen) == 600 and len(set(seen)) == 600


async def test_the_deadline_defers_the_rest_and_the_cursor_resumes_there(world: SimpleNamespace) -> None:
    for _ in range(5):
        _case(world, [0])
    world.clock.now = 0.0
    out = await _run(world, _Db(), seconds=0)
    # The first case is always read; the clock moved past the zero budget.
    assert out["cases_read"] == 1 and out["deferred"] == 4 and out["next_cursor"]
    again = await _run(world, _Db(), cursor=out["next_cursor"])
    assert again["cases_read"] == 4 and again["next_cursor"] is None


async def test_an_unknown_path_or_a_closed_state_is_refused(world: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="no re-scope rule"):
        await _run(world, _Db(), trigger_paths=["new_vulnerability"])
    with pytest.raises(ValueError, match="no re-scope rule"):
        await _run(world, _Db(), trigger_paths=["new_exposure"])
    with pytest.raises(ValueError, match="not an open state"):
        await _run(world, _Db(), states=["resolved"])


def test_the_route_is_registered_for_administrators() -> None:
    from app.api.v1 import ctem_cases

    paths = {getattr(r, "path", "") for r in ctem_cases.router.routes}
    assert any(p.endswith("/rescope") for p in paths)


def test_the_agent_tool_is_offered() -> None:
    from app.services.builtin_tools import build_ctem_case_tools

    defs, _ = build_ctem_case_tools(user_id=str(uuid.uuid4()), agent_id="a")
    by_name = {d.name: d for d in defs}
    assert "rescope_ctem_cases" in by_name
