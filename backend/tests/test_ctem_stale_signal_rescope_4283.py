# SPDX-License-Identifier: Apache-2.0

"""#4283: a stale_after_days change re-evaluates the stale_asset signals that opened no case."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rules
from app.services.ctem.cases import stale_signal_rescope as caseless

NOW = datetime(2026, 12, 8, 8, 0, tzinfo=UTC)
ORG = uuid.uuid4()


def _record(days: int, *, tags: list[str] | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="srv-01",
        source="intune",
        sync_id="",
        last_seen_at=NOW - timedelta(days=days),
        fields={"tags": tags} if tags else {},
    )


def _signal(record: Any, *, state: str = "watchlist", recorded_days: int = 20) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key=f"stale_asset:xtm_one:unseen:{record.id}",
        evidence={
            "record_id": str(record.id),
            "detail": "unseen",
            "last_seen_at": (NOW - timedelta(days=recorded_days)).isoformat(),
            "stale_after_days": 14,
        },
        subject_label=f"{record.name}: not seen by its source for 20 days (threshold 14)",
        decision={"outcome": "watchlist", "reason_code": "primary_asset_below_policy"},
        state=state,
        case_id=None,
        updated_at=None,
    )


def _decide(signal: Any, records: dict[str, Any], stale_days: int) -> Any:
    return caseless.decide_signal(signal, records=records, sync_ids=set(), hosts={}, now=NOW, stale_days=stale_days)


def test_a_record_under_the_raised_threshold_no_longer_holds() -> None:
    record = _record(20)
    verdict = _decide(_signal(record), {str(record.id): record}, 30)
    assert not verdict.holds and verdict.reason == rules.UNDER_THRESHOLD
    assert "30-day threshold" in verdict.evidence


def test_a_record_still_beyond_the_threshold_holds() -> None:
    record = _record(40)
    assert _decide(_signal(record), {str(record.id): record}, 30).reason == rules.STILL_STALE


def test_a_deleted_record_no_longer_holds_a_caseless_signal() -> None:
    record = _record(20)
    verdict = _decide(_signal(record), {}, 30)
    assert not verdict.holds and verdict.reason == caseless.RECORD_GONE


def test_a_record_whose_lifecycle_ended_no_longer_holds() -> None:
    record = _record(40, tags=["Decommissioned"])
    verdict = _decide(_signal(record), {str(record.id): record}, 30)
    assert not verdict.holds and verdict.reason == caseless.LIFECYCLE_ENDED


def test_an_unreadable_host_holds_never_a_discard_on_missing_evidence() -> None:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key="stale_asset:attack_surface:www.example.com:unseen",
        evidence={},
    )
    assert _decide(signal, {}, 30).reason == rules.NOT_READABLE


def test_wanted_follows_the_case_filter() -> None:
    assert caseless.wanted([], [])
    assert caseless.wanted(["stale_asset"], [])
    assert not caseless.wanted(["surface_drift"], [])
    assert not caseless.wanted([], [uuid.uuid4()])


def test_threshold_changed_reads_the_two_versions() -> None:
    def profile(days: int | None) -> dict[str, Any]:
        return {"attack_surface": {"stale_after_days": days}}

    assert caseless.threshold_changed(profile(14), profile(30)) == (14, 30)
    assert caseless.threshold_changed(profile(30), profile(30)) is None
    assert caseless.threshold_changed(None, profile(30)) is None
    # An unset threshold is the default one.
    assert caseless.threshold_changed(profile(None), profile(14)) is None


# ── the run, over a fake session ────────────────────────────────────────


class _Db:
    def __init__(self) -> None:
        self.rolled_back = 0
        self.flushed = 0

    async def rollback(self) -> None:
        self.rolled_back += 1

    async def flush(self) -> None:
        self.flushed += 1


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from app.services.organization import profile as org_context

    state = SimpleNamespace(signals=[], records={}, stale_days=30, freed=[], locked=[], clock=_Clock())

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(version=8), SimpleNamespace(
            attack_surface=SimpleNamespace(stale_after_days=state.stale_days)
        )

    async def _page(_db: Any, *, organization_id: Any, after: Any, size: int, lock: bool) -> Any:
        state.locked.append(lock)
        rows = sorted(
            (s for s in state.signals if s.state in caseless.CASELESS_STATES and s.case_id is None),
            key=lambda s: s.id,
        )
        return [s for s in rows if after is None or s.id > after][:size]

    async def _records(_db: Any, _org: Any, _s: Any) -> Any:
        return state.records

    async def _empty(*_a: Any, **_k: Any) -> Any:
        return {}

    async def _syncs(_db: Any) -> set[str]:
        return set()

    async def _free(_db: Any, _org: Any, freed: Any) -> None:
        state.freed.append(dict(freed))

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(caseless, "_signal_page", _page)
    monkeypatch.setattr(rules, "_records", _records)
    monkeypatch.setattr(rules, "_hosts", _empty)
    monkeypatch.setattr(rules, "_sync_ids", _syncs)

    async def _no_looks(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(rules, "_looks", _no_looks)  # #7327: its reads are covered on PostgreSQL
    monkeypatch.setattr(rules, "_free_surface_keys", _free)
    return state


def _add(state: SimpleNamespace, days: int, *, sig_state: str = "watchlist") -> Any:
    record = _record(days)
    signal = _signal(record, state=sig_state)
    state.records[str(record.id)] = record
    state.signals.append(signal)
    return signal


async def _run(state: SimpleNamespace, db: _Db, **kw: Any) -> dict[str, Any]:
    return await caseless.rescope_signals(db, organization_id=ORG, now=NOW, clock=state.clock, **kw)  # type: ignore[arg-type]


async def test_dry_run_reports_one_to_withdraw_and_writes_nothing(world: SimpleNamespace) -> None:
    signal = _add(world, 20)
    db = _Db()
    out = await _run(world, db)
    assert out["would_withdraw"] == 1 and out["kept"] == 0
    assert out["signal_ids_withdrawing"] == [str(signal.id)]
    assert out["by_state"] == {"watchlist": 1} and out["stale_after_days"] == 30
    assert signal.state == "watchlist" and signal.dedupe_key.endswith(f":{signal.evidence['record_id']}")
    assert db.rolled_back == 1 and world.locked == [False]


async def test_the_real_run_discards_with_the_reason_and_rekeys(world: SimpleNamespace) -> None:
    signal = _add(world, 20, sig_state="to_validate")
    old = signal.dedupe_key
    db = _Db()
    out = await _run(world, db, dry_run=False)
    assert out["withdrawn"] == 1 and out["signal_ids_withdrawn"] == [str(signal.id)]
    assert signal.state == "discarded"
    assert signal.decision["reason_code"] == caseless.REASON_CODE == "threshold_rescoped"
    assert signal.decision["reason_params"]["stale_after_days"] == 30
    assert signal.dedupe_key == f"{old}:rescoped:{int(NOW.timestamp())}"
    assert signal.evidence["key"] == old and signal.evidence["rescoped"] == caseless.REASON_CODE
    assert db.flushed == 1 and world.locked == [True]


async def test_the_rekey_lets_a_lower_threshold_record_a_new_signal(world: SimpleNamespace) -> None:
    signal = _add(world, 20)
    await _run(world, _Db(), dry_run=False)
    # The inventory pass at 14 days finds the record again and records on the key it always writes.
    from app.services.ctem.cases.inventory_staleness import KIND, PATH, PROVIDER, findings

    record = world.records[signal.evidence["record_id"]]
    found, _counts = findings([record], [], now=NOW, stale_days=14)
    assert [detail for _r, detail, _e in found] == ["unseen"]
    key = f"{PATH}:{PROVIDER}:unseen:{record.id}"
    assert KIND and signal.dedupe_key != key
    # No stored signal holds the pass's key any more, so record_signal creates a NEW one.
    assert all(s.dedupe_key != key for s in world.signals)


async def test_a_still_stale_signal_is_kept_with_its_label_refreshed(world: SimpleNamespace) -> None:
    signal = _add(world, 40)
    out = await _run(world, _Db(), dry_run=False)
    assert out["withdrawn"] == 0 and out["kept"] == 1
    assert out["kept_by_reason"] == {rules.STILL_STALE: 1}
    assert signal.state == "watchlist"
    assert signal.subject_label == "srv-01: not seen by its source" and out["labels_refreshed"] == 1


async def test_a_withdrawn_signal_gets_the_refreshed_label_4308(world: SimpleNamespace) -> None:
    signal = _add(world, 20)
    out = await _run(world, _Db(), dry_run=False)
    assert out["withdrawn"] == 1 and signal.state == "discarded"
    assert signal.subject_label == "srv-01: not seen by its source" and out["labels_refreshed"] == 1
    assert signal.decision["reason_code"] == caseless.REASON_CODE


async def test_a_withdrawn_signal_whose_record_is_gone_keeps_its_label_4308(world: SimpleNamespace) -> None:
    signal = _add(world, 20)
    world.records.clear()
    old = signal.subject_label
    out = await _run(world, _Db(), dry_run=False)
    assert out["by_reason"] == {caseless.RECORD_GONE: 1}
    assert signal.subject_label == old and out["labels_refreshed"] == 0


async def test_the_one_shot_relabel_fixes_only_the_withdrawn_labels_4308() -> None:
    def _old(why: str, code: str = caseless.REASON_CODE) -> Any:
        return SimpleNamespace(
            id=uuid.uuid4(),
            subject_label="srv-01: not seen by its source for 20 days (threshold 14)",
            decision={"reason_code": code, "reason_params": {"why": why}},
            updated_at=None,
        )

    withdrawn, gone, released, other = (
        _old(rules.UNDER_THRESHOLD),
        _old(caseless.RECORD_GONE),
        _old("", rules.REASON_CODE),
        _old("", "primary_asset_below_policy"),
    )
    rows = [withdrawn, gone, released, other]

    class _Rows(_Db):
        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: iter(rows))

    dry = await caseless.relabel_withdrawn(_Rows(), organization_id=ORG)  # type: ignore[arg-type]
    assert dry["would_relabel"] == 2 and withdrawn.updated_at is None
    db = _Rows()
    out = await caseless.relabel_withdrawn(db, organization_id=ORG, dry_run=False)  # type: ignore[arg-type]
    assert out["relabelled"] == 2 and out["signal_ids"] == [str(withdrawn.id), str(released.id)]
    assert withdrawn.subject_label == released.subject_label == "srv-01: not seen by its source"
    assert gone.subject_label.endswith("(threshold 14)") and other.subject_label.endswith("(threshold 14)")
    assert db.flushed == 1 and not out["truncated"]


async def test_a_signal_holding_a_case_is_out_of_its_reach(world: SimpleNamespace) -> None:
    held = _add(world, 20, sig_state="case_opened")
    held.case_id = uuid.uuid4()
    out = await _run(world, _Db(), dry_run=False)
    assert out["signals_read"] == 0 and held.state == "case_opened"


async def test_an_attack_surface_key_is_freed(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key="stale_asset:attack_surface:www.example.com:unseen",
        evidence={"last_seen_at": (NOW - timedelta(days=20)).isoformat()},
        subject_label="www.example.com",
        decision=None,
        state="watchlist",
        case_id=None,
        updated_at=None,
    )
    world.signals.append(signal)

    async def _hosts(*_a: Any, **_k: Any) -> Any:
        return {"www.example.com": SimpleNamespace(host="www.example.com", last_seen_at=NOW - timedelta(days=20))}

    monkeypatch.setattr(rules, "_hosts", _hosts)
    out = await _run(world, _Db(), dry_run=False)
    assert out["withdrawn"] == 1
    assert world.freed == [{"www.example.com": ["stale_asset:attack_surface:www.example.com:unseen"]}]


async def test_the_deadline_defers_the_rest_and_the_cursor_resumes(world: SimpleNamespace) -> None:
    for _ in range(4):
        _add(world, 20)
    out = await _run(world, _Db(), seconds=0)
    assert out["signals_read"] == 1 and out["deferred"] == 3 and out["next_cursor"]
    again = await _run(world, _Db(), cursor=out["next_cursor"])
    assert again["signals_read"] == 3 and again["next_cursor"] is None


async def test_a_bad_cursor_is_refused(world: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="cursor"):
        await _run(world, _Db(), cursor="nope")


def test_the_route_answers_the_caseless_walk() -> None:
    from app.api.v1.ctem_cases import CaseRescope

    body = CaseRescope()
    assert body.include_caseless_signals is True and body.signal_cursor is None
    assert body.relabel_withdrawn is False


def test_the_save_answer_carries_the_preview_field() -> None:
    from app.api.v1.organization_profile import OrganizationContextResponse

    assert "stale_threshold_rescope" in OrganizationContextResponse.model_fields
