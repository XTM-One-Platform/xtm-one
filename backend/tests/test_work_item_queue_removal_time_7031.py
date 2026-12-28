"""A merge queue removal is dated by the code host and told once per removal (#7031).

``pull_request.updated_at`` does not move when a pull request enters or leaves
the merge queue. Taken as the removal time, it sent the owner to a run search
ending before the failing run started, and a second removal of the same head
read as a repeated delivery and woke nobody.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

import app.integrations.providers.github  # noqa: F401 - registers the parser
from app.integrations import reference_state
from app.integrations.providers.github import queue_removal
from app.integrations.pull_request_events import PullRequestEvent, parse_pull_request_event
from app.services import work_item_blocked_refs as refs_mod
from app.services import work_item_pull_requests as wipr
from app.services import work_item_queue_removals as removals

REPO = "acme/widget"
SHA = "a" * 40
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
#: The timeline of the pull request that showed the defect.
QUEUED, REMOVED, QUEUED_AGAIN = "2026-12-28T07:25:37Z", "2026-12-28T07:29:51Z", "2026-12-28T07:34:41Z"
SECOND_REMOVAL = "2026-12-28T07:41:00Z"
RECEIVED = "2026-12-28T07:29:53.120000+00:00"
RECEIVED_SECOND = "2026-12-28T07:41:02.120000+00:00"


def _delivered(delivery_id: str | None = "d-1", received_at: str = RECEIVED) -> PullRequestEvent:
    event = parse_pull_request_event(
        "github",
        "pull_request.dequeued",
        {
            "reason": "FAILED_CHECKS",
            "repository": {"full_name": "Acme/Widget"},
            "pull_request": {
                "number": 7,
                "merged": False,
                "updated_at": "2026-12-28T07:21:05Z",
                "head": {"ref": "feat/x", "sha": SHA},
            },
        },
        received_at=received_at,
        delivery_id=delivery_id,
    )
    assert event is not None
    return event


def _read(removed_at: str) -> PullRequestEvent:
    return PullRequestEvent(
        kind="dequeued", repo=REPO, pr_numbers=(7,), head_sha=SHA, conclusion="failed_checks", closed_at=removed_at
    )


def _timeline(*events: tuple[str, str]) -> dict[str, Any]:
    kinds = {"in": "AddedToMergeQueueEvent", "out": "RemovedFromMergeQueueEvent"}
    nodes = [{"__typename": kinds[kind], "createdAt": at} for kind, at in events]
    return {"repository": {"pullRequest": {"timelineItems": {"nodes": nodes}}}}


def _ref() -> dict[str, Any]:
    return {"repo": REPO, "kind": "pull_request", "number": 7, "release_on": "merged"}


# -- The time of the removal --------------------------------------------------------


@pytest.mark.parametrize(
    "events",
    [
        (("in", QUEUED), ("out", REMOVED)),
        # Queued again before the delivery is processed: the removal still counts.
        (("in", QUEUED), ("out", REMOVED), ("in", QUEUED_AGAIN)),
        # And removed again since: the first removal keeps its own time.
        (("in", QUEUED), ("out", REMOVED), ("in", QUEUED_AGAIN), ("out", SECOND_REMOVAL)),
    ],
)
def test_the_removal_is_the_last_queue_event_before_the_reception(events: tuple[tuple[str, str], ...]) -> None:
    assert queue_removal.removal_time(_timeline(*events), RECEIVED) == REMOVED


def test_an_earlier_removal_is_not_taken_for_one_the_timeline_does_not_show_yet() -> None:
    data = _timeline(("in", QUEUED), ("out", REMOVED), ("in", QUEUED_AGAIN))
    assert queue_removal.removal_time(data, RECEIVED_SECOND) is None


@pytest.mark.parametrize("data", [None, {}, {"repository": None}, _timeline(), _timeline(("out", "not a time"))])
def test_an_unreadable_timeline_gives_no_time(data: Any) -> None:
    assert queue_removal.removal_time(data, RECEIVED) is None
    assert queue_removal.removal_time(_timeline(("out", REMOVED)), None) is None


async def test_the_dated_event_shows_the_real_time_and_a_window_holding_the_failing_run(monkeypatch) -> None:
    async def graphql(_client, _headers, _query, variables, **_kw):
        assert variables == {"owner": "acme", "name": "widget", "number": 7}
        return _timeline(("in", QUEUED), ("out", REMOVED), ("in", QUEUED_AGAIN)), None

    monkeypatch.setattr(queue_removal._common, "gh_graphql", graphql)
    dated = await queue_removal.date_queue_removal(_delivered(), "tok")
    assert dated is not None
    assert (dated.closed_at, dated.delivery_id, dated.head_sha) == (REMOVED, "d-1", SHA)
    note = refs_mod.dequeued_note([f"{REPO}#7"], dated, NOW, still_blocked=False)
    assert f") at {REMOVED}, so no closing" in note
    # The failing run started at 07:25Z.
    assert 'created="2026-12-28T00:29:51Z..2026-12-28T07:29:51Z"' in note


async def test_a_refused_timeline_read_gives_no_dated_event(monkeypatch) -> None:
    async def graphql(*_args, **_kw):
        return None, "Error: GitHub returned HTTP 502."

    monkeypatch.setattr(queue_removal._common, "gh_graphql", graphql)
    assert await queue_removal.date_queue_removal(_delivered(), "tok") is None


def test_a_removal_not_dated_says_when_it_was_reported() -> None:
    note = refs_mod.dequeued_note([f"{REPO}#7"], _delivered(), NOW, still_blocked=False)
    assert ") reported at 2026-12-28T07:29:53Z, so no closing" in note
    assert 'created="2026-12-28T00:29:53Z..2026-12-28T07:29:53Z"' in note


# -- One wake per removal -----------------------------------------------------------


@pytest.mark.parametrize(
    ("first_at", "second_at"),
    [
        (REMOVED, SECOND_REMOVAL),
        # A late delivery of the first removal is given the time of the second.
        (SECOND_REMOVAL, SECOND_REMOVAL),
        (SECOND_REMOVAL, REMOVED),
    ],
)
def test_two_removals_of_a_head_wake_twice_and_a_repeated_delivery_never(first_at: str, second_at: str) -> None:
    first = replace(_delivered("d-1"), closed_at=first_at)
    second = replace(_delivered("d-2"), closed_at=second_at)
    # The first delivery sent again after the second removal, and given its time.
    again = replace(first, closed_at=SECOND_REMOVAL, received_at=RECEIVED_SECOND)
    deliveries = [first, first, second, again, second]

    refs, bound = [_ref()], wipr.bind_pull_request({}, repo=REPO, number=7, head_sha=SHA)
    told, woken = [], []
    for event in deliveries:
        refs, removed = refs_mod.apply_dequeue_event(refs, event)
        bound, wakes = wipr.apply_pull_request_event(bound, event, NOW)
        told.append(len(removed))
        woken.append(len(wakes))
    assert told == woken == [1, 0, 1, 0, 0]


def test_the_deliveries_remembered_on_a_reference_are_bounded() -> None:
    refs = [_ref()]
    for n in range(30):
        refs, removed = refs_mod.apply_dequeue_event(refs, _delivered(f"d-{n}"))
        assert removed
    assert len(refs[0]["dequeued_deliveries"]) == refs_mod._MAX_DEQUEUE_DELIVERIES
    assert refs[0]["dequeued_deliveries"][-1] == "d-29"


@pytest.mark.parametrize("dated", [True, False])
def test_a_delivered_removal_read_again_by_the_poll_is_told_once(dated: bool) -> None:
    event = replace(_delivered(), closed_at=REMOVED) if dated else _delivered()
    refs, removed = refs_mod.apply_dequeue_event([_ref()], event)
    assert removed
    refs, removed = refs_mod.apply_dequeue_event(refs, _read(REMOVED))
    assert removed == []
    # A later removal no delivery reported is still told.
    refs, removed = refs_mod.apply_dequeue_event(refs, _read(SECOND_REMOVAL))
    assert removed
    # And its own delivery, coming late, is not a third one.
    late = replace(_delivered("d-2", RECEIVED_SECOND), closed_at=SECOND_REMOVAL)
    _, removed = refs_mod.apply_dequeue_event(refs, late)
    assert removed == []


# -- The read behind a delivery -----------------------------------------------------


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _query):
        return self

    def scalars(self):
        return self

    def all(self):
        return [uuid.UUID(int=1), uuid.UUID(int=2)]


@pytest.fixture
def reads(monkeypatch) -> dict[str, Any]:
    import app.core.database as database

    state: dict[str, Any] = {"ids": [uuid.UUID(int=9)], "answer": None, "tokens": []}

    async def candidates(_db, _event):
        return state["ids"]

    async def token(_db, _provider, user_id):
        return f"tok-{user_id.int}"

    async def dater(event, tok):
        state["tokens"].append(tok)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"] and replace(event, closed_at=state["answer"])

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(refs_mod, "_candidate_ids", candidates)
    monkeypatch.setattr(wipr, "_candidate_ids", candidates)
    monkeypatch.setattr(refs_mod, "reference_token", token)
    monkeypatch.setattr(reference_state, "_QUEUE_REMOVAL_DATERS", {"github": dater})
    return state


async def test_one_answer_dates_the_removal(reads) -> None:
    reads["answer"] = REMOVED
    assert (await removals.date_delivered_removal(_delivered())).closed_at == REMOVED
    assert reads["tokens"] == ["tok-1"]


@pytest.mark.parametrize("answer", [None, RuntimeError("GitHub down"), TimeoutError()])
async def test_a_removal_that_cannot_be_dated_keeps_its_event(reads, answer: Exception | None) -> None:
    reads["answer"] = answer
    event = _delivered()
    assert await removals.date_delivered_removal(event) == event


async def test_a_removal_no_item_waits_for_reads_nothing(reads) -> None:
    reads["ids"] = []
    await removals.date_delivered_removal(_delivered())
    assert reads["tokens"] == []


# -- The route ----------------------------------------------------------------------


async def test_the_route_stamps_the_delivery_and_ignores_an_unsigned_removal(monkeypatch) -> None:
    from starlette.requests import Request

    from app.api.v1 import webhooks

    seen: list[PullRequestEvent] = []

    async def handle(event):
        seen.append(event)
        return {}

    monkeypatch.setattr(wipr, "handle_pull_request_event", handle)
    payload = {"reason": "FAILED_CHECKS", "repository": {"full_name": REPO}, "pull_request": {"number": 7}}
    request = Request({"type": "http", "headers": [(b"x-github-delivery", b"guid-1")]})
    delivery_id = webhooks._sender_delivery_id(request)

    monkeypatch.setattr(webhooks, "_signed_with_webhook_secret", lambda enc: False)
    await webhooks._route_pull_request_event("github", "pull_request.dequeued", payload, None, delivery_id=delivery_id)
    assert seen == []

    monkeypatch.setattr(webhooks, "_signed_with_webhook_secret", lambda enc: True)
    await webhooks._route_pull_request_event("github", "pull_request.dequeued", payload, "enc", delivery_id=delivery_id)
    assert seen[0].delivery_id == "guid-1"
    assert seen[0].received_at is not None and seen[0].closed_at == seen[0].received_at


def test_a_missing_or_oversized_delivery_id_is_none() -> None:
    from starlette.requests import Request

    from app.api.v1 import webhooks

    assert webhooks._sender_delivery_id(Request({"type": "http", "headers": []})) is None
    long = Request({"type": "http", "headers": [(b"x-github-delivery", b"x" * 201)]})
    assert webhooks._sender_delivery_id(long) is None
