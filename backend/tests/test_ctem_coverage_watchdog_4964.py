# SPDX-License-Identifier: Apache-2.0

"""#4964: no validation launch card without an OpenAEV scenario on the case, and a coverage with no scenario is
reported once (one case note, one blind-spot finding); a launch card filed before the scenario is withdrawn."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_coverage_watchdog as watchdog
from app.services import ctem_validation_scenario as scenario_mod

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_COVERAGE = "security-coverage--8a2f7c1e-3b4d-4e5f-9a6b-7c8d9e0f1a2b"
_GROUPING = "4b1c2d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e"
_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"

_LAUNCH: dict[str, Any] = {
    "question": "Launch the validation of the threat?",
    "context": "Nothing is built yet; the threat package is ready.",
    "options": [
        {"key": "A", "label": "Launch on a sample", "effect": "Runs on a sample of the in-scope endpoints."},
        {"key": "B", "label": "Launch on the default scope", "effect": "Runs on every in-scope endpoint."},
        {"key": "C", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


def _event(kind: str, at: datetime, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(
        kind=kind,
        at=at,
        from_value=fields.get("from_value"),
        to_value=fields.get("to_value"),
        reason=fields.get("reason"),
        evidence=fields.get("evidence"),
    )


def _package(at: datetime = _NOW - timedelta(hours=2), coverage: str | None = _COVERAGE) -> SimpleNamespace:
    return _event(
        "threat_package",
        at,
        from_value=coverage,
        to_value=_GROUPING,
        reason="Desktop client exploitation",
        evidence=f"https://cti.example.com/dashboard/analyses/groupings/{_GROUPING}",
    )


def _scenario(at: datetime = _NOW - timedelta(hours=1)) -> SimpleNamespace:
    return _event(
        "scenario",
        at,
        from_value="2/2",
        to_value=_SCENARIO_ID,
        reason="Desktop client exploitation",
        evidence=f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
    )


def _no_launch(ask: dict[str, Any]) -> None:
    for option in ask["options"]:
        assert not str(option["label"]).lower().startswith(("launch", "run", "play", "start")), option


# --- Acceptance 1: a validation ask on a case with package + coverage and no scenario is rewritten -------------


def test_missing_scenario_reads_the_package_with_a_coverage_and_no_scenario() -> None:
    found = watchdog.missing_scenario([_package()])
    assert found is not None and found["coverage_id"] == _COVERAGE
    assert watchdog.missing_scenario([_package(), _scenario()]) is None
    assert watchdog.missing_scenario([_package(coverage=None)]) is None
    assert watchdog.missing_scenario([]) is None


def test_a_launch_card_without_a_scenario_is_rewritten_to_scenario_missing() -> None:
    package = watchdog.missing_scenario([_package()])
    assert package is not None
    out = watchdog.scenario_missing_ask(_LAUNCH, package)
    assert out["question"] == watchdog.MISSING_QUESTION
    assert str(out["context"]).startswith(watchdog.MISSING_LEAD)
    # The agent's own context is kept after the platform line.
    assert "Nothing is built yet" in str(out["context"])
    assert [o["label"] for o in out["options"]] == ["Retry the coverage", "Validate manually", "Reject and clean up"]
    assert out["recommendation"] == "A"
    _no_launch(out)
    # Idempotent: a second write of the same card is the same card.
    assert watchdog.scenario_missing_ask(out, package) == out


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


def _case(**fields: Any) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None, **fields)


async def _gate_ask(monkeypatch: pytest.MonkeyPatch, events: list[Any], payload: object = None) -> Any:
    from app.services import ctem_cases_store as store

    case = _case()

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: events}

    monkeypatch.setattr(store, "events_of", _events_of)
    db: Any = _Db(case)
    return await scenario_mod.complete_gate_ask(db, f"ctem:validation:{case.id}", _LAUNCH, payload=payload)


async def test_the_gate_write_never_files_a_launch_card_without_a_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate_ask(monkeypatch, [_package()])
    assert str(out["context"]).startswith(watchdog.MISSING_LEAD)
    _no_launch(out)
    # The threat package stays linked.
    assert any("/groupings/" in link["url"] for link in out["links"])


# --- Acceptance 2: the same case with a recorded scenario keeps the existing card, scenario link first ----------


async def test_a_recorded_scenario_keeps_the_card_with_the_scenario_link_first(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _gate_ask(monkeypatch, [_package(), _scenario()])
    assert out["question"] == _LAUNCH["question"]
    assert out["options"] == _LAUNCH["options"]
    assert out["links"][0]["url"].endswith(f"/scenarios/{_SCENARIO_ID}")


async def test_an_atomic_retest_keeps_its_card_without_a_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {scenario_mod.ATOMIC_SCOPE_KEY: scenario_mod.ATOMIC_SCOPE}
    out = await _gate_ask(monkeypatch, [_package()], payload=payload)
    assert out["question"] == _LAUNCH["question"]
    assert out["options"] == _LAUNCH["options"]


# --- Acceptance 3: a coverage older than N minutes with no scenario: exactly one note, one finding --------------


def test_the_watchdog_waits_for_the_delay_and_reports_once() -> None:
    delay = timedelta(minutes=30)
    young = [_package(at=_NOW - timedelta(minutes=10))]
    assert watchdog.watchdog_due(young, _NOW, delay) is None
    old = [_package()]
    package = watchdog.watchdog_due(old, _NOW, delay)
    assert package is not None
    noted = [*old, _event("note", _NOW, reason=watchdog.note_text(package, 30))]
    assert watchdog.watchdog_due(noted, _NOW + timedelta(hours=1), delay) is None
    assert watchdog.watchdog_due([*old, _scenario()], _NOW, delay) is None
    assert watchdog.watchdog_due(old, _NOW, timedelta(0)) is None


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


async def test_check_case_writes_one_note_and_one_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_signals

    recorded: list[Any] = []

    async def _record(_db: Any, **kwargs: Any) -> tuple[Any, bool]:
        recorded.append(kwargs)
        return SimpleNamespace(case_id=None, state="new"), True

    async def _no_gates(_db: Any, _case_id: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ctem_signals, "record_signal", _record)
    monkeypatch.setattr(watchdog, "_open_gates", _no_gates)
    db = _Session()
    case = _case(organization_id=uuid.uuid4())
    events = [_package()]
    counts = await watchdog.check_case(db, case, events, now=_NOW, minutes=30)
    assert counts == {"reported": 1, "withdrawn": 0}
    notes = [row for row in db.added if row.kind == "note"]
    assert len(notes) == 1 and notes[0].reason.startswith(watchdog.NOTE_MARK)
    assert len(recorded) == 1
    signal = recorded[0]["signal"]
    assert signal.trigger_path == "blind_spot"
    assert signal.dedupe_key == watchdog.dedupe_key(_COVERAGE)
    assert signal.evidence["case_id"] == str(case.id)
    # The next pass, the note on the case: nothing more.
    again = await watchdog.check_case(db, case, [*events, *notes], now=_NOW + timedelta(hours=1), minutes=30)
    assert again == {"reported": 0, "withdrawn": 0}
    assert len(recorded) == 1


# --- Acceptance 4: a fallback scenario built by the loop is recorded on the case and linked to the coverage ------


def test_a_fallback_scenario_recorded_on_the_case_ends_the_missing_state() -> None:
    db: Any = _Session()
    case = _case()
    scenario_mod.record_scenario(
        db,
        case,
        {
            "scenario_id": _SCENARIO_ID,
            "name": "Desktop client exploitation",
            "url": f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}",
            "techniques_total": 2,
            "techniques_playable": 2,
        },
        actor="agent",
        now=_NOW,
    )
    recorded = db.added[0]
    assert recorded.kind == scenario_mod.SCENARIO_KIND
    events = [_package(), recorded]
    assert watchdog.missing_scenario(events) is None
    recorded_scenario = scenario_mod.scenario_of(events)
    assert recorded_scenario is not None and str(recorded_scenario["url"]).endswith(_SCENARIO_ID)


def test_the_orchestrator_persona_records_a_fallback_scenario_before_the_gate() -> None:
    from pathlib import Path

    from app.agents import builtin_agents as ba

    persona = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    text = persona.read_text(encoding="utf-8")
    assert "(#4964)" in text
    # #5073: the fallback is OpenAEV's own build from the coverage, never a hand-built scenario no tool links.
    assert "`manage_opencti_security_coverage` `request_build`" in text
    assert "build it from that coverage" not in text


# --- Acceptance 5: a waiting launch card on a case with no scenario is withdrawn; the loop files it again --------


async def test_a_waiting_launch_card_is_withdrawn_and_the_loop_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_case_loop as loop
    from app.services import ctem_mobilize_premise as premise

    launch = SimpleNamespace(id=uuid.uuid4(), ask=dict(_LAUNCH), payload={}, status="open", needs_human=True)
    missing = SimpleNamespace(
        id=uuid.uuid4(),
        ask=watchdog.scenario_missing_ask(_LAUNCH, {"coverage_id": _COVERAGE, "name": "x"}),
        payload={},
        status="open",
        needs_human=True,
    )
    cancelled: list[Any] = []
    asked: list[Any] = []

    async def _gates(_db: Any, _case_id: Any) -> list[Any]:
        return [launch, missing]

    async def _cancel(_db: Any, item_id: Any, _reason: str) -> None:
        cancelled.append(item_id)

    def _request(*_a: Any, **kwargs: Any) -> bool:
        asked.append(kwargs)
        return True

    monkeypatch.setattr(watchdog, "_open_gates", _gates)
    monkeypatch.setattr(premise, "_cancel_decision_rows", _cancel)
    monkeypatch.setattr(loop, "request_loop", _request)
    case = _case()
    count = await watchdog.withdraw_stale_gates(_Session(), case, [_package()], now=_NOW)
    assert count == 1
    assert launch.status == "cancelled" and launch.needs_human is False
    assert launch.result == watchdog.WITHDRAWN_RESULT
    assert missing.status == "open"
    assert cancelled == [launch.id]
    assert len(asked) == 1
    # Once the scenario is recorded nothing is withdrawn: the card filed then carries its link.
    launch.status = "open"
    assert await watchdog.withdraw_stale_gates(_Session(), case, [_package(), _scenario()], now=_NOW) == 0


# --- #5055: the withdrawal raises ctem_case.rescope_requested, so the loop runs again on the case ---------------


def _loop_case() -> SimpleNamespace:
    return _case(vertical="threat", state="waiting_decision", trigger_path="threat_intel", organization_id=uuid.uuid4())


def _patch_gates(monkeypatch: pytest.MonkeyPatch, gates: list[Any]) -> None:
    from app.services import ctem_mobilize_premise as premise

    async def _gates(_db: Any, _case_id: Any) -> list[Any]:
        return [gate for gate in gates if gate.status == "open"]

    async def _cancel(_db: Any, _item_id: Any, _reason: str) -> None:
        return None

    monkeypatch.setattr(watchdog, "_open_gates", _gates)
    monkeypatch.setattr(premise, "_cancel_decision_rows", _cancel)


def _launch_gate() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), ask=dict(_LAUNCH), payload={}, status="open", needs_human=True)


async def test_a_withdrawal_queues_one_rescope_event_and_a_second_pass_within_10_minutes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ctem_case_loop as loop

    _patch_gates(monkeypatch, [_launch_gate()])
    case = _loop_case()
    db = _Session()
    pending = loop.PendingEvents()
    assert await watchdog.withdraw_stale_gates(db, case, [_package()], now=_NOW, pending=pending) == 1
    rows = [row for row in db.added if row.kind == loop.LOOP_REQUESTED]
    assert len(rows) == 1 and rows[0].reason == watchdog.WITHDRAWN_RESULT and rows[0].actor == "system"
    assert [name for name, _data, _eid in pending.items] == [loop.CASE_RESCOPE_REQUESTED]
    assert pending.items[0][1]["requested_by"] == "system"
    assert pending.items[0][1]["case_id"] == str(case.id)
    # Another waiting launch card 5 minutes later: withdrawn, but the 10-minute window raises nothing more.
    _patch_gates(monkeypatch, [_launch_gate()])
    again = loop.PendingEvents()
    history = [_package(), *rows]
    later = _NOW + timedelta(minutes=5)
    assert await watchdog.withdraw_stale_gates(_Session(), case, history, now=later, pending=again) == 1
    assert again.items == []


class _PassSession:
    def __init__(self, case: Any, log: list[str]) -> None:
        self.case = case
        self.log = log

    async def __aenter__(self) -> _PassSession:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def execute(self, _stmt: Any) -> Any:
        case = self.case
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [case]))

    def begin_nested(self) -> _PassSession:
        return self

    def add(self, _row: Any) -> None:
        return None

    async def commit(self) -> None:
        self.log.append("commit")


async def test_check_raises_the_queued_events_after_the_case_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from app.core import database
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases_store as store

    log: list[str] = []
    case = _loop_case()
    _patch_gates(monkeypatch, [_launch_gate()])

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: [_package(), _event("note", _NOW, reason=f"{watchdog.NOTE_MARK} ({_COVERAGE}) noted")]}

    async def _publish(events: Any) -> int:
        log.append("publish:" + ",".join(name for name, _d, _e in events.items))
        return len(events.items)

    monkeypatch.setattr(database, "async_session", lambda: _PassSession(case, log))
    monkeypatch.setattr(store, "events_of", _events_of)
    monkeypatch.setattr(loop, "publish_pending", _publish)
    counts = await watchdog.check(time.monotonic() + 60, now=_NOW)
    assert counts["withdrawn"] == 1 and counts["published"] == 1 and counts["errors"] == 0
    assert log == ["commit", f"publish:{loop.CASE_RESCOPE_REQUESTED}"]


async def test_a_withdrawn_case_never_waits_with_no_open_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chain: the card is withdrawn, the loop is asked by event, and the gate it files again is a
    "Scenario missing" card while no scenario is recorded, or the card with the scenario link once it is."""
    from app.services import ctem_case_loop as loop

    launch = _launch_gate()
    _patch_gates(monkeypatch, [launch])
    case = _loop_case()
    pending = loop.PendingEvents()
    await watchdog.withdraw_stale_gates(_Session(), case, [_package()], now=_NOW, pending=pending)
    assert launch.status == "cancelled"
    # The Loop Orchestrator listens on this event: it runs on the case instead of leaving it idle.
    assert any(name == loop.CASE_RESCOPE_REQUESTED for name, _d, _e in pending.items)
    # The gate the run files again: never a launch card without a scenario, a "Scenario missing" card instead.
    refiled = await _gate_ask(monkeypatch, [_package()])
    assert str(refiled["context"]).startswith(watchdog.MISSING_LEAD)
    # With the fallback scenario recorded by that run, the card carries its link.
    linked = await _gate_ask(monkeypatch, [_package(), _scenario()])
    assert linked["links"][0]["url"].endswith(f"/scenarios/{_SCENARIO_ID}")


