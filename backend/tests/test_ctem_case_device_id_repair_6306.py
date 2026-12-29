"""#6306 repair: stored device directory ids leave "not in inventory"; a case closed over an open question is noted."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.repairs import case_device_id_repair as repair

NOW = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)
# The case 4bab235d shape: an Entra device id recorded as a host next to the inventoried laptop's name.
ENTRA_ID = "3f2a9c1e-7b4d-4e8a-9c6f-1d2e3f4a5b6c"
DEFENDER_ID = "a" * 40


def test_an_opaque_device_id_and_a_held_value_leave_the_list() -> None:
    held = {"LAPT-FILI-0028"}
    kept = repair.kept_unmatched(
        [ENTRA_ID, DEFENDER_ID, "LAPT-FILI-0028", "srv-unknown-01", "srv-unknown-01", 7, " "], held.__contains__
    )
    assert kept == ["srv-unknown-01"]


def test_a_list_with_nothing_to_drop_is_kept_as_is() -> None:
    assert repair.kept_unmatched(["srv-unknown-01"], lambda _v: False) == ["srv-unknown-01"]


def test_the_weighed_member_names_are_read_from_the_close_evidence() -> None:
    evidence = (
        f"{close.EVIDENCE}: 1 not affected, 0 stale past 30 days; read 2026-12-19T10:00:00Z: "
        "lapt-fili-7618: not affected, on the fix; seen 2026-12-18; lapt-fili-0099: stale past 30 days, seen x"
    )
    assert repair.weighed_names(evidence) == ["lapt-fili-7618", "lapt-fili-0099"]
    assert repair.weighed_names("no read stamp") == []


def _asked(evidence: str, at: datetime, state: str = "open", reason: str = "OS build of the device") -> Any:
    return SimpleNamespace(kind="evidence_request", to_value=state, evidence=evidence, reason=reason, at=at)


def test_an_open_question_about_an_unweighed_host_at_the_close_is_found() -> None:
    resolved_at = NOW - timedelta(hours=1)
    evidence = f"{close.EVIDENCE}: 1 not affected; read 2026-12-20T08:30:00Z: lapt-fili-7618: not affected, on the fix"
    asked = [_asked(f"lapt-fili-0028, {ENTRA_ID}", resolved_at - timedelta(hours=2))]
    assert repair.open_question_hosts(asked, evidence, resolved_at) == ["lapt-fili-0028"]


def test_a_question_about_a_weighed_member_or_asked_after_the_close_is_not() -> None:
    resolved_at = NOW - timedelta(hours=1)
    evidence = f"{close.EVIDENCE}: 1 not affected; read 2026-12-20T08:30:00Z: lapt-fili-0028: not affected, on the fix"
    weighed = [_asked("lapt-fili-0028", resolved_at - timedelta(hours=2))]
    later = [_asked("lapt-fili-0042", resolved_at + timedelta(minutes=5))]
    assert repair.open_question_hosts(weighed, evidence, resolved_at) == []
    assert repair.open_question_hosts(later, evidence, resolved_at) == []


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalars(self) -> Any:
        return SimpleNamespace(all=lambda: self._value)


def _db(answers: list[Any]) -> Any:
    added: list[Any] = []

    async def execute(_query: Any) -> _Result:
        return _Result(answers.pop(0))

    async def flush() -> None:
        return None

    return SimpleNamespace(execute=execute, add=added.append, flush=flush, added=added)


async def test_the_stored_list_is_rewritten_with_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory import asset_store as store

    org = uuid.uuid4()
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=org,
        decision={"outcome": "case", "reconcile": {"unmatched_assets": [ENTRA_ID, "MDE-SERIAL-1"], "x": 1}},
    )
    index = SimpleNamespace(
        match=lambda v, exact_ids=False: ("serial", [object()]) if v == "MDE-SERIAL-1" else ("", [])
    )

    async def identifier_index(_db: Any, _org: Any) -> Any:
        return index

    monkeypatch.setattr(store, "identifier_index", identifier_index)
    counts, last, done = await repair.rewrite_unmatched(_db([[signal]]))
    assert counts == {"signals_read": 1, "signals_rewritten": 1, "unmatched_before": 2, "unmatched_after": 0}
    assert (last, done) == (signal.id, True)
    assert signal.decision["reconcile"] == {"unmatched_assets": [], "unmatched_assets_more": 0, "x": 1}


async def test_a_case_closed_over_an_open_question_is_noted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.ctem.core.system_actor.SYSTEM_ACTOR", "system", raising=False)
    case = SimpleNamespace(id=uuid.uuid4())
    resolved_at = NOW - timedelta(hours=1)
    state = SimpleNamespace(
        kind="state",
        to_value="resolved",
        actor="system",
        at=resolved_at,
        reason=f"{close.EVIDENCE}: 1 not affected, 0 stale past 30 days",
        evidence=f"{close.EVIDENCE}: 1 not affected; read 2026-12-20T08:30:00Z: lapt-fili-7618: not affected, on the fix",
        from_value=None,
    )
    asked = _asked(f"lapt-fili-0028 and {ENTRA_ID}", resolved_at - timedelta(hours=3))
    asked.from_value = None

    async def candidates(_db: Any, _after: Any) -> list[Any]:
        return [case]

    monkeypatch.setattr(repair, "_case_candidates", candidates)
    db = _db([[state, asked]])
    counts, last, done = await repair.note_open_questions(db, now=NOW)
    assert counts == {"cases_read": 1, "cases_noted": 1}
    assert (last, done) == (case.id, True)
    (note,) = db.added
    assert note.kind == "note" and note.from_value == repair.NOTE_MARKER
    assert "lapt-fili-0028" in note.reason and ENTRA_ID not in note.reason

    noted = SimpleNamespace(kind="note", from_value=repair.NOTE_MARKER, at=NOW)
    db = _db([[state, asked, noted]])
    counts, _last, _done = await repair.note_open_questions(db, now=NOW)
    assert counts == {"cases_read": 1, "cases_noted": 0}
