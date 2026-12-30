# SPDX-License-Identifier: Apache-2.0

"""#5625: a stale record whose device is live under another record of the same device_id is not stale."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import live_devices
from app.services.ctem.assets.live_devices import LiveRecord
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.cases import stale_signal_rescope as caseless

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
ORG = uuid.uuid4()
DEVICE = "6F1C2B4E-0D9A-4C11-9A55-0B7E3A2C9D10"


def _record(days: int, *, device: str = "", source: str = "microsoft_defender", name: str = "lt-042") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        source=source,
        sync_id="",
        last_seen_at=NOW - timedelta(days=days),
        fields={"device_id": device} if device else {},
    )


def _live(*records: Any) -> dict[str, LiveRecord]:
    out: dict[str, LiveRecord] = {}
    for r in records:
        out[live_devices.device_key(r)] = LiveRecord(id=r.id, source=r.source, last_seen_at=r.last_seen_at)
    return out


def _signal(record: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="stale_asset",
        dedupe_key=f"stale_asset:xtm_one:unseen:{record.id}",
        evidence={"record_id": str(record.id), "detail": "unseen", "last_seen_at": record.last_seen_at.isoformat()},
        subject_label=f"{record.name}: not seen by its source",
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


# ── the inventory pass ──────────────────────────────────────────────────


def test_an_unseen_record_whose_device_is_live_under_another_record_raises_nothing() -> None:
    old = _record(60, device=DEVICE, name="lt-042-old")
    new = _record(0, device=DEVICE.lower(), name="lt-042")
    found, counts = staleness.findings([old, new], [], now=NOW, stale_days=30, live=_live(new))
    assert found == []
    assert counts["superseded_by_live_record"] == 1 and counts["unseen"] == 0


def test_a_record_past_the_threshold_with_no_live_twin_is_unchanged() -> None:
    old = _record(60, device=DEVICE)
    other = _record(0, device="another-device")
    found, counts = staleness.findings([old], [], now=NOW, stale_days=30, live=_live(other))
    assert [(r.id, d) for r, d, _ in found] == [(old.id, "unseen")]
    assert counts["superseded_by_live_record"] == 0 and counts["unseen"] == 1


def test_a_twin_itself_past_the_threshold_spares_nothing() -> None:
    old = _record(60, device=DEVICE)
    stale_twin = _record(45, device=DEVICE)
    found, _ = staleness.findings([old], [], now=NOW, stale_days=30, live=_live(stale_twin))
    assert len(found) == 1


def test_a_record_is_never_its_own_twin() -> None:
    old = _record(60, device=DEVICE)
    assert live_devices.live_twin(old, _live(old), NOW - timedelta(days=90)) is None


def test_no_device_id_or_the_null_guid_names_no_device() -> None:
    assert live_devices.device_key(_record(60)) == ""
    assert live_devices.device_key(_record(60, device="00000000-0000-0000-0000-000000000000")) == ""
    assert live_devices.device_key(_record(60, device=DEVICE)) == DEVICE.lower()


def test_a_hostname_match_alone_never_spares_a_record() -> None:
    old = _record(60, name="lt-042")
    new = _record(0, name="lt-042", device=DEVICE)
    found, _ = staleness.findings([old], [], now=NOW, stale_days=30, live=_live(new))
    assert len(found) == 1


async def test_live_devices_reads_nothing_without_a_device_id() -> None:
    class _NoDb:
        async def execute(self, _statement: Any) -> Any:
            raise AssertionError("no read expected")

    assert await live_devices.live_devices(_NoDb(), ORG, [_record(60)], since=NOW) == {}  # type: ignore[arg-type]


# ── the case rule ───────────────────────────────────────────────────────


def test_the_case_member_superseded_by_a_live_record_no_longer_holds_with_the_evidence() -> None:
    old = _record(60, device=DEVICE, name="lt-042-old")
    new = _record(0, device=DEVICE, source="intune")
    verdict = rescope.decide_member(
        _signal(old), records={str(old.id): old}, sync_ids=set(), hosts={}, now=NOW, stale_days=30, live=_live(new)
    )
    assert not verdict.holds and verdict.reason == rescope.SUPERSEDED_BY_LIVE_RECORD
    assert verdict.reason in rescope.SOURCE_EVIDENCE
    for part in ("lt-042-old", "microsoft_defender", "60 days", str(new.id), "intune", new.last_seen_at.isoformat()):
        assert part in verdict.evidence
    assert rescope.proven_by_source([verdict])


def test_the_case_member_without_a_live_twin_still_holds() -> None:
    old = _record(60, device=DEVICE)
    verdict = rescope.decide_member(
        _signal(old), records={str(old.id): old}, sync_ids=set(), hosts={}, now=NOW, stale_days=30, live={}
    )
    assert verdict.holds and verdict.reason == rescope.STILL_STALE


def test_the_caseless_signal_superseded_by_a_live_record_no_longer_holds() -> None:
    old = _record(60, device=DEVICE)
    new = _record(1, device=DEVICE)
    verdict = caseless.decide_signal(
        _signal(old), records={str(old.id): old}, sync_ids=set(), hosts={}, now=NOW, stale_days=30, live=_live(new)
    )
    assert not verdict.holds and verdict.reason == rescope.SUPERSEDED_BY_LIVE_RECORD


# ── the re-scope run: the open case resolves not_relevant and its card is cancelled ──


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from app.services.ctem.cases import case_delete as ctem_case_delete
    from app.services.ctem.cases import close_cancel, side_finding_record
    from app.services.ctem.scoping import open_cases, pending_events
    from app.services.organization import profile as org_context

    state = SimpleNamespace(cases=[], members={}, signals={}, records={}, live={}, cancelled=[], gate=True)

    async def _profile(_db: Any, _org: Any) -> Any:
        return SimpleNamespace(version=3), SimpleNamespace(attack_surface=SimpleNamespace(stale_after_days=30))

    async def _page(_db: Any, **_kw: Any) -> Any:
        return len(state.cases), list(state.cases)

    async def _members(_db: Any, ids: list[uuid.UUID]) -> Any:
        return {i: state.members.get(i, []) for i in ids}

    async def _signals(_db: Any, _ids: Any) -> Any:
        return state.signals

    async def _records(_db: Any, _org: Any, _s: Any) -> Any:
        return state.records

    async def _live_devices(_db: Any, _org: Any, _records: Any, _at: Any, _days: int) -> Any:
        return state.live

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

    async def _gate(_db: Any, _case: Any) -> bool:
        return state.gate

    async def _release(*_a: Any, **_k: Any) -> None:
        return None

    async def _no_side_findings(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(org_context, "current_profile", _profile)
    monkeypatch.setattr(rescope, "_case_page", _page)
    monkeypatch.setattr(rescope, "_open_members", _members)
    monkeypatch.setattr(rescope, "_signals", _signals)
    monkeypatch.setattr(rescope, "_records", _records)
    monkeypatch.setattr(rescope, "_live_devices", _live_devices)
    monkeypatch.setattr(rescope, "_hosts", _empty)
    monkeypatch.setattr(rescope, "_sync_ids", _syncs)

    async def _no_looks(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(rescope, "_looks", _no_looks)  # #7327: its reads are covered on PostgreSQL
    monkeypatch.setattr(rescope, "_release", _release)
    monkeypatch.setattr(rescope, "_gate_holds", _gate)
    monkeypatch.setattr(side_finding_record, "record_pending_before_close", _no_side_findings)
    monkeypatch.setattr(open_cases, "locked_case", _locked)
    monkeypatch.setattr(pending_events, "case_data", lambda case: {"id": str(case.id)})
    monkeypatch.setattr(ctem_case_delete, "cancel_case_work", _cancel)
    monkeypatch.setattr(close_cancel, "answer_open_evidence_requests", _answer)
    return state


class _Db:
    def add(self, _row: Any) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _case(state: SimpleNamespace, old: Any) -> Any:
    case = SimpleNamespace(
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
        title="lt-042-old: not seen by its source",
        organization_id=ORG,
    )
    signal = _signal(old)
    state.records[str(old.id)] = old
    state.signals[str(signal.id)] = signal
    state.members[case.id] = [SimpleNamespace(case_id=case.id, source="signal", external_id=str(signal.id), open=True)]
    state.cases.append(case)
    return case


async def test_an_open_case_of_that_shape_resolves_not_relevant_through_its_held_gate(world: SimpleNamespace) -> None:
    old = _record(60, device=DEVICE, name="lt-042-old")
    new = _record(0, device=DEVICE)
    world.live = _live(new)
    case = _case(world, old)
    out = await case_rescope_run.rescope(_Db(), organization_id=ORG, now=NOW, dry_run=False)  # type: ignore[arg-type]
    assert out["closed"] == 1
    assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert world.cancelled == [case.id]


async def test_the_same_case_without_a_live_twin_stays_open(world: SimpleNamespace) -> None:
    old = _record(60, device=DEVICE)
    case = _case(world, old)
    out = await case_rescope_run.rescope(_Db(), organization_id=ORG, now=NOW, dry_run=False)  # type: ignore[arg-type]
    assert out.get("closed", 0) == 0
    assert case.state == "waiting_decision" and world.cancelled == []