def test_a_case_stranded_by_a_withdrawal_before_5055_is_found() -> None:
    asked = _event("loop_requested", _NOW, reason=watchdog.WITHDRAWN_RESULT)
    note = _event("note", _NOW, reason=f"{watchdog.NOTE_MARK} ({_COVERAGE}) after 30 minutes")
    assert watchdog.stranded_by_withdrawal([_package(), note, asked]) is True
    # A row written later (a loop step, a new ask) means the case moved on.
    step = _event("state_changed", _NOW + timedelta(minutes=3))
    assert watchdog.stranded_by_withdrawal([_package(), asked, step]) is False
    other = _event("loop_requested", _NOW, reason="approved re-scope")
    assert watchdog.stranded_by_withdrawal([_package(), other]) is False
    assert watchdog.stranded_by_withdrawal([_package()]) is False


class _ReaskSession(_Session):
    def __init__(self, cases: list[Any]) -> None:
        super().__init__()
        self.cases = cases

    async def execute(self, _stmt: Any) -> Any:
        cases = self.cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))


async def test_the_upgrade_repair_asks_a_stranded_case_again_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_cases_store as store

    stranded, moved_on = _loop_case(), _loop_case()
    asked_at = _NOW - timedelta(hours=1)
    history: dict[Any, list[Any]] = {
        stranded.id: [_package(), _event("loop_requested", asked_at, reason=watchdog.WITHDRAWN_RESULT)],
        moved_on.id: [
            _package(),
            _event("loop_requested", asked_at, reason=watchdog.WITHDRAWN_RESULT),
            _event("state_changed", asked_at + timedelta(minutes=2)),
        ],
    }

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {key: history[key] for key in ids}

    monkeypatch.setattr(store, "events_of", _events_of)
    db = _ReaskSession([stranded, moved_on])
    asked, pending = await watchdog.reask_stranded(db, now=_NOW)
    assert asked == 1
    assert [data["case_id"] for _n, data, _e in pending.items] == [str(stranded.id)]
    assert pending.items[0][1]["requested_by"] == "system"
    # Idempotent: the new ask is written after the withdrawal's, so a second pass asks nothing.
    history[stranded.id] = [*history[stranded.id], *db.added]
    again, more = await watchdog.reask_stranded(_ReaskSession([stranded, moved_on]), now=_NOW + timedelta(hours=1))
    assert again == 0 and more.items == []


def test_the_delay_is_a_setting_with_a_30_minute_default() -> None:
    from app.core.config import Settings

    assert Settings.model_fields["ctem_coverage_scenario_watchdog_minutes"].default == 30
