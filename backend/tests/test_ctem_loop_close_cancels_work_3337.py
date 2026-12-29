"""#3337: a case the loop closes by itself waits on nobody, as a person's close.

A passing validation (a rescan at source, a first measurement, a remediation
reference) that moves an open case into ``resolved`` or ``mitigated_watching``
cancels the case's open ``ctem:`` items (``needs_human`` cleared) and its armed
timers through ``close_cancel.cancel_on_close``, the helper of a person's
close (#2494). An item a run holds stays with that run. A failed re-test that
reopens the case cancels nothing, and a closed case lists no pending decision.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services import roi_records
from app.services import work_item as work_item_service
from app.services.ctem.assets import case_versions
from app.services.ctem.cases import case_delete as ctem_case_delete
from app.services.ctem.cases import case_open, first_measurement, member_close, validation_record
from app.services.ctem.core.check_results import RESCAN_KIND
from app.services.ctem.decisions import gate_order as ctem_gate_order
from app.services.ctem.scoping import pending_events
from tests.test_ctem_case_loop import CloseSession, _signal

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ORG = uuid.uuid4()


class _Session:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, _statement: Any) -> Any:
        # The system close's read of the case's evidence requests (#3560): none.
        return SimpleNamespace(scalars=lambda: iter(()))


def _case(state: str = "analyzing", **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Upgrade the dashboard server",
        remediation_kind="config",
        keys=["config:dashboard"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        validations=[],
    )
    base.update(kw)
    return CtemCase(**base)


def _item(key: str, *, status: str = "blocked", run: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=uuid.uuid4(),
        correlation_key=key,
        status=status,
        needs_human=True,
        claimed_by_run_id=run,
        blocked_reason=None,
        blocked_on=[],
        completed_at=None,
        result=None,
    )


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The case's open items and armed timer, served to ``cancel_case_work`` (no database)."""
    found: dict[str, Any] = {"items": [], "timers": [], "counted": []}

    def _bind(case: CtemCase) -> None:
        found["items"] = [_item(f"ctem:evidence:{case.id}"), _item(f"ctem:f1:case:{case.id}")]
        found["timers"] = [SimpleNamespace(correlation_key=f"ctem-loop-reminder:{case.id}", state="armed")]

    async def _open_items(_db: Any, _case: Any) -> list[Any]:
        return list(found["items"])

    async def _armed_timers(_db: Any, _case: Any) -> list[Any]:
        return list(found["timers"])

    async def _record(_db: Any, **kwargs: Any) -> None:
        found["counted"].append(kwargs["correlation_key"])

    monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    monkeypatch.setattr(roi_records, "record_work_item_units", _record)
    found["bind"] = _bind
    return found


def _assert_cancelled(work: dict[str, Any], case: CtemCase, state: str) -> None:
    for item in work["items"]:
        assert item.status == "cancelled" and item.needs_human is False and item.completed_at == NOW
        assert state in item.result and "the platform" in item.result and str(case.id) in item.result
    assert [t.state for t in work["timers"]] == ["cancelled"]
    # The close is the decision: the loop case item counts (#3251).
    assert work["counted"] == [f"ctem:f1:case:{case.id}"]


async def test_a_rescan_pass_resolves_the_case_and_cancels_its_work(work: dict[str, Any]) -> None:
    case = _case()
    work["bind"](case)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="github",
        kind=RESCAN_KIND,
        ref="dependabot-42",
        result="passed",
        note="closed at source",
        now=NOW,
    )
    assert case.state == "resolved" and case.resolution_kind == "fixed"
    _assert_cancelled(work, case, "resolved")


async def test_a_first_measurement_pass_resolves_and_cancels(work: dict[str, Any]) -> None:
    case = _case(state="remediating")
    work["bind"](case)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="opencrq",
        kind=first_measurement.FIRST_MEASUREMENT_KIND,
        ref="first-measurement:2026-12-01",
        result="passed",
        now=NOW,
    )
    assert case.state == "resolved"
    _assert_cancelled(work, case, "resolved")


async def test_a_mitigation_only_pass_watches_and_cancels(work: dict[str, Any]) -> None:
    case = _case(state="validating")
    work["bind"](case)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="sim-7",
        result="passed",
        mitigation_only=True,
        conclusive=True,
        now=NOW,
    )
    assert case.state == "mitigated_watching"
    _assert_cancelled(work, case, "mitigated_watching")


async def test_a_held_item_stays_with_its_run(work: dict[str, Any]) -> None:
    case = _case()
    work["bind"](case)
    held = _item(f"ctem:remediation:{case.id}", status="in_progress", run=uuid.uuid4())
    work["items"].append(held)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="sim-8",
        result="passed",
        conclusive=True,
        actor="agent-1",
        actor_kind="agent",
        now=NOW,
    )
    assert case.state == "resolved"
    assert held.status == "in_progress" and held.needs_human is True
    assert [i.status for i in work["items"][:2]] == ["cancelled", "cancelled"]


async def test_a_failed_retest_reopens_and_cancels_nothing(work: dict[str, Any]) -> None:
    case = _case(state="resolved")
    work["bind"](case)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="sim-9",
        result="failed",
        now=NOW,
    )
    assert case.state not in ("resolved", "mitigated_watching")
    assert {i.status for i in work["items"]} == {"blocked"}
    assert [t.state for t in work["timers"]] == ["armed"]


async def test_an_inconclusive_pass_keeps_the_case_and_its_work(work: dict[str, Any]) -> None:
    case = _case(state="remediating")
    work["bind"](case)
    await validation_record.record_validation(
        _Session(),  # type: ignore[arg-type]
        case,
        provider="openaev",
        kind="validation",
        ref="sim-10",
        result="passed",
        conclusive=False,
        now=NOW,
    )
    assert case.state == "remediating"
    assert {i.status for i in work["items"]} == {"blocked"}


async def test_close_at_source_end_to_end_cancels_the_work(work: dict[str, Any]) -> None:
    case = _case(state="analyzing", remediation_kind="upgrade")
    work["bind"](case)
    signal = _signal(case_id=case.id, organization_id=ORG, trigger_path="code_flaw", state="case_opened")
    member = CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True)
    db = CloseSession([signal], [member], [None], case)
    closed = await member_close.close_signal_members(
        db,  # type: ignore[arg-type]
        organization_id=ORG,
        provider="github",
        external_id="42",
        events=pending_events.PendingEvents(),
        now=NOW,
    )
    assert closed == 1 and case.state == "resolved"
    _assert_cancelled(work, case, "resolved")


async def test_a_case_resolved_at_opening_cancels_any_work(
    work: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(state="new", remediation_kind="upgrade", fixed_version="2.4.1", validation_plan=False)
    work["bind"](case)

    async def _for_case(_db: Any, _case: Any) -> dict[str, Any]:
        return {"assets_on_fixed": 3}

    monkeypatch.setattr(case_versions, "for_case", _for_case)
    monkeypatch.setattr(case_versions, "all_on_fixed", lambda _running: True)
    assert await case_open._resolved_on_inventory(_Session(), case, events=None, now=NOW)  # type: ignore[arg-type]
    assert case.state == "resolved"
    _assert_cancelled(work, case, "resolved")


@pytest.mark.parametrize("state", ["resolved", "mitigated_watching", "accepted_risk"])
async def test_a_closed_case_lists_no_pending_decision(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    async def _list(**_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("a closed case reads no decision")

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    assert await ctem_gate_order.pending_decisions(str(uuid.uuid4()), user_id="u1", state=state) == []
