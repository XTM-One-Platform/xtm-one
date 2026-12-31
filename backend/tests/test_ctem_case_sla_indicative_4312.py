"""The case SLA is indicative, never a decision trigger (#4312).

- While the newest scoping verdict is ``unproven`` the SLA is provisional: no
  breach, no ``ctem_case.sla_breached``; a breach already raised is cleared.
- ``proven not affected`` clears a breach; ``proven affected`` lets the SLA run.
- A remediation decision a person cancelled or answered holds until the case's
  facts change (a validation result, a signal or member, a retarget, a reopen):
  ``held_decision`` says so, and the stall sweep treats the case as waiting.
- The listener prompt and the orchestrator persona no longer raise the priority
  nor file a decision on ``ctem_case.sla_breached``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_severity, risk_facts, scoping_verdicts
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Close the exposure of admin.example.com",
        remediation_kind="close_exposure",
        keys=["close_exposure:asset/admin.example.com"],
        pinned_issues=[],
        state="analyzing",
        state_since=NOW - timedelta(days=3),
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P1",
        sla_due_at=NOW - timedelta(hours=2),
        sla_breached_at=None,
        sla_provisional=False,
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
    )
    base.update(kw)
    return CtemCase(**base)


def _event(kind: str, at: datetime, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=uuid.uuid4(), actor="system", kind=kind, at=at, **kw)


# --- Scoping verdict ---------------------------------------------------------


@pytest.mark.parametrize(
    ("note", "verdict"),
    [
        ("Verdict scoping: unproven. Evidence: a passive sighting only.", "unproven"),
        ("`Verdict scoping: proven affected` port 443 answered", "proven affected"),
        ("verdict SCOPING: Proven Not Affected; the host is gone", "proven not affected"),
        ("Verdict validation: unproven", None),
        ("a plain note", None),
        ("", None),
    ],
)
def test_the_scoping_verdict_is_read_from_the_note(note: str, verdict: str | None) -> None:
    assert scoping_verdicts.scoping_verdict(note) == verdict


def test_an_unproven_case_past_due_raises_no_breach() -> None:
    case = _case()
    assert case_severity.breached(case, NOW)
    assert scoping_verdicts.apply_scoping_verdict(case, "unproven") is True
    assert case.sla_provisional is True
    assert not case_severity.breached(case, NOW)
    # The due date itself is kept: the page shows it as an indicative date.
    assert case.sla_due_at == NOW - timedelta(hours=2)


def test_a_rescope_to_unproven_or_not_affected_clears_the_breach() -> None:
    for verdict in ("unproven", "proven not affected"):
        case = _case(sla_breached_at=NOW - timedelta(hours=1))
        assert scoping_verdicts.apply_scoping_verdict(case, verdict) is True
        assert case.sla_breached_at is None


def test_proven_affected_lets_the_sla_run_again() -> None:
    case = _case(sla_provisional=True)
    assert not case_severity.breached(case, NOW)
    assert scoping_verdicts.apply_scoping_verdict(case, "proven affected") is True
    assert case.sla_provisional is False
    assert case_severity.breached(case, NOW)
    # Nothing to change on a second identical verdict; no verdict changes nothing.
    assert scoping_verdicts.apply_scoping_verdict(case, "proven affected") is False
    assert scoping_verdicts.apply_scoping_verdict(case, None) is False


def test_the_sla_sweep_reads_only_cases_whose_sla_is_not_provisional() -> None:
    import inspect

    source = inspect.getsource(case_sweep.sweep)
    assert "CtemCase.sla_provisional.is_(False)" in source


# --- A person's cancel holds -------------------------------------------------


class _SweepSession:
    """Answers every read with no row and records the statements."""

    def __init__(self) -> None:
        self.statements: list[object] = []
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))


def test_the_last_fact_change_is_the_newest_fact_event_or_reopen() -> None:
    events = [
        _event("note", NOW - timedelta(hours=1)),
        _event("validation", NOW - timedelta(hours=5)),
        _event("state", NOW - timedelta(hours=3), from_value="resolved", to_value="new"),
        _event("state", NOW - timedelta(hours=2), from_value="new", to_value="analyzing"),
        _event("gate", NOW - timedelta(minutes=30)),
    ]
    assert risk_facts.last_fact_change(events) == NOW - timedelta(hours=3)
    assert risk_facts.last_fact_change([_event("note", NOW)]) is None


class _HeldSession:
    def __init__(self, row: tuple[str, datetime] | None) -> None:
        self.row = row
        self.statements: list[object] = []

    async def execute(self, statement: object) -> SimpleNamespace:
        self.statements.append(statement)
        return SimpleNamespace(first=lambda: self.row)


@pytest.mark.asyncio
async def test_a_cancelled_decision_holds_until_a_new_validation_result() -> None:
    case = _case()
    key = f"ctem:remediation:{case.id}"
    cancelled_at = NOW - timedelta(hours=1)
    session = cast("AsyncSession", _HeldSession(("cancelled", cancelled_at)))
    # Only notes, gates and an SLA breach since the cancel: it holds.
    quiet = [
        _event("signal", NOW - timedelta(days=2)),
        _event("sla_breached", NOW - timedelta(minutes=30)),
        _event("stalled", NOW - timedelta(minutes=10)),
    ]
    held = await risk_facts.held_decision(session, case, key, quiet)
    assert held is not None and held[:2] == ("cancelled", cancelled_at)
    # A validation result after the cancel: the facts changed, it may be filed again.
    fresh = [*quiet, _event("validation", NOW - timedelta(minutes=5))]
    assert await risk_facts.held_decision(session, case, key, fresh) is None


@pytest.mark.asyncio
async def test_an_answered_decision_holds_and_a_reopen_releases_it() -> None:
    case = _case()
    answered_at = NOW - timedelta(hours=2)
    session = cast("AsyncSession", _HeldSession(("done", answered_at)))
    key = f"ctem:remediation:{case.id}"
    held = await risk_facts.held_decision(session, case, key, [])
    assert held is not None and held[:2] == ("done", answered_at)
    reopened = [_event("state", NOW - timedelta(hours=1), from_value="resolved", to_value="new")]
    assert await risk_facts.held_decision(session, case, key, reopened) is None


@pytest.mark.asyncio
async def test_no_finished_decision_holds_nothing() -> None:
    case = _case()
    session = cast("AsyncSession", _HeldSession(None))
    assert await risk_facts.held_decision(session, case, f"ctem:remediation:{case.id}", []) is None


@pytest.mark.asyncio
async def test_the_stall_sweep_treats_a_held_cancel_as_waiting_on_that_person() -> None:
    from sqlalchemy.dialects import postgresql

    db = _SweepSession()
    await stall.sweep_stalled(cast("AsyncSession", db), events=pending_events.PendingEvents(), now=NOW)
    statement = cast("Select[Any]", db.statements[0])
    sql = str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    where = sql.partition(" ORDER BY ")[0]
    # The candidate query excludes a case whose remediation decision a person cancelled with no fact since.
    assert "work_items.status = " in where and "work_items.completed_at IS NOT NULL" in where
    assert "ctem_case_events.at >= work_items.completed_at" in where


def test_the_fact_kinds_are_written_by_the_loop() -> None:
    assert set(risk_facts.FACT_EVENT_KINDS) == {
        "validation",
        "signal",
        "issue_added",
        "issue_reopened",
        "retargeted",
        "merge",  # a fold brings members (#5636)
        "applied_change",  # the outcome of an approved step (#6037)
    }
    assert risk_facts.RISK_FACT_KIND == "risk"  # a risk at a new scenario or stage (#6037)
    assert stall.REMEDIATION_KEY_PREFIX == "ctem:remediation:"


# --- Prompt and persona ------------------------------------------------------


def _sla_paragraph(text: str) -> str:
    start = text.index("On ctem_case.sla_breached:")
    return text[start : start + 600]


def test_the_listener_prompt_never_escalates_on_a_breach() -> None:
    from app.agents.builtin_agents import CTEM_F1_CASE_ASSIGNMENT

    paragraph = _sla_paragraph(CTEM_F1_CASE_ASSIGNMENT["prompt"])
    assert "raise its priority" not in paragraph
    assert "file one needs_human decision" not in paragraph
    assert "the SLA is indicative" in paragraph
    assert "no priority change" in paragraph


def test_the_orchestrator_persona_says_the_sla_is_indicative() -> None:
    from pathlib import Path

    import app.agents as agents

    persona = (
        Path(agents.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    ).read_text(encoding="utf-8")
    assert "The SLA is indicative, never a decision trigger" in persona
    assert "no priority raised" in persona
