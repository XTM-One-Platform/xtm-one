# SPDX-License-Identifier: Apache-2.0

"""A gate asked twice before its one answer waits on nobody; a later evidence park is served (#4839).

Seen on an open case: the loop wrote ``ctem.remediation.decision -> waited``, the SLA breach path
wrote it again 44 s later, a person answered once, then an evidence request parked the case
again. ``waiting_on`` kept naming the answered gate since its first ask, six days earlier. One
answer now pairs every earlier ask of its gate (``audit.pair_gates``, shared by ``annotate`` and
``position``), a park newer than the newest open gate is what the case waits on, and the gate is
not asked a second time while its ask is open.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services import ctem_case_audit as audit
from app.services import ctem_case_loop as loop
from app.services import ctem_case_status as case_status
from app.services import ctem_cases_view as view_of
from app.services import ctem_gate_answer

GATE = "ctem.remediation.decision"
OWNER = str(uuid.UUID(int=7))
PERSON = str(uuid.UUID(int=8))
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
T1 = T0 + timedelta(days=6)
T2 = T1 + timedelta(hours=3)
VIEW = view_of.ViewerView(opencti=True, opencrq=True, openaev=True)


def _row(
    kind: str,
    at: datetime,
    *,
    frm: str | None = None,
    to: str | None = None,
    reason: str | None = None,
    actor: str = "system",
) -> SimpleNamespace:
    return SimpleNamespace(
        case_id=None,
        kind=kind,
        at=at,
        actor=actor,
        from_value=frm,
        to_value=to,
        reason=reason,
        issue=None,
        evidence=None,
    )


def _history(*, evidence_park: bool = True) -> list[SimpleNamespace]:
    by = "the gate waits (level medium, fleet CTEM loop)"
    rows = [
        _row("gate", T0, frm=GATE, to="waited", reason=by),
        _row("state", T0, frm="analyzing", to="waiting_decision", reason=f"waits on {by} at gate {GATE}"),
        _row("gate", T0 + timedelta(seconds=44), frm=GATE, to="waited", reason="SLA breach"),
        _row("gate", T1, frm=GATE, to="answered", reason=PERSON, actor=PERSON),
        _row("state", T1, frm="waiting_decision", to="analyzing", reason="the answer starts the work"),
    ]
    if evidence_park:
        rows.append(
            _row(
                "state",
                T2,
                frm="analyzing",
                to="waiting_decision",
                reason=case_status.evidence_wait_reason(["the asset list"]),
            )
        )
    return rows


def _served(rows: list[SimpleNamespace]) -> list[dict[str, Any]]:
    return [view_of._event(cast(Any, row), VIEW) for row in rows]


def test_the_evidence_park_is_served_in_open_wait_and_position() -> None:
    rows = _history()
    expected = {"gate": None, "by": OWNER, "since": T2.isoformat()}
    assert audit.open_wait(_served(rows), OWNER) == expected
    assert view_of.case_position(rows, VIEW, OWNER)["waiting_on"] == expected


def test_one_answer_pairs_both_asks_so_the_gate_is_no_longer_named() -> None:
    rows = _history(evidence_park=False)
    served = audit.open_wait(_served(rows), OWNER)
    # The answer moved the case to analyzing at T1: the T0 park is over too, so the case waits
    # on nobody (#5873) and the answered gate is never named.
    assert served is None
    assert view_of.case_position(rows, VIEW, OWNER)["waiting_on"] is None


def test_annotate_names_the_answer_on_both_asks_and_the_first_ask_on_the_answer() -> None:
    out = audit.annotate(_served(_history()))
    asks = [e for e in out if e["kind"] == "gate" and e["to"] == "waited"]
    answer = next(e for e in out if e["kind"] == "gate" and e["to"] == "answered")
    assert len(asks) == 2
    assert all(e["answer"] and e["answer"]["by"] == PERSON for e in asks)
    assert answer["waited_since"] == T0.isoformat()


def test_an_open_gate_still_outranks_its_own_park() -> None:
    rows = _history(evidence_park=False)[:3]
    expected = {"gate": GATE, "by": OWNER, "since": (T0 + timedelta(seconds=44)).isoformat()}
    assert audit.open_wait(_served(rows), OWNER) == expected
    assert view_of.case_position(rows, VIEW, OWNER)["waiting_on"] == expected


def test_a_hand_move_newer_than_an_open_gate_leaves_the_gate_named() -> None:
    rows = [*_history(evidence_park=False)[:3], _row("state", T1, frm="waiting_decision", to="waiting_decision")]
    expected = {"gate": GATE, "by": OWNER, "since": (T0 + timedelta(seconds=44)).isoformat()}
    assert audit.open_wait(_served(rows), OWNER) == expected
    assert view_of.case_position(rows, VIEW, OWNER)["waiting_on"] == expected


def test_an_open_gate_newer_than_the_evidence_park_is_served() -> None:
    rows = [*_history(), _row("gate", T2 + timedelta(minutes=5), frm=GATE, to="waited", reason=PERSON)]
    expected = {"gate": GATE, "by": PERSON, "since": (T2 + timedelta(minutes=5)).isoformat()}
    assert audit.open_wait(_served(rows), OWNER) == expected
    assert view_of.case_position(rows, VIEW, OWNER)["waiting_on"] == expected


def test_the_pairing_helper_answers_every_earlier_ask_of_its_gate_only() -> None:
    answers, open_asks = audit.pair_gates(
        [(0, GATE, "waited"), (1, "ctem.mobilize", "waited"), (2, GATE, "waited"), (3, GATE, "answered")]
    )
    assert answers == {3: [0, 2]}
    assert open_asks == [1]


def test_the_boot_repair_finds_nothing_to_pair_on_this_history() -> None:
    # The pairing is computed at read: the gate's newest event is the answer, no data repair is owed.
    assert ctem_gate_answer.unpaired_waited(_history(), GATE) is None
    assert ctem_gate_answer.unpaired_gates(_history()) == []


class _Recorder:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)


def _case() -> CtemCase:
    return CtemCase(id=uuid.uuid4(), state="analyzing", state_since=T0)


def test_a_second_ask_of_an_open_gate_is_not_written() -> None:
    recorder = _Recorder()
    case = _case()
    history = [_row("gate", T0, frm=GATE, to="waited", reason="loop")]
    loop.record_gate(cast(Any, recorder), case, key=GATE, outcome="waited", by="SLA breach", now=T0, history=history)
    assert recorder.rows == []


def test_a_gate_answered_since_is_asked_again() -> None:
    recorder = _Recorder()
    case = _case()
    history = [_row("gate", T0, frm=GATE, to="waited"), _row("gate", T1, frm=GATE, to="answered", reason=PERSON)]
    loop.record_gate(cast(Any, recorder), case, key=GATE, outcome="waited", by="loop", now=T2, history=history)
    gates = [r for r in recorder.rows if isinstance(r, CtemCaseEvent) and r.kind == "gate"]
    assert [(g.from_value, g.to_value) for g in gates] == [(GATE, "waited")]
