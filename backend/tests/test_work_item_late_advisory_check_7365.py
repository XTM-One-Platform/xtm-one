"""A late advisory check on a head already dispatched green starts no second run (#7365).

A third-party check suite that passes after the owner was told green adds
nothing, unless it carries a check the base branch requires. A green that
follows a dispatched red always wakes the owner, once.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.integrations import reference_state as seam
from app.integrations.providers.github import reference_state as rs
from app.integrations.providers.github.pr_events import parse_github_pull_request_event
from app.integrations.pull_request_events import PullRequestEvent
from app.services import work_item_blocked_refs as refs
from app.services import work_item_pull_requests as wipr

REPO = "acme/widget"
SHA = "a" * 40
NOW = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
SUITE = 900
SUITE_KEY = "check_suite:254"


def _event(key: str, status: str, conclusion: str | None, run_id: int, **extra: Any) -> PullRequestEvent:
    return PullRequestEvent(
        kind="ci",
        repo=REPO,
        pr_numbers=(7,),
        head_sha=SHA,
        run_key=key,
        run_id=run_id,
        run_name=key,
        status=status,
        conclusion=conclusion,
        **extra,
    )


def _ci(conclusion: str = "success", *, name: str = "ci", run_id: int = 1, attempt: int = 1) -> PullRequestEvent:
    return _event(f"workflow:{name}", "completed", conclusion, run_id, run_attempt=attempt)


def _suite(
    conclusion: str | None = "success", *, status: str = "completed", suite: int | None = SUITE
) -> PullRequestEvent:
    return _event(SUITE_KEY, status, conclusion, SUITE, advisory=True, suite_id=suite)


def _bound(ci: dict[str, Any] | None = None) -> dict[str, Any]:
    binding: dict[str, Any] = {"repo": REPO, "number": 7, "state": "open", "head_sha": SHA}
    return {"pull_requests": [{**binding, **({"ci": ci} if ci else {})}]}


def _play(payload: dict[str, Any], *events: PullRequestEvent, optional: bool = True) -> tuple[Any, list[str]]:
    """The conclusions *events* dispatch, the late suite read as optional (or as unreadable / required)."""
    said: list[str] = []
    suites = {(REPO, 7): frozenset({SUITE})} if optional else None
    for event in events:
        payload, outcomes = wipr.apply_pull_request_event(payload, event, NOW, suites)
        said += [o.conclusion for o in outcomes if isinstance(o, wipr.CiCompleted)]
    return payload, said


def _recorded(payload: dict[str, Any]) -> dict[str, Any]:
    ci: dict[str, Any] = wipr.pull_request_bindings(payload)[0]["ci"]
    return ci


# -- the sequences of the issue ------------------------------------------------------------


def test_a_late_advisory_success_is_recorded_and_dropped() -> None:
    payload, said = _play(_bound(), _ci(), _suite())
    assert said == ["success"]
    ci = _recorded(payload)
    assert ci["dropped"] == 1 and len(ci["dispatched"]) == 1
    assert ci["runs"][SUITE_KEY]["conclusion"] == "success"


def test_a_late_workflow_of_the_head_still_wakes() -> None:
    assert _play(_bound(), _ci(), _ci(name="e2e", run_id=2))[1] == ["success", "success"]
    # Also when an advisory suite was dropped in between, or ends last.
    assert _play(_bound(), _ci(), _suite(), _ci(name="e2e", run_id=2))[1] == ["success", "success"]
    started = _event("workflow:e2e", "in_progress", None, 2)
    assert _play(_bound(), _ci(), started, _ci(name="e2e", run_id=2), _suite())[1] == ["success", "success"]


def test_an_own_workflow_that_ended_before_the_late_suite_is_told() -> None:
    suite_started = _suite(None, status="in_progress")
    said = _play(_bound(), _ci(), suite_started, _ci(name="e2e", run_id=2), _suite())[1]
    assert said == ["success", "success"]


def test_a_late_advisory_failure_is_a_failure() -> None:
    assert _play(_bound(), _ci(), _suite("failure"))[1] == ["success", "failure"]


def test_a_late_suite_not_read_as_optional_wakes() -> None:
    payload, said = _play(_bound(), _ci(), _suite(), optional=False)
    assert said == ["success", "success"]
    # Once: the same delivery again is a duplicate.
    assert _play(payload, _suite(), optional=False)[1] == []


def test_a_rerun_that_ends_green_wakes() -> None:
    assert _play(_bound(), _ci(), _ci(attempt=2))[1] == ["success", "success"]
    target = _event("workflow:deploy", "completed", "success", 3, advisory=True, suite_id=SUITE, run_attempt=2)
    assert _play(_bound(), _ci(), target)[1] == ["success", "success"]


def test_an_advisory_failure_then_its_success_wakes_twice() -> None:
    assert _play(_bound(), _ci(), _suite("failure"), _suite())[1] == ["success", "failure", "success"]


def test_the_green_after_a_red_is_told_when_the_suite_was_in_the_first_green() -> None:
    payload, said = _play(_bound(), _suite(), _ci(), _suite("failure"), _suite())
    assert said == ["success", "failure", "success"]
    # And only once.
    assert _play(payload, _suite(), _ci())[1] == []


def test_a_green_read_by_the_poll_then_a_late_suite() -> None:
    state = {"head_sha": SHA, "conclusion": "success", "check_id": 55}
    payload, done = wipr.apply_polled_ci(_bound(), repo=REPO, number=7, state=state)
    assert done is not None and ":success:poll:checks#55" in done.dispatch_key
    assert _play(payload, _suite())[1] == []


def test_a_suite_first_seen_running_then_passing() -> None:
    for status in ("queued", "in_progress"):
        assert _play(_bound(), _ci(), _suite(None, status=status), _suite())[1] == ["success"]


def test_the_first_green_wakes_whatever_came_before() -> None:
    assert _play(_bound(), _event("workflow:ci", "in_progress", None, 1), _suite(), _ci())[1] == ["success"]


# -- what is already stored, and the other writers of the dispatch keys --------------------


def test_the_keys_stored_before_the_upgrade_are_still_read() -> None:
    runs = {
        "workflow:ci": {"run_id": 1, "status": "completed", "conclusion": "success"},
        SUITE_KEY: {"run_id": SUITE, "status": "completed", "conclusion": "success", "advisory": True},
    }
    stored = {"head_sha": SHA, "runs": runs, "dispatched": [f"{SHA}:success:{SUITE_KEY},workflow:ci"]}
    assert _play(_bound(stored), _suite(), _ci(), optional=False)[1] == []


def test_a_run_that_names_no_suite_wakes() -> None:
    assert _play(_bound(), _ci(), _suite(suite=None))[1] == ["success", "success"]


def test_a_merge_queue_removal_is_no_verdict() -> None:
    payload, _ = _play(_bound(), _ci())
    ci = _recorded(payload)
    ci["dispatched"].append(f"{SHA}:dequeued:d1")
    assert _play(_bound(ci), _suite())[1] == []


def test_the_poll_tells_the_green_that_follows_a_red() -> None:
    payload, _ = _play(_bound(), _ci(), _suite("failure"))
    state = {"head_sha": SHA, "conclusion": "success"}
    payload, done = wipr.apply_polled_ci(payload, repo=REPO, number=7, state=state)
    assert done is not None and done.conclusion == "success"
    assert wipr.apply_polled_ci(payload, repo=REPO, number=7, state=state)[1] is None


def test_a_red_dispatched_as_green_counts_as_the_green_it_was() -> None:
    payload, outcomes = wipr.apply_pull_request_event(_bound(), _suite("failure"), NOW)
    [red] = outcomes
    assert isinstance(red, wipr.CiCompleted)
    state = {"head_sha": SHA, "conclusion": "success"}
    payload, _ = wipr.record_unconfirmed_failure(payload, red, state)
    assert _play(payload, _suite())[1] == []


def test_the_events_name_their_check_suite() -> None:
    repo = {"repository": {"full_name": REPO, "html_url": "https://x/r"}}
    suite = {"id": SUITE, "head_sha": SHA, "status": "completed", "conclusion": "success", "app": {"id": 254}}
    event = parse_github_pull_request_event("check_suite.completed", {**repo, "check_suite": suite})
    assert event is not None and event.advisory and event.suite_id == SUITE
    run = {"id": 1, "workflow_id": 2, "check_suite_id": 901, "head_sha": SHA, "event": "pull_request_target"}
    event = parse_github_pull_request_event("workflow_run.completed", {**repo, "workflow_run": run})
    assert event is not None and event.advisory and event.suite_id == 901


# -- one item, the live read included ------------------------------------------------------


class _Session:
    def __init__(self, row: Any) -> None:
        self.row = row

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, _statement: object) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)

    async def commit(self) -> None:
        return None


@pytest.fixture
def blocked(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An item blocked on the merge of its pull request, and what the reader answers."""
    row = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status="blocked",
        payload=_bound(),
        claim_notes=[],
        claimed_by_run_id=None,
        last_activity_at=None,
        result=None,
        blocked_on=None,
        blocked_on_refs=[{"kind": "pull_request", "repo": REPO, "number": 7, "release_on": "merged_or_closed"}],
        needs_human=None,
        blocked_reason="WAITS FOR: the merge",
    )
    world: Any = SimpleNamespace(row=row, required=False, reads=[], said=[], token="t")

    async def reader(repo: str, number: int, suites: frozenset[int], token: str) -> Any:
        world.reads.append((repo, number, suites, token))
        if isinstance(world.required, Exception):
            raise world.required
        return world.required

    async def token(*_a: object) -> Any:
        return world.token

    async def dispatch(_item_id: object, done: wipr.CiCompleted, _now: object) -> str:
        world.said.append(done.conclusion)
        return "dispatched to 'Inbox': run 1"

    async def confirm(done: wipr.CiCompleted, _user_id: object) -> tuple[Any, None, None]:
        return done, None, None

    monkeypatch.setattr(database, "async_session", lambda: _Session(row))
    monkeypatch.setattr(seam, "_REQUIRED_SUITE_READERS", {"host": reader})
    monkeypatch.setattr(refs, "reference_token", token)
    monkeypatch.setattr(wipr, "_dispatch", dispatch)
    monkeypatch.setattr(wipr, "confirm_failure_on_required", confirm)
    return world


