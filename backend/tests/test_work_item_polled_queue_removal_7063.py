"""An item that names its pull request in its payload is told of a merge queue removal no delivery reported (#7063).

GitHub sends no CI event when its merge queue drops a pull request. Such an item
heard of it through the webhook delivery alone: one that never came left the item
blocked for good, its pull request green and not merged.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm.attributes import set_committed_value

import app.integrations.providers.github  # noqa: F401 - registers the readers
from app.integrations import reference_state
from app.integrations.providers.github import _common
from app.integrations.pull_request_events import PullRequestEvent
from app.models.work_item import WorkItem, stamp_blocked
from app.services import work_item_blocked_refs as refs_mod
from app.services import work_item_pull_requests as wipr

REPO = "acme/widget"
SHA = "a" * 40
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
BLOCKED = datetime(2026, 12, 28, 7, 25, 40, 500000, tzinfo=UTC)
REMOVED, SECOND_REMOVAL = "2026-12-28T07:29:51Z", "2026-12-28T07:41:00Z"
#: When the late delivery of the first removal came.
RECEIVED = "2026-12-28T07:58:00.120000+00:00"


def _removal(removed_at: str = REMOVED) -> PullRequestEvent:
    return PullRequestEvent(
        kind="dequeued", repo=REPO, pr_numbers=(7,), head_sha=SHA, conclusion="failed_checks", closed_at=removed_at
    )


def _delivery(delivery_id: str = "d-1", removed_at: str = REMOVED) -> PullRequestEvent:
    """A delivery; dated by its reception when *removed_at* is :data:`RECEIVED` (the time was not read)."""
    return replace(_removal(removed_at), delivery_id=delivery_id, received_at=RECEIVED)


def _payload(**ci: Any) -> dict[str, Any]:
    """The head's success was dispatched before the pull request was queued: the verdict owes nothing more."""
    payload = wipr.bind_pull_request({}, repo=REPO, number=7, head_sha=SHA, draft=False)
    runs = {"poll:checks": {"run_id": None, "status": "completed", "conclusion": "success"}}
    dispatched = [f"{SHA}:success:workflow:1"]
    payload["pull_requests"][0]["ci"] = {"head_sha": SHA, "runs": runs, "dispatched": dispatched, **ci}
    return payload


def _item(**fields: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": uuid.UUID(int=1),
        "status": "blocked",
        "blocked_on": None,
        "blocked_on_refs": None,
        "blocked_reason": "waits for its merge",
        "needs_human": None,
        "payload": _payload(),
        "claim_notes": [],
        "description": "",
        "blocked_at": BLOCKED,
        "last_activity_at": BLOCKED,
    }
    return SimpleNamespace(**{**base, **fields})


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self.rows

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None


class _Session:
    """The window answers every item, a locked read the one it names."""

    def __init__(self, items: list[Any]) -> None:
        self.items = items

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, stmt: Any) -> _Rows:
        named = [v for v in stmt.compile().params.values() if isinstance(v, uuid.UUID)]
        return _Rows([i for i in self.items if i.id in named] if named else list(self.items))

    async def commit(self) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import app.core.database as database

    state = {"head_sha": SHA, "draft": False, "conclusion": "success", "run_url": "u"}
    w = SimpleNamespace(items=[_item()], state=state, removal=_removal(), asked=[], woken=[])

    async def dispatch(item_id: uuid.UUID, done: wipr.CiCompleted, _now: datetime) -> str:
        w.woken.append((item_id, done.conclusion))
        next(i for i in w.items if i.id == item_id).status = "claimed"
        return "dispatched to 'inbox': run r1"

    async def token(_db: object, _provider: str, _user_id: object) -> str:
        return "tok"

    async def ci(_repo: str, _number: int, _token: str) -> dict[str, Any]:
        return dict(w.state)

    async def removal(repo: str, number: int, _token: str) -> PullRequestEvent | None:
        w.asked.append((repo, number))
        answer: PullRequestEvent | Exception | None = w.removal
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def poll() -> dict[str, Any]:
        wipr._ci_polled.clear()
        return await wipr.poll_pull_request_ci(NOW)

    async def deliver(event: PullRequestEvent) -> None:
        for item in w.items:
            await wipr._apply_to_item(item.id, event, NOW)

    monkeypatch.setattr(database, "async_session", lambda: _Session(w.items))
    monkeypatch.setattr(wipr, "_dispatch", dispatch)
    monkeypatch.setattr(wipr, "_ci_polled", {})
    monkeypatch.setattr(refs_mod, "reference_token", token)
    monkeypatch.setattr(reference_state, "_PULL_REQUEST_CI_READERS", {"github": ci})
    monkeypatch.setattr(reference_state, "_QUEUE_REMOVAL_READERS", {"github": removal}, raising=False)
    w.poll, w.deliver = poll, deliver
    return w


