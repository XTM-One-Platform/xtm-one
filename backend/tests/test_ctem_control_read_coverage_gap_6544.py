# SPDX-License-Identifier: Apache-2.0

"""#6544: a control read reconciles only the members it measures.

The scoped join (#6400) puts coverage gaps and signals of other controls on an open control case. The
reconcile (#5987) then closed them as "recovered on the control read" because their device was not in
the failing list, although the read says nothing about them. Now it closes and reopens only the signals
of its own control, counts only those when it decides that the whole control passes, and reopens once
the coverage gaps an earlier read closed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.services.ctem.cases import control_members, source_control_reads
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
KEY = "restore_control:control/scid-2010"
RECOVERED = f"{control_members.CONTROL_MEMBER_RECOVERED}: an earlier read"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    """Answers the reconcile's reads in order (member signals, member issues, close events), records adds."""

    def __init__(self, members: list[tuple[Any, Any]], events: list[tuple[str, str | None]] | None = None) -> None:
        self.answers: list[list[Any]] = [[s for s, _m in members], [m for _s, m in members], events or []]
        self.added: list[Any] = []

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        return _Result(self.answers.pop(0) if self.answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _member(
    device: str, path: str = "control_decay", evidence: dict[str, Any] | None = None, *, is_open: bool = True
) -> tuple[Any, Any]:
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path=path,
        subject_kind="asset",
        subject_ref=device,
        subject_label=device,
        source_provider="defender",
        source_external_id=None,
        dedupe_key=f"{path}:{device}",
        evidence={"check_id": "scid-2010"} if evidence is None else evidence,
        decision={},
    )
    return signal, SimpleNamespace(external_id=str(signal.id), source=SIGNAL_SOURCE, open=is_open)


def _gap(device: str, *, is_open: bool = True) -> tuple[Any, Any]:
    return _member(device, "blind_spot", {"state": "no_source"}, is_open=is_open)


def _issue(member: tuple[Any, Any]) -> str:
    return f"{SIGNAL_SOURCE}:{member[0].id}"


async def _reconcile(db: _Session, devices: list[str], *, keys: list[str] | None = None) -> int:
    case: Any = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), keys=keys or [KEY])
    answer = source_control_reads.SourceRead(devices=devices, details={}, tried_at="2026-12-23T07:59:00+00:00")
    moves = await control_members._reconcile_control_members(db, case, KEY, answer, now=NOW)  # type: ignore[arg-type]
    return moves.total


async def test_a_coverage_gap_the_read_does_not_list_stays_open() -> None:
    a, b, gap = _member("host-a"), _member("host-b"), _gap("host-c")
    db = _Session([a, b, gap])
    assert await _reconcile(db, ["host-a", "host-b"]) == 0
    assert a[1].open and b[1].open and gap[1].open
    assert db.added == []


async def test_a_member_of_this_control_the_read_no_longer_lists_still_closes() -> None:
    a, b, gap = _member("host-a"), _member("host-b"), _gap("host-c")
    db = _Session([a, b, gap])
    assert await _reconcile(db, ["host-a"]) == 1
    assert a[1].open and not b[1].open and gap[1].open
    (event,) = db.added
    assert event.kind == "issue_closed" and event.issue == _issue(b)
    assert event.reason.startswith(control_members.CONTROL_MEMBER_RECOVERED)
    assert source_control_reads.SOURCE_LABEL in event.reason and "2026-12-23T07:59:00" in event.reason


async def test_a_signal_of_another_control_stays_open() -> None:
    a, b = _member("host-a"), _member("host-b")
    other = _member("host-d", evidence={"check_id": "scid-91"})
    db = _Session([a, b, other])
    assert await _reconcile(db, ["host-a", "host-b"]) == 0
    assert other[1].open and db.added == []


async def test_a_passing_control_closes_no_member_beside_an_open_coverage_gap() -> None:
    # The gap is no member of the control: it must not make a full recovery look partial.
    a, b, gap = _member("host-a"), _member("host-b"), _gap("host-c")
    db = _Session([a, b, gap])
    assert await _reconcile(db, []) == 0
    assert a[1].open and b[1].open and gap[1].open
    assert db.added == []


async def test_a_coverage_gap_a_control_read_closed_reopens_once() -> None:
    a, gap = _member("host-a"), _gap("host-c", is_open=False)
    db = _Session([a, gap], [(_issue(gap), RECOVERED)])
    assert await _reconcile(db, ["host-a"]) == 1
    assert gap[1].open
    (event,) = db.added
    assert event.kind == "issue_reopened" and event.issue == _issue(gap)
    assert event.reason.startswith(control_members.COVERAGE_GAP_NOT_MEASURED)

    # The next read leaves it open, and a later close by anything else is never undone.
    db = _Session([a, gap], [(_issue(gap), RECOVERED), (_issue(gap), event.reason)])
    assert await _reconcile(db, ["host-a"]) == 0
    gap[1].open = False
    db = _Session([a, gap], [(_issue(gap), RECOVERED), (_issue(gap), event.reason)])
    assert await _reconcile(db, ["host-a"]) == 0
    assert not gap[1].open


async def test_a_coverage_gap_a_person_closed_later_stays_closed() -> None:
    a, gap = _member("host-a"), _gap("host-c", is_open=False)
    db = _Session([a, gap], [(_issue(gap), RECOVERED), (_issue(gap), None)])
    assert await _reconcile(db, ["host-a"]) == 0
    assert not gap[1].open and db.added == []


async def test_the_unnamed_signal_of_a_re_keyed_device_case_is_still_reconciled() -> None:
    # The device's expiry signal names no control; the case it opened was re-keyed on the control (#5584).
    a = _member("host-a")
    rekeyed = _member("host-e", evidence={"state": "expired"})
    joined = _member("host-f", evidence={"state": "expired"})
    db = _Session([a, rekeyed, joined])
    assert await _reconcile(db, ["host-a"], keys=[KEY, "restore_control:asset/host-e"]) == 1
    assert a[1].open and not rekeyed[1].open and joined[1].open


async def test_a_never_measured_signal_is_not_measured_by_the_read() -> None:
    a, b = _member("host-a"), _member("host-b")
    first = _member("host-e", evidence={"state": "never_measured"})
    db = _Session([a, b, first])
    assert await _reconcile(db, ["host-a", "host-b"], keys=[KEY, "restore_control:asset/host-e"]) == 0
    assert first[1].open
