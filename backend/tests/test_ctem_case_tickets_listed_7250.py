"""A case never lets go of a ticket that is not finished, however many it holds (#7250).

``case.tickets`` was cut to its 20 newest entries by position at every write, so an open ticket left the case in
silence and nothing followed it any more. Each write that rebuilds the list is driven here past 20.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import ticket_record
from app.services.ctem.core import case_tickets as listed
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_contract import RemoteTicket, TicketingError
from tests.test_ctem_ticket_ownership_6448 import NOW, _case, _no_reads  # noqa: F401
from tests.test_ctem_ticket_reference_6871 import LATER, Added, GitHub, _open, _reference

ADAPTER = SimpleNamespace(provider="jira")


def _ticket(key: str, status: str = "open", **sync: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"integration": "i", "key": key, "url": None, "status": status, "at": NOW.isoformat()}
    return {**entry, "sync": {"state": "in_sync", **sync}} if sync else entry


def _many(count: int, status: str = "open", prefix: str = "T", **sync: Any) -> list[dict[str, Any]]:
    return [_ticket(f"{prefix}-{n}", status, **sync) for n in range(count)]


def _pending(target: str = "", **sync: Any) -> dict[str, Any]:
    named = {"target": target} if target else {}
    return {"integration": "i", "key": "", "status": "open", "sync": {"pending_create": True, **named, **sync}}


def _keys(tickets: list[Any]) -> list[str]:
    return [t["key"] for t in tickets]


def _record(case: CtemCase, key: str, status: str = "open", **kw: Any) -> None:
    ticket_record.record_ticket(
        cast(AsyncSession, Added(case)), case, integration="i", key=key, status=status, now=LATER, **kw
    )


# --- The rule -----------------------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 19, 20])
@pytest.mark.parametrize("status", ["open", "done"])
def test_nothing_goes_at_twenty_or_fewer(count: int, status: str) -> None:
    tickets = _many(count, status)
    assert listed.split_listed(tickets) == (tickets, [])


def test_only_the_oldest_finished_tickets_go_and_no_more_than_needed() -> None:
    tickets = [_ticket("D-0", "done"), _ticket("O-0"), _ticket("C-0", "cancelled"), _ticket("D-1", "done"), *_many(18)]
    kept, gone = listed.split_listed(tickets)
    assert _keys(gone) == ["D-0", "C-0"]
    assert _keys(kept) == ["O-0", "D-1", *_keys(_many(18))]


def test_the_list_is_longer_when_more_are_not_finished() -> None:
    tickets = [*_many(3, "done", "D"), *_many(12), *_many(12, "in_progress", "P")]
    kept, gone = listed.split_listed(tickets)
    assert len(kept) == 24 and _keys(gone) == ["D-0", "D-1", "D-2"]


@pytest.mark.parametrize(
    "ticket",
    [
        _ticket("X", "open", retired_at="2026-12-01", retired_reason="replaced"),
        _ticket("X", "in_progress", retired_at="2026-12-01", detached_at="2026-12-01"),
        _ticket("X", "done", target="infra"),
        _ticket("X", "done", followed=True),
        _pending(attempted_at="2026-12-01"),
        _pending(error="HTTP 422"),
        {"integration": "i", "key": "X"},
    ],
    ids=["retired-open", "detached-open", "managed-done", "followed-done", "unanswered", "refused", "no-status"],
)
def test_what_is_never_let_go_of(ticket: dict[str, Any]) -> None:
    # A newer managed ticket of the default behaviour, so the followed one is followed and not managed.
    tickets = [ticket, *_many(20), _ticket("NEW", state="in_sync")]
    assert listed.split_listed(tickets) == (tickets, [])


def test_a_retired_ticket_that_is_finished_may_go() -> None:
    old = _ticket("X", "done", retired_at="2026-12-01")
    assert _keys(listed.split_listed([old, *_many(20)])[1]) == ["X"]


def test_the_entry_just_written_stays() -> None:
    old = _ticket("X", "done")
    assert listed.keep_listed([old, *_many(20)], written=old)[0] is old


# --- Every write of the list --------------------------------------------------------------


def test_a_new_ticket_on_a_case_with_twenty_open_ones_keeps_all() -> None:
    case = _case(tickets=_many(20))
    _record(case, "NEW")
    assert _keys(case.tickets) == [*_keys(_many(20)), "NEW"]


def test_a_new_ticket_takes_the_place_of_the_oldest_finished_one() -> None:
    case = _case(tickets=[_ticket("O"), _ticket("D-0", "done"), _ticket("D-1", "done"), *_many(17)])
    _record(case, "NEW")
    assert _keys(case.tickets) == ["O", "D-1", *_keys(_many(17)), "NEW"]


@pytest.mark.parametrize("sync", [None, {"state": "in_sync"}], ids=["link", "sync"])
def test_a_write_of_a_listed_ticket_keeps_all_twenty_two(sync: dict[str, Any] | None) -> None:
    case = _case(tickets=_many(22))
    _record(case, "T-21", url="https://jira.example/T-21", sync=sync)
    assert _keys(case.tickets) == _keys(_many(22)) and case.tickets[21]["url"]


def test_a_status_change_keeps_every_other_ticket() -> None:
    case = _case(tickets=_many(22))
    _record(case, "T-0", "done")
    assert _keys(case.tickets) == _keys(_many(22)) and case.tickets[0]["status"] == "done"


def test_an_adoption_keeps_all_twenty_two() -> None:
    case = _case(tickets=_many(22))
    adopted = tk.adopt_recorded_ticket(case, ADAPTER, integration="i", now=NOW)
    assert adopted is not None and adopted["key"] == "T-21"
    assert _keys(case.tickets) == _keys(_many(22)) and tk.managed_ticket(case) == adopted


@pytest.mark.parametrize("detach", [False, True], ids=["retire", "detach"])
def test_a_retirement_keeps_all_twenty_two(detach: bool) -> None:
    case = _case(tickets=[*_many(21), _ticket("LAST", state="in_sync")])
    last = case.tickets[-1]
    if detach:
        tk.detach_ticket(cast(AsyncSession, Added(case)), case, last, NOW, reason="by a person")
    else:
        tk.retire_ticket(case, last, NOW, reason="replaced")
    assert _keys(case.tickets) == [*_keys(_many(21)), "LAST"] and listed.is_retired(case.tickets[-1])


async def test_a_creation_that_waits_loses_no_open_ticket() -> None:
    case = _case(tickets=_many(20, target="other"))
    tracker = GitHub()
    tracker.store.answer = "refused"
    assert (await _open(case, tracker, "infra")).error
    assert _keys(case.tickets) == [*_keys(_many(20)), ""] and tk.pending_creation(case, "infra") is not None
    # Its retry replaces the entry, and the ticket it opens is one more.
    tracker.store.answer = ""
    assert (await _open(case, tracker, "infra", LATER)).created
    assert _keys(case.tickets) == [*_keys(_many(20)), tracker.key(1)]


# --- The creations of the merged cases ----------------------------------------------------


SENT = {"attempted_at": NOW.isoformat(), "correlation": "xtm-ctem-merged", "next_retry_at": LATER.isoformat()}


def test_an_unanswered_creation_joins_a_survivor_without_a_ticket() -> None:
    sent = _pending(**SENT)
    assert listed.with_unanswered([_ticket("T")], [sent]) == [_ticket("T"), sent]


def test_a_refused_creation_ends_with_its_case() -> None:
    assert listed.with_unanswered([], [_pending(error="HTTP 422"), _ticket("T"), "junk"]) == []


@pytest.mark.parametrize(
    "held",
    [
        _ticket("T", state="in_sync"),
        _ticket("T", target="infra", stands_for=["infra", "default"]),
        _ticket("T", target="infra", pinned=True),
    ],
    ids=["same-behaviour", "stands-for-it", "chosen-by-a-person"],
)
def test_a_survivor_with_a_ticket_for_the_same_devices_takes_no_creation(held: dict[str, Any]) -> None:
    assert listed.with_unanswered([held], [_pending(**SENT)]) == [held]


def test_the_ticket_of_another_behaviour_does_not_stand_in() -> None:
    held, sent = _ticket("T", target="infra"), _pending(**SENT)
    assert listed.with_unanswered([held], [sent]) == [held, sent]


def test_a_survivor_that_waits_too_keeps_its_plan_and_looks_first() -> None:
    own = _pending(error="HTTP 422", steps=["Mine"])
    (merged,) = listed.with_unanswered([own], [_pending(**SENT, steps=["Theirs"])])
    assert merged["sync"] == {**own["sync"], **SENT}
    # One it already looks for is left alone.
    asked = _pending(attempted_at="2026-12-01", correlation="xtm-ctem-own")
    assert listed.with_unanswered([asked], [_pending(**SENT)]) == [asked]


@pytest.mark.parametrize("target", ["", "infra"], ids=["single", "team"])
async def test_the_ticket_of_a_merged_case_is_found_even_after_a_failed_search(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, case = _case(), _case()
    tracker = GitHub()
    tracker.store.answer = "lost"
    await _open(source, tracker, target)
    tracker.store.answer = ""
    case.tickets = listed.with_unanswered([], source.tickets)

    async def _down(_references: list[str], *, since: Any = None) -> list[RemoteTicket]:
        raise TicketingError("HTTP 503")

    with monkeypatch.context() as patched:
        patched.setattr(tracker, "find_all", _down)
        assert (await _open(case, tracker, target, LATER)).error == "HTTP 503"
    waiting = tk.pending_creation(case, target)
    assert waiting is not None and waiting["sync"]["correlation"] == _reference(source, target)
    await _open(case, tracker, target, NOW + timedelta(hours=1))
    ticket = tk.managed_ticket(case, target)
    assert tracker.store.creates == 1 and ticket is not None and ticket["key"] == tracker.key(1)
