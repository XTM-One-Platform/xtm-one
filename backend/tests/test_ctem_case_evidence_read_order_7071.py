# SPDX-License-Identifier: Apache-2.0

"""The case read replays its evidence requests by date, whatever order it is given them in (#7071).

``hydrate`` reads a case's events newest first, the case list oldest first. The last event replayed names a
request's state, so the case read served the first try of a read retried since, or a read already answered.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.cases import evidence_requests
from app.services.ctem.decisions import gate_order as order
from app.services.ctem.reporting import cases_view as view_of

_T0 = datetime(2026, 12, 23, 7, 0, tzinfo=UTC)
_READ = "Defender Advanced Hunting hits for the threat's indicators over 30 days"
_OTHER = "Installed version of the agent on build-01"
_AGENT = "Remediation Coordinator"
_FIRST_TRY = (_T0 + timedelta(hours=1)).isoformat()
_LATER_TRY = (_T0 + timedelta(days=6)).isoformat()
_CASE_ID = uuid.UUID("00000000-0000-4000-8000-000000007071")


def _event(minutes: float, *, what: str = _READ, to: str = "open", reader: str = "agent", at: str = "") -> Any:
    return CtemCaseEvent(
        id=uuid.uuid4(),
        case_id=_CASE_ID,
        actor="agent",
        kind="evidence_request",
        at=_T0 + timedelta(minutes=minutes),
        from_value=None if to == "answered" else evidence_requests.evidence_reader_value(reader, _AGENT, at or None),
        to_value=to,
        reason=what,
    )


def _wait(next_try_at: str | None, *, what: str = _READ, count: int = 1) -> dict[str, Any]:
    return {"what": what, "agent": _AGENT, "next_try_at": next_try_at, "count": count}


def _retried() -> list[Any]:
    return [_event(0, at=_FIRST_TRY), _event(60, at=_LATER_TRY)]


def _first_without_a_time() -> list[Any]:
    return [_event(0), _event(60, at=_LATER_TRY)]


def _answered() -> list[Any]:
    return [_event(0, at=_FIRST_TRY), _event(61, to="answered")]


def _handed_to_a_person() -> list[Any]:
    return [_event(0, at=_FIRST_TRY), _event(60, reader="person")]


def _reworded() -> list[Any]:
    # What ctem_case_header_rewrite.rewrite writes: the old text answered, the new one a microsecond later.
    reopened = _event(60, what=_OTHER, at=_FIRST_TRY)
    reopened.at += timedelta(microseconds=1)
    return [_event(0, at=_FIRST_TRY), _event(60, to="answered"), reopened]


def _two_reads() -> list[Any]:
    return [_event(0, at=_FIRST_TRY), _event(60, what=_OTHER, at=_LATER_TRY)]


_HISTORIES = [
    pytest.param(_retried, _wait(_LATER_TRY), id="retried-later"),
    pytest.param(_first_without_a_time, _wait(_LATER_TRY), id="first-try-had-no-time"),
    pytest.param(_answered, None, id="answered"),
    pytest.param(_handed_to_a_person, None, id="handed-to-a-person"),
    pytest.param(_reworded, _wait(_FIRST_TRY, what=_OTHER), id="reworded"),
    pytest.param(_two_reads, _wait(_FIRST_TRY, count=2), id="two-reads-shows-the-oldest"),
]


@pytest.mark.parametrize(("history", "expected"), _HISTORIES)
def test_the_case_read_and_the_list_answer_the_same_evidence_read(history: Any, expected: Any) -> None:
    oldest_first = history()
    newest_first = list(reversed(oldest_first))
    signal = uuid.uuid4()
    case = CtemCase(
        id=_CASE_ID,
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="threat",
        remediation_kind="upgrade",
        keys=["upgrade:threat"],
        pinned_issues=[],
        state="analyzing",
        state_since=_T0,
        severity="P1",
    )
    rows = [CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal), open=True)]
    view = view_of.ViewerView(signals={f"signal:{signal}"})

    # The list reads the events oldest first (position_events_of), the case read newest first.
    listed = view_of.case_position(oldest_first, view, None, state=case.state)["evidence_read"]
    assert listed == expected
    assert view_of.case_position(newest_first, view, None, state=case.state)["evidence_read"] == expected
    rendered = view_of.hydrate(case, rows, newest_first, view)
    assert rendered is not None
    assert rendered["evidence_read"] == expected


@pytest.mark.parametrize("newest_first", [False, True])
def test_every_reader_of_the_requests_pairs_them_by_date(newest_first: bool) -> None:
    answered, asked_again = _event(10, to="answered"), _event(60, what=_OTHER)
    history = [_event(0), answered, _event(30, what=_OTHER), asked_again, _event(90, what="Owner of build-01")]
    owner = history[-1]
    given = list(reversed(history)) if newest_first else history

    assert evidence_requests.open_evidence_requests(given) == [_OTHER, "Owner of build-01"]
    assert order.pending_evidence_requests(given) == [
        {"id": str(asked_again.id), "what": _OTHER},
        {"id": str(owner.id), "what": "Owner of build-01"},
    ]
    # Asked again after the bound: the newest ask decides, so the request stays open.
    assert evidence_requests.open_evidence_requests_asked_by(given, _T0 + timedelta(minutes=45)) == []
