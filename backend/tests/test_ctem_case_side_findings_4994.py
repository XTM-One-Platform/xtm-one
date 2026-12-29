"""Side findings of a CTEM case become signals before any close (#4994).

A side finding an agent met while working one case (an identity, an IP) lived only as a note, so
a close lost it. The case write now carries it structured (``side_findings``), each recorded as a
signal at once and linked from a ``side_finding`` history event; every close (person, agent, the
re-scope sweep) first records the ones not recorded yet, and one that still cannot be recorded
holds the close; a one-off pass at upgrade records the ones marked in recently closed cases' notes.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import close_cancel, side_finding_record, signal_admission, signal_record
from app.services.ctem.signals import signals

NOW = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
ORG = uuid.uuid4()
IDENTITY = {
    "subject": "j.doe@example.com",
    "subject_kind": "identity",
    "trigger_path": "credential_leak",
    "source": "entra",
    "evidence": {"summary": "sign-ins from a new country"},
}
ADDRESS = {"subject": "203.0.113.7", "subject_kind": "asset", "trigger_path": "new_exposure", "source": "shodan"}


class _Db:
    """The case history and the signals recorded, keyed like record_signal's dedupe (no database)."""

    def __init__(self, events: list[Any] | None = None, cases: list[Any] | None = None) -> None:
        self.events: list[Any] = list(events or [])
        self.cases: list[Any] = list(cases or [])

    def add(self, row: Any) -> None:
        if isinstance(row, CtemCaseEvent):
            self.events.append(row)

    async def flush(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self):  # type: ignore[no-untyped-def]
        yield self

    async def execute(self, statement: Any) -> Any:
        text_ = str(statement)
        if "FROM ctem_cases " in text_ or text_.rstrip().endswith("FROM ctem_cases"):
            rows = list(self.cases)
        elif "ctem_case_events" in text_:
            rows = sorted(self.events, key=lambda e: e.at)
        else:
            rows = []
        return SimpleNamespace(scalars=lambda: list(rows), first=lambda: None)


def _session(*args: Any, **kw: Any) -> Any:
    return _Db(*args, **kw)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """record_signal as the store does it: one row per dedupe key, a later sighting joins it."""
    rows: dict[str, Any] = {}

    async def _record(db: Any, *, signal: Any, **_kw: Any) -> tuple[Any, bool]:
        clean = signals.normalize(signal)
        key = str(clean.dedupe_key)
        if key in rows:
            return rows[key], False
        row = SimpleNamespace(id=uuid.uuid4(), input=clean)
        rows[key] = row
        return row, True

    async def _gate(_db: Any, _row: Any, *, created: bool) -> Any:
        return None

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    return rows


def _case(state: str = "analyzing") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=ORG,
        state=state,
        state_since=NOW - timedelta(days=1),
        owner_user_id=uuid.uuid4(),
        trigger_path="new_vulnerability",
        validation_plan=False,
        validations=None,
        resolution_kind=None,
    )


def _unrecorded_event(case: Any, raw: dict[str, Any], *, at: datetime = NOW - timedelta(hours=1)) -> Any:
    finding = side.parse([raw])[0]
    return side._event(case.id, "agent", finding, now=at, ref=None, why="intake refused")


# -- the carrier -----------------------------------------------------------------------------------


def test_a_side_finding_is_checked_against_the_signal_rules() -> None:
    assert side.parse([IDENTITY])[0].subject == "j.doe@example.com"
    with pytest.raises(side.SideFindingError, match="trigger_path"):
        side.parse([{**IDENTITY, "trigger_path": "nowhere"}])
    with pytest.raises(side.SideFindingError, match="relevant_threat"):
        side.parse([{**IDENTITY, "trigger_path": "relevant_threat"}])
    with pytest.raises(side.SideFindingError):
        side.parse({"subject": "x"})


async def test_a_side_finding_is_recorded_at_once_and_its_event_links_the_signal(recorded: dict[str, Any]) -> None:
    case, db = _case(), _session()
    (finding,) = side.parse([IDENTITY])
    event, why = await side_finding_record.record(db, case, finding, actor="agent", now=NOW)
    assert why is None
    (row,) = recorded.values()
    assert event.kind == side.EVENT_KIND and event.to_value == side.RECORDED
    assert event.issue == f"signal:{row.id}"
    assert row.input.subject_ref == "j.doe@example.com" and row.input.source_provider == "entra"
    assert row.input.evidence["found_on_case"] == str(case.id)


# -- the close guard --------------------------------------------------------------------------------


