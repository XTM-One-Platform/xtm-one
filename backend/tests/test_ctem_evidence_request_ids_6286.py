# SPDX-License-Identifier: Apache-2.0

"""#6286: an open evidence request is answered by its id, whatever the case read's history page."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services.ctem.cases import evidence_requests
from app.services.ctem.decisions import gate_order as order

_T0 = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
_LONG = (
    "Confirm on each of the 39 Linux servers of the build farm that the polkit package is at version 0.120-2 "
    "or later, read from the package manager of the host itself and not from the inventory snapshot, and say "
    "which hosts still run the vulnerable 0.105 build so the remediation can be scoped to them alone"
)


def _ev(kind: str, to: str, what: str, minutes: int, event_id: uuid.UUID | None = None) -> Any:
    return SimpleNamespace(
        id=event_id or uuid.uuid4(), kind=kind, to_value=to, reason=what, at=_T0 + timedelta(minutes=minutes)
    )


def _busy_case() -> tuple[list[Any], uuid.UUID]:
    """One 300-character open request, then 30 later history rows, oldest first."""
    request_id = uuid.uuid4()
    events = [_ev("evidence_request", "open", _LONG, 0, request_id)]
    events += [_ev("note", "", f"note {i}", i + 1) for i in range(30)]
    return events, request_id


def test_the_long_request_is_listed_with_its_id_and_full_text() -> None:
    events, request_id = _busy_case()
    assert len(_LONG) >= 300
    assert order.pending_evidence_requests(events) == [{"id": str(request_id), "what": _LONG}]


def test_answering_by_id_clears_it() -> None:
    events, request_id = _busy_case()
    what, why = order.answered_evidence_request(events, {"status": "answered", "id": str(request_id)})
    assert why is None and what == _LONG
    events.append(_ev("evidence_request", "answered", what or "", 40))
    assert order.pending_evidence_requests(events) == []
    assert evidence_requests.open_evidence_requests(events) == []


def test_an_id_prefix_of_eight_characters_names_it() -> None:
    events, request_id = _busy_case()
    assert order.answered_evidence_request(events, {"id": str(request_id)[:8].upper()}) == (_LONG, None)


def test_the_refusal_prefix_names_it_when_unambiguous() -> None:
    events, _ = _busy_case()
    cut = _LONG[:120]
    assert order.answered_evidence_request(events, {"what": cut}) == (_LONG, None)
    assert order.answered_evidence_request(events, {"what": f"{cut}..."}) == (_LONG, None)


def test_an_ambiguous_prefix_is_refused_with_the_ids() -> None:
    events, request_id = _busy_case()
    other = uuid.uuid4()
    events.append(_ev("evidence_request", "open", _LONG[:150] + " on the staging hosts too", 50, other))
    what, why = order.answered_evidence_request(events, {"what": _LONG[:120]})
    assert what is None and why and str(request_id) in why and str(other) in why


def test_an_unmatched_answer_is_refused_with_the_open_ids_and_full_texts() -> None:
    events, request_id = _busy_case()
    what, why = order.answered_evidence_request(events, {"what": "The polkit version was confirmed everywhere"})
    assert what is None and why
    assert str(request_id) in why and _LONG in why
    what, why = order.answered_evidence_request(events, {"id": str(uuid.uuid4())})
    assert what is None and why and str(request_id) in why
    # A case with nothing open refuses an answer too: no orphan answered row.
    what, why = order.answered_evidence_request([], {"what": _LONG})
    assert what is None and why and "no open evidence request" in why


def test_the_refusal_names_the_id_and_quotes_the_full_text() -> None:
    events, request_id = _busy_case()
    refusal = order.evidence_pending_refusal(
        "ctem.scoping.not_relevant", "analyzing", order.pending_evidence_requests(events)
    )
    assert refusal and str(request_id) in refusal and _LONG in refusal


def test_the_same_call_close_goes_through_once_the_answer_names_the_request() -> None:
    """The exemption of update_ctem_case: the answered text (resolved to the full text) drops the request."""
    events, request_id = _busy_case()
    what, _ = order.answered_evidence_request(events, {"id": str(request_id)})
    pending = [
        p
        for p in order.pending_evidence_requests(events)
        if " ".join((p["what"] or "").lower().split()) != " ".join((what or "").lower().split())
    ]
    assert order.evidence_pending_refusal("ctem.scoping.not_relevant", "analyzing", pending) is None
