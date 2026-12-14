"""The loop stages after "Case opened" follow the signal's case (#4447).

``ctem_signals.case_progress`` maps the case's status and its ``state`` history onto
the loop stages prioritize to close, so the signal loop trace stops pinning every
``case_opened`` signal at Prioritize.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services import ctem_signals as signals

OPENED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _case(state: str, *, resolution_kind: str | None = None, since: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        state=state, resolution_kind=resolution_kind, created_at=OPENED, state_since=since or OPENED + timedelta(days=5)
    )


def _moves(*targets: str) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(kind="state", to_value=target, at=OPENED + timedelta(days=index + 1))
        for index, target in enumerate(targets)
    ]


def test_an_open_case_waiting_on_a_decision_places_the_signal_at_decide() -> None:
    validation = SimpleNamespace(kind="validation", to_value="exposed", at=OPENED + timedelta(days=1, hours=1))
    progress = signals.case_progress(
        _case("waiting_decision", since=OPENED + timedelta(days=2)),
        [*_moves("analyzing", "waiting_decision"), validation],
    )
    assert (progress["stage"], progress["status"], progress["case_state"]) == ("decide", "current", "waiting_decision")
    assert progress["resolution_kind"] is None
    assert progress["reached"] == {
        "prioritize": OPENED.isoformat(),
        "validate": (OPENED + timedelta(days=1)).isoformat(),
        "decide": (OPENED + timedelta(days=2)).isoformat(),
    }


def test_a_case_resolved_by_a_fix_passes_close_with_its_resolution() -> None:
    closed_at = OPENED + timedelta(days=4)
    progress = signals.case_progress(
        _case("resolved", resolution_kind="fixed", since=closed_at),
        _moves("analyzing", "waiting_decision", "remediating", "resolved"),
    )
    assert (progress["stage"], progress["status"], progress["resolution_kind"]) == ("close", "passed", "fixed")
    assert progress["reached"]["close"] == closed_at.isoformat()
    assert "retest" not in progress["reached"]


def test_a_case_closed_at_source_passes_close_and_says_so() -> None:
    progress = signals.case_progress(_case("resolved", resolution_kind="closed_at_source"), _moves("resolved"))
    assert (progress["stage"], progress["status"], progress["resolution_kind"]) == (
        "close",
        "passed",
        "closed_at_source",
    )


def test_a_case_closed_without_remediation_is_a_stop_with_its_reason() -> None:
    accepted = signals.case_progress(_case("accepted_risk"), _moves("waiting_decision", "accepted_risk"))
    not_relevant = signals.case_progress(_case("resolved", resolution_kind="not_relevant"), _moves("resolved"))
    assert (accepted["stage"], accepted["status"], accepted["resolution_kind"]) == ("close", "stopped", "accepted_risk")
    assert (not_relevant["status"], not_relevant["resolution_kind"]) == ("stopped", "not_relevant")


def test_a_new_case_waits_at_prioritize_and_a_remediating_case_at_mobilize() -> None:
    assert signals.case_progress(_case("new", since=OPENED), [])["stage"] == "prioritize"
    remediating = signals.case_progress(_case("remediating"), _moves("remediating"))
    assert (remediating["stage"], remediating["case_state"]) == ("mobilize", "remediating")


def test_validate_with_no_validation_recorded_is_skipped_never_passed_5355() -> None:
    """#5355: a case past Validate with no validation result never reads "Validate: Passed"."""
    progress = signals.case_progress(
        _case("waiting_decision", since=OPENED + timedelta(days=2)), _moves("analyzing", "waiting_decision")
    )
    assert progress["stage"] == "decide"
    assert "validate" not in progress["reached"]
    # A case waiting at Validate keeps its time there: the stage is current, not passed.
    waiting = signals.case_progress(_case("analyzing"), _moves("analyzing"))
    assert waiting["stage"] == "validate" and "validate" in waiting["reached"]


def test_other_history_events_never_move_a_stage() -> None:
    events = [SimpleNamespace(kind="gate", to_value="resolved", at=OPENED + timedelta(days=1))]
    assert signals.case_progress(_case("analyzing"), events)["reached"].keys() == {"prioritize", "validate"}