async def _deliver(world: SimpleNamespace, *events: PullRequestEvent) -> Any:
    for event in events:
        await wipr._apply_to_item(world.row.id, event, NOW)
    return world.said


async def test_the_item_stays_blocked_on_an_optional_suite(blocked: SimpleNamespace) -> None:
    assert await _deliver(blocked, _ci()) == ["success"]
    assert blocked.reads == []
    notes = list(blocked.row.claim_notes)
    assert await _deliver(blocked, _suite()) == ["success"]
    assert blocked.reads == [(REPO, 7, frozenset({SUITE}), "t")]
    assert blocked.row.status == "blocked" and blocked.row.claim_notes == notes
    assert _recorded(blocked.row.payload)["dropped"] == 1


@pytest.mark.parametrize("answer", [True, None, RuntimeError("down")])
async def test_a_required_or_unreadable_suite_wakes_the_item(blocked: SimpleNamespace, answer: Any) -> None:
    blocked.required = answer
    assert await _deliver(blocked, _ci(), _suite()) == ["success", "success"]


async def test_no_credential_to_read_with_wakes_the_item(blocked: SimpleNamespace) -> None:
    blocked.token = None
    assert await _deliver(blocked, _ci(), _suite()) == ["success", "success"]
    assert blocked.reads == []