# -- The removal no delivery reported -------------------------------------------------


async def test_a_removal_with_no_delivery_wakes_the_item_once(world: SimpleNamespace) -> None:
    item = world.items[0]
    counts = await world.poll()
    assert world.woken == [(item.id, "dequeued")]
    assert counts["dispatched"] == 1
    assert "read live, no delivery had come; dispatched" in item.claim_notes[-1]["text"]
    # Blocked again, even with the time of the first block: the removal was told.
    item.status = "blocked"
    await world.poll()
    assert len(world.woken) == 1


@pytest.mark.parametrize("removed_at", [REMOVED, RECEIVED], ids=["dated", "time not read"])
async def test_the_late_delivery_of_a_removal_read_wakes_nothing(world: SimpleNamespace, removed_at: str) -> None:
    await world.poll()
    world.items[0].status = "blocked"
    await world.deliver(_delivery(removed_at=removed_at))
    # And the same delivery sent again.
    await world.deliver(_delivery(removed_at=removed_at))
    assert len(world.woken) == 1


@pytest.mark.parametrize("removed_at", [REMOVED, RECEIVED], ids=["dated", "time not read"])
async def test_a_removal_delivered_first_is_not_told_again_by_the_poll(world: SimpleNamespace, removed_at: str) -> None:
    await world.deliver(_delivery(removed_at=removed_at))
    world.items[0].status = "blocked"
    await world.poll()
    assert world.asked and len(world.woken) == 1


@pytest.mark.parametrize("late", [None, REMOVED, RECEIVED], ids=["no delivery", "dated", "time not read"])
async def test_a_second_removal_of_the_head_wakes_again(world: SimpleNamespace, late: str | None) -> None:
    await world.poll()
    world.items[0].status = "blocked"
    if late:
        await world.deliver(_delivery(removed_at=late))
    world.removal = _removal(SECOND_REMOVAL)
    await world.poll()
    assert [c for _, c in world.woken] == ["dequeued", "dequeued"]


async def test_a_delivered_second_removal_wakes_again_after_a_late_delivery_not_dated(world: SimpleNamespace) -> None:
    await world.poll()
    world.items[0].status = "blocked"
    await world.deliver(_delivery("d-1", RECEIVED))
    await world.deliver(_delivery("d-2", RECEIVED))
    assert len(world.woken) == 2


async def test_a_new_head_does_not_forget_the_removal_told(world: SimpleNamespace) -> None:
    await world.poll()
    world.items[0].status = "blocked"
    head = "b" * 40
    world.state.update(head_sha=head, conclusion=None)
    world.removal = replace(_removal(), head_sha=head)
    await world.poll()
    assert len(world.woken) == 1


# -- What wakes nothing ---------------------------------------------------------------


@pytest.mark.parametrize("conclusion", ["success", None])
async def test_no_queue_in_the_ci_read_proves_nothing(world: SimpleNamespace, conclusion: str | None) -> None:
    """The CI reader reads the queue of a green head only: the removal reader decides alone."""
    world.state["conclusion"] = conclusion
    world.removal = None  # queued, or put back in the queue
    await world.poll()
    assert world.asked == [(REPO, 7)] and world.woken == []
    world.removal = _removal()
    await world.poll()
    assert len(world.woken) == 1


async def test_a_pull_request_the_ci_read_says_is_queued_costs_no_read(world: SimpleNamespace) -> None:
    world.state["merge_queue"] = True
    await world.poll()
    assert world.asked == [] and world.woken == []


async def test_a_removal_before_the_block_wakes_nothing(world: SimpleNamespace) -> None:
    world.items[0].blocked_at = datetime(2026, 12, 28, 7, 35, tzinfo=UTC)
    await world.poll()
    assert world.asked and world.woken == []


async def test_a_note_written_after_the_removal_does_not_hide_it(world: SimpleNamespace) -> None:
    world.items[0].last_activity_at = datetime(2026, 12, 28, 7, 50, tzinfo=UTC)
    await world.poll()
    assert len(world.woken) == 1