async def test_closing_records_one_signal_per_side_finding_and_no_duplicate(
    recorded: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_work(*_a: Any, **_k: Any) -> None:
        return None  # the case's items and timers: none here (test_ctem_case_close_cancels_items_2494)

    monkeypatch.setattr(close_cancel, "cancel_on_close", _no_work)
    case = _case()
    # The same subject twice in the history (two notes of a resumed run), and one already a signal elsewhere.
    db = _Db([_unrecorded_event(case, IDENTITY), _unrecorded_event(case, IDENTITY, at=NOW - timedelta(minutes=5))])
    record_signal: Any = signal_record.record_signal
    await record_signal(db, signal=side.signal_input(side.parse([ADDRESS])[0], case_id=None))
    db.events.append(_unrecorded_event(case, ADDRESS))
    await store.update_case(
        db,  # type: ignore[arg-type]
        case,
        actor="someone",
        actor_kind="user",
        state="resolved",
        resolution_kind="fixed",
        reason="patched",
        evidence="KB5050 installed",
        now=NOW,
    )
    assert case.state == "resolved"
    assert sorted(r.input.subject_ref for r in recorded.values()) == ["203.0.113.7", "j.doe@example.com"]
    assert side.unrecorded(await side.history_of(db, case.id)) == []  # type: ignore[arg-type]
    # A second close path (a reopen then a close) records nothing new.
    before = len(recorded)
    assert await side_finding_record.record_pending_before_close(db, case, actor="x", now=NOW) == []  # type: ignore[arg-type]
    assert len(recorded) == before


async def test_a_side_finding_that_cannot_be_recorded_holds_the_close(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case()
    db = _Db([_unrecorded_event(case, IDENTITY)])

    async def _paused(*_a: Any, **_k: Any) -> Any:
        raise signals.SignalIntakePausedError("signal intake is paused", kept=False)

    monkeypatch.setattr(signal_record, "record_signal", _paused)
    with pytest.raises(rules.CaseRuleError, match="close held"):
        await store.update_case(
            db,  # type: ignore[arg-type]
            case,
            actor="agent-1",
            actor_kind="agent",
            state="resolved",
            resolution_kind="fixed",
            reason="patched",
            evidence="KB5050 installed",
            now=NOW,
        )
    assert case.state == "analyzing"
    last = [e for e in db.events if e.kind == side.EVENT_KIND][-1]
    assert last.to_value == side.UNRECORDED and "paused" in (last.evidence or "")


async def test_a_held_close_retried_keeps_one_event_per_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daily re-scope pass retries a held close: the unrecorded event is refreshed, never duplicated."""
    case = _case()
    db = _Db([_unrecorded_event(case, IDENTITY)])

    async def _paused(*_a: Any, **_k: Any) -> Any:
        raise signals.SignalIntakePausedError("signal intake is paused", kept=False)

    monkeypatch.setattr(signal_record, "record_signal", _paused)
    for _ in range(3):
        failed = await side_finding_record.record_pending_before_close(db, case, actor="system", now=NOW)  # type: ignore[arg-type]
        assert len(failed) == 1 and "paused" in failed[0]
    (event,) = [e for e in db.events if e.kind == side.EVENT_KIND]
    assert event.to_value == side.UNRECORDED and "paused" in (event.evidence or "")


async def test_the_rescope_sweep_close_takes_the_same_guard(recorded: dict[str, Any]) -> None:
    case = _case()
    db = _Db([_unrecorded_event(case, ADDRESS)])
    assert await side_finding_record.record_pending_before_close(db, case, actor="system", now=NOW) == []  # type: ignore[arg-type]
    assert [r.input.subject_ref for r in recorded.values()] == ["203.0.113.7"]


def test_the_rescope_close_calls_the_guard_before_it_closes() -> None:
    import inspect

    from app.services.ctem.cases import case_rescope as rescope

    source = inspect.getsource(rescope)
    guard = source.index("record_pending_before_close")
    assert guard < source.index("evidence_text = ", guard)


# -- the backfill -----------------------------------------------------------------------------------


def test_the_backfill_reads_only_marked_lines() -> None:
    note = (
        "Scoping done for the VPN appliance.\n"
        "Side finding: j.doe@example.com signed in from 198.51.100.4, not this case's asset.\n"
        "Unrelated host 192.0.2.9 is out of scope."
    )
    found = {(f.subject_kind, f.subject) for f in side.marked_findings(note)}
    assert found == {("identity", "j.doe@example.com"), ("asset", "198.51.100.4")}


async def test_the_backfill_creates_the_two_signals_once(recorded: dict[str, Any]) -> None:
    case = _case(state="resolved")
    note = CtemCaseEvent(
        case_id=case.id,
        actor="agent",
        kind="note",
        at=NOW - timedelta(days=2),
        reason="Side findings: account j.doe@example.com and IP 198.51.100.4 seen during enrichment.",
    )
    db = _Db([note], cases=[case])
    planned = await side_finding_record.backfill(db, dry_run=True, now=NOW)  # type: ignore[arg-type]
    assert planned["findings_found"] == 2 and planned["recorded"] == 0 and recorded == {}
    first = await side_finding_record.backfill(db, dry_run=False, now=NOW)  # type: ignore[arg-type]
    assert first["recorded"] == 2
    assert sorted(r.input.subject_ref for r in recorded.values()) == ["198.51.100.4", "j.doe@example.com"]
    second = await side_finding_record.backfill(db, dry_run=False, now=NOW)  # type: ignore[arg-type]
    assert second["recorded"] == 0 and second["already_held"] == 2
    assert len(recorded) == 2


def test_the_backfill_runs_with_the_upgrade_repairs() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert "ctem-side-finding-backfill" in [name for name, _ in ctem_upgrade_repairs._repairs()]