async def test_only_a_late_advisory_success_is_read(blocked: SimpleNamespace) -> None:
    said = await _deliver(blocked, _suite(), _ci(), _suite("failure"), _suite(), _ci(name="e2e", run_id=2))
    assert said == ["success", "failure", "success", "success"]
    assert blocked.reads == []


# -- the GitHub reader ---------------------------------------------------------------------


def _answer(*suites: tuple[int, int, list[bool]]) -> dict[str, Any]:
    nodes = [
        {"databaseId": i, "checkRuns": {"totalCount": total, "nodes": [{"isRequired": r} for r in required]}}
        for i, total, required in suites
    ]
    commit = {"commit": {"checkSuites": {"nodes": nodes}}}
    return {"repository": {"pullRequest": {"commits": {"nodes": [commit]}}}}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (_answer((SUITE, 2, [False, False]), (1, 1, [True])), False),
        (_answer((SUITE, 2, [False, True])), True),
        # Not wholly read, no check run yet, not on this head, or no answer at all.
        (_answer((SUITE, 80, [False])), None),
        (_answer((SUITE, 0, [])), None),
        (_answer((1, 1, [False])), None),
        ({"repository": None}, None),
        (None, None),
    ],
)
async def test_the_github_reader(monkeypatch: pytest.MonkeyPatch, data: Any, expected: bool | None) -> None:
    @contextlib.asynccontextmanager
    async def client(**_k: object) -> AsyncIterator[object]:
        yield object()

    async def graphql(
        _client: object, _headers: object, _query: str, variables: dict[str, Any], **_k: object
    ) -> tuple[Any, str | None]:
        assert variables == {"owner": "acme", "name": "widget", "number": 7}
        return data, None if data else "Error: unreadable"

    monkeypatch.setattr(rs, "egress_client", client)
    monkeypatch.setattr("app.integrations.providers.github._common.gh_graphql", graphql)
    assert await rs.read_required_suite(REPO, 7, frozenset({SUITE}), "t") is expected