async def test_an_item_blocked_before_the_time_was_recorded_is_compared_with_its_last_activity(
    world: SimpleNamespace,
) -> None:
    item = world.items[0]
    item.blocked_at, item.last_activity_at = None, datetime(2026, 12, 28, 7, 50, tzinfo=UTC)
    await world.poll()
    assert world.woken == []
    item.last_activity_at = BLOCKED
    await world.poll()
    assert len(world.woken) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"blocked_on": [str(uuid.UUID(int=5))]},
        {"blocked_on_refs": [{"repo": REPO, "kind": "pull_request", "number": 9, "release_on": "merged"}]},
    ],
)
async def test_an_item_read_for_its_snapshot_alone_is_not_dispatched(
    world: SimpleNamespace, fields: dict[str, Any]
) -> None:
    item = world.items[0] = _item(payload=_payload(runs={}), **fields)
    assert wipr.ci_snapshot_stale(item)
    await world.poll()
    assert wipr.ci_pending(item.payload["pull_requests"][0]) is False, "its snapshot is refreshed"
    assert world.asked == [] and world.woken == [] and item.status == "blocked"


async def test_an_item_blocked_on_something_else_since_the_read_is_left_alone(world: SimpleNamespace) -> None:
    item = world.items[0]
    item.blocked_on = [str(uuid.UUID(int=5))]
    assert await wipr._apply_to_item(item.id, _removal(), NOW, polled_removal=True) == []
    assert world.woken == [] and "dequeued_at" not in item.payload["pull_requests"][0]


async def test_a_new_verdict_dispatches_alone(world: SimpleNamespace) -> None:
    world.items[0].payload = _payload(dispatched=[])
    await world.poll()
    assert [c for _, c in world.woken] == ["success"] and world.asked == []


async def test_a_removal_that_cannot_be_read_wakes_nothing(world: SimpleNamespace) -> None:
    world.removal = RuntimeError("GitHub down")
    assert (await world.poll())["dispatched"] == 0


async def test_two_items_of_one_pull_request_cost_one_read(world: SimpleNamespace) -> None:
    world.items.append(_item())
    await world.poll()
    assert world.asked == [(REPO, 7)]
    assert {i for i, _ in world.woken} == {i.id for i in world.items}


# -- The reader and the time of the block ----------------------------------------------


async def test_the_github_reader_answers_the_timeline_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    pull: dict[str, Any] = {
        "state": "OPEN",
        "isInMergeQueue": False,
        "headRefOid": SHA,
        "timelineItems": {"nodes": [{"createdAt": REMOVED, "reason": "FAILED_CHECKS"}]},
    }

    async def graphql(_client: object, _headers: object, _query: str, variables: dict[str, Any], **_kw: Any) -> Any:
        assert variables == {"owner": "acme", "name": "widget", "number": 7}
        return {"repository": {"pullRequest": pull}}, None

    monkeypatch.setattr(_common, "gh_graphql", graphql)
    read = reference_state.queue_removal_readers()["github"]
    event = await read(REPO, 7, "tok")
    assert event is not None and (event.kind, event.closed_at, event.head_sha) == ("dequeued", REMOVED, SHA)
    pull["isInMergeQueue"] = True
    assert await read(REPO, 7, "tok") is None
    assert await read("not a repository", 7, "tok") is None


def test_the_time_of_the_block_follows_the_status_and_nothing_else() -> None:
    item = WorkItem(status="blocked")
    stamp_blocked(item, BLOCKED)
    assert item.blocked_at == BLOCKED
    set_committed_value(item, "status", "blocked")
    item.description = "a later note"
    stamp_blocked(item, NOW)
    assert item.blocked_at == BLOCKED
    item.status = "open"
    stamp_blocked(item, NOW)
    assert item.blocked_at is None


def test_a_time_left_by_an_earlier_block_is_replaced() -> None:
    """A bulk UPDATE reopens an item without the listener."""
    item = WorkItem(blocked_at=BLOCKED)
    set_committed_value(item, "status", "claimed")
    item.status = "blocked"
    stamp_blocked(item, NOW)
    assert item.blocked_at == NOW


@pytest.mark.parametrize(("ahead", "counts"), [(timedelta(seconds=-1), False), (timedelta(0), True)])
def test_a_removal_in_the_second_of_the_block_counts(ahead: timedelta, counts: bool) -> None:
    at = (BLOCKED.replace(microsecond=0) + ahead).isoformat()
    assert refs_mod.removal_since_blocked(_item(), at) is counts
