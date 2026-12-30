"""A late start event of an old commit never moves a work item back to it (#7405).

Two pushes whose CI overlaps: the owner is told each verdict of the live head
once, and never a verdict of a head the pull request has left.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import database
from app.integrations.pull_request_events import PullRequestEvent
from app.services import work_item_pull_requests as wipr

REPO = "acme/widget"
KEY = (REPO, 7)
OLD, NEW = "a" * 40, "b" * 40
NOW = datetime(2026, 12, 30, 11, 0, tzinfo=UTC)


def _run(
    sha: str, run_id: int, conclusion: str | None = None, *, name: str = "ci", attempt: int = 1, **extra: Any
) -> PullRequestEvent:
    """A workflow run of *sha*: in progress, or completed with *conclusion*."""
    return PullRequestEvent(
        kind="ci",
        repo=REPO,
        pr_numbers=(7,),
        head_sha=sha,
        run_key=f"workflow:{name}",
        run_id=run_id,
        run_name=name,
        run_attempt=attempt,
        status="completed" if conclusion else "in_progress",
        conclusion=conclusion,
        **extra,
    )


def _push(sha: str) -> PullRequestEvent:
    return PullRequestEvent(kind="head", repo=REPO, pr_numbers=(7,), head_sha=sha)


class _Session:
    def __init__(self, world: Any) -> None:
        self.world = world

    async def __aenter__(self) -> _Session:
        self.world.locked += 1
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        self.world.locked -= 1
        return False

    async def execute(self, _statement: object) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: self.world.row)

    async def commit(self) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An item blocked on the merge of its pull request; ``live`` is what the host answers for its head."""
    row = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status="blocked",
        payload={"pull_requests": [{"repo": REPO, "number": 7, "state": "open", "head_sha": OLD}]},
        claim_notes=[],
        claimed_by_run_id=None,
        last_activity_at=None,
        result=None,
        blocked_on=None,
        blocked_on_refs=[{"kind": "pull_request", "repo": REPO, "number": 7, "release_on": "merged_or_closed"}],
        needs_human=None,
        blocked_reason="WAITS FOR: the merge",
    )
    out: Any = SimpleNamespace(row=row, live=None, said=[], reads=0, locked=0)

    async def read(_bindings: object, _user_id: object) -> dict[tuple[str, int], dict[str, Any]]:
        assert out.locked == 0, "the live read holds the row lock"
        out.reads += 1
        return {KEY: out.live} if out.live else {}

    async def dispatch(_item_id: object, done: wipr.CiCompleted, _now: object) -> str:
        out.said.append((done.head_sha, done.conclusion))
        return "dispatched to 'Inbox': run 1"

    async def alive(_db: object, _item: object) -> bool:
        return True

    monkeypatch.setattr(database, "async_session", lambda: _Session(out))
    monkeypatch.setattr(wipr, "read_live_ci", read)
    monkeypatch.setattr(wipr, "_dispatch", dispatch)
    monkeypatch.setattr(wipr, "_holder_alive", alive)
    return out


async def _deliver(world: Any, *events: PullRequestEvent) -> list[tuple[str, str]]:
    for event in events:
        await wipr._apply_to_item(world.row.id, event, NOW)
    said: list[tuple[str, str]] = world.said
    return said


def _live(sha: str, conclusion: str | None) -> dict[str, Any]:
    return {"head_sha": sha, "conclusion": conclusion, "run_url": "https://x/live"}


def _binding(world: Any) -> dict[str, Any]:
    return wipr.pull_request_bindings(world.row.payload)[0]


# -- the order is told by the run ids of one workflow --------------------------------------


async def test_a_late_start_of_the_old_head_is_ignored(world: Any) -> None:
    said = await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 2, "success"), _run(OLD, 1))
    assert _binding(world)["head_sha"] == NEW
    assert await _deliver(world, _run(OLD, 1, "success")) == said == [(NEW, "success")]
    assert _binding(world)["head_sha"] == NEW
    assert world.reads == 0


async def test_a_newer_run_moves_the_head_and_clears_its_ci(world: Any) -> None:
    await _deliver(world, _run(OLD, 1), _run(OLD, 1, "success"), _run(NEW, 2))
    binding = _binding(world)
    assert binding["head_sha"] == NEW
    assert set(binding["ci"]) == {"head_sha", "runs"} and binding["ci"]["runs"]["workflow:ci"]["run_id"] == 2
    assert world.reads == 0


@pytest.mark.parametrize("old_ends", ["success", "cancelled"])
async def test_the_red_of_the_new_head_is_not_lost(world: Any, old_ends: str) -> None:
    world.live = _live(NEW, "failure")
    events = (_run(OLD, 1), _run(NEW, 2), _run(OLD, 1), _run(NEW, 2, "failure"), _run(OLD, 1, old_ends))
    assert await _deliver(world, *events) == [(NEW, "failure")]


async def test_a_rerun_on_the_current_head_still_wakes(world: Any) -> None:
    events = (_run(NEW, 2), _run(NEW, 2, "success"), _run(NEW, 2, attempt=2), _run(NEW, 2, "success", attempt=2))
    assert await _deliver(world, _run(OLD, 1), *events) == [(NEW, "success"), (NEW, "success")]
    assert world.reads == 0


def test_the_ids_of_two_sources_are_never_compared() -> None:
    ci = {"head_sha": NEW, "runs": {"check_suite:9": {"run_id": 900}}}
    moved = wipr._ci_on_other_head(ci, NEW, OLD, _run(OLD, 1))
    assert moved is not None and moved["other_heads"] == {NEW: ci}


# -- the order is unknown: the live head is read -------------------------------------------


@pytest.mark.parametrize("old_ends", ["success", "failure", "cancelled"])
async def test_a_workflow_unknown_on_the_new_head_starts_no_run(world: Any, old_ends: str) -> None:
    world.live = _live(NEW, "success")
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 2, "success"))
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, old_ends, name="e2e"))
    # Told green already: nothing more is told, and the head is the live one with its own CI.
    assert await _deliver(world, *late) == [(NEW, "success")]
    binding = _binding(world)
    assert binding["head_sha"] == NEW and set(binding["ci"]["runs"]) == {"workflow:ci"}
    assert "other_heads" not in binding["ci"] and world.reads == 1


@pytest.mark.parametrize("old_ends", ["success", "cancelled"])
async def test_a_red_that_ended_in_between_is_told_once(world: Any, old_ends: str) -> None:
    world.live = _live(NEW, "failure")
    late = (_run(OLD, 3, name="e2e"), _run(NEW, 2, "failure"), _run(OLD, 3, old_ends, name="e2e"))
    assert await _deliver(world, _run(OLD, 1), _run(NEW, 2), *late) == [(NEW, "failure")]
    assert _binding(world)["head_sha"] == NEW


@pytest.mark.parametrize("verdict", ["success", "failure"])
async def test_a_verdict_read_live_before_its_delivery_is_told_once(world: Any, verdict: str) -> None:
    world.live = _live(NEW, verdict)
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, "success", name="e2e"), _run(NEW, 2, verdict))
    assert await _deliver(world, _run(OLD, 1), _run(NEW, 2), *late) == [(NEW, verdict)]


async def test_a_red_nobody_could_read_is_told_at_the_next_read(world: Any) -> None:
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(OLD, 3, name="e2e"), _run(NEW, 2, "failure"))
    assert world.said == []
    world.live = _live(NEW, "failure")
    assert await _deliver(world, _run(OLD, 3, "success", name="e2e")) == [(NEW, "failure")]


async def test_the_ci_of_the_new_head_still_running_is_told_when_it_ends(world: Any) -> None:
    world.live = _live(NEW, None)
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, "success", name="e2e"))
    assert await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 4, name="lint"), *late) == []
    # Both runs of the new head are still known: the first one that ends decides nothing alone.
    assert await _deliver(world, _run(NEW, 4, "success", name="lint")) == []
    assert await _deliver(world, _run(NEW, 2, "success")) == [(NEW, "success")]


async def test_a_live_head_the_item_never_saw(world: Any) -> None:
    world.live = _live("c" * 40, "failure")
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, "success", name="e2e"))
    assert await _deliver(world, _run(OLD, 1), _run(NEW, 2), *late) == [("c" * 40, "failure")]


async def test_an_unreadable_head_dispatches_as_delivered(world: Any) -> None:
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, "success", name="e2e"))
    assert await _deliver(world, _run(OLD, 1), _run(NEW, 2), *late) == [(OLD, "success")]


@pytest.mark.parametrize("live", ["success", "failure", None])
async def test_a_holding_run_is_never_told_a_left_head(world: Any, live: str | None) -> None:
    world.row.status = "in_progress"
    world.live = _live(NEW, live)
    late = (_run(OLD, 3, name="e2e"), _run(OLD, 3, "success", name="e2e"))
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), *late)
    notes = " ".join(n["text"] for n in world.row.claim_notes)
    assert OLD[:12] not in notes and notes.count(NEW[:12]) == (1 if live else 0)
    assert _binding(world)["ci"].get("told_holder") == live


async def test_a_new_run_waits_for_no_read_once_the_push_is_received(world: Any) -> None:
    # The first run of the head comes before its push event, on a pull request with no run known.
    said = await _deliver(world, _run(NEW, 2), _push(NEW), _run(NEW, 2, "success"))
    assert said == [(NEW, "success")] and world.reads == 0


# -- a force push back to an earlier commit ------------------------------------------------


@pytest.mark.parametrize("pushed", [True, False])
async def test_a_push_back_to_an_earlier_commit_is_told_again(world: Any, pushed: bool) -> None:
    world.live = _live(OLD, "success")
    first = (_run(OLD, 1), _run(OLD, 1, "success"), _run(NEW, 2), _run(NEW, 2, "success"))
    back = (*((_push(OLD),) if pushed else ()), _run(OLD, 3), _run(OLD, 3, "success"))
    assert await _deliver(world, *first, *back) == [(OLD, "success"), (NEW, "success"), (OLD, "success")]
    assert world.reads == 0


async def test_a_push_back_whose_order_was_unknown_is_told_again(world: Any) -> None:
    world.live = _live(OLD, "success")
    first = (_run(OLD, 1), _run(OLD, 1, "success"), _run(NEW, 2, name="e2e"))
    assert await _deliver(world, *first, _run(OLD, 3), _run(OLD, 3, "success")) == [(OLD, "success")] * 2


# -- the other readers of the live head ----------------------------------------------------


async def _doubted(world: Any) -> dict[str, Any]:
    """The item on the old head again, the new one told green before."""
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 2, "success"), _run(OLD, 3, name="e2e"))
    assert _binding(world)["head_sha"] == OLD
    payload: dict[str, Any] = world.row.payload
    return payload


async def test_the_poll_and_the_run_end_do_not_tell_it_again(world: Any) -> None:
    payload = await _doubted(world)
    polled, done = wipr.apply_polled_ci(payload, repo=REPO, number=7, state=_live(NEW, "success"))
    assert done is None and wipr.pull_request_bindings(polled)[0]["head_sha"] == NEW
    settled, _, decided = wipr.refresh_open_from_live(payload, {KEY: _live(NEW, "success")})
    assert decided == set() and "other_heads" not in wipr.pull_request_bindings(settled)[0]["ci"]


async def test_the_run_end_tells_a_verdict_recorded_and_never_told(world: Any) -> None:
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(OLD, 3, name="e2e"), _run(NEW, 2, "failure"))
    _, _, decided = wipr.refresh_open_from_live(world.row.payload, {KEY: _live(NEW, "failure")})
    assert decided == {KEY}


# -- the run records the head it just pushed, before the push event ------------------------


def _bind(world: Any, sha: str) -> None:
    """The run holding the item names the pull request again, on the commit it just made."""
    world.row.payload = wipr.bind_pull_request(world.row.payload, repo=REPO, number=7, head_sha=sha)


def _small(sha: str) -> PullRequestEvent:
    """A run of the base's own workflow that passed: it never makes a head green alone."""
    return _run(sha, 9, "success", name="labels", advisory=True)


@pytest.mark.parametrize("old_ends", ["success", "failure"])
async def test_the_ci_of_the_old_head_is_not_counted_for_the_recorded_one(world: Any, old_ends: str) -> None:
    await _deliver(world, _run(OLD, 1), _run(OLD, 1, old_ends))
    _bind(world, NEW)
    assert await _deliver(world, _push(NEW), _small(NEW)) == [(OLD, old_ends)]
    assert set(_binding(world)["ci"]["runs"]) == {"workflow:labels"}
    assert await _deliver(world, _run(NEW, 2), _run(NEW, 2, "failure")) == [(OLD, old_ends), (NEW, "failure")]


@pytest.mark.parametrize("old_ends", ["success", "failure"])
async def test_a_push_repairs_a_record_whose_two_heads_differ(world: Any, old_ends: str) -> None:
    # Written before the CI moved with the recorded head.
    await _deliver(world, _run(OLD, 1), _run(OLD, 1, old_ends))
    world.row.payload["pull_requests"][0]["head_sha"] = NEW
    assert await _deliver(world, _push(NEW), _small(NEW)) == [(OLD, old_ends)]
    assert _binding(world)["ci"]["head_sha"] == NEW and set(_binding(world)["ci"]["runs"]) == {"workflow:labels"}


@pytest.mark.parametrize("old_ends", ["success", "failure"])
async def test_the_old_head_ending_before_the_push_event_is_not_told(world: Any, old_ends: str) -> None:
    await _deliver(world, _run(OLD, 1))
    _bind(world, NEW)
    assert await _deliver(world, _run(OLD, 1, old_ends), _push(NEW)) == []
    assert await _deliver(world, _run(NEW, 2), _run(NEW, 2, "success")) == [(NEW, "success")]


@pytest.mark.parametrize("verdict", ["success", "failure"])
async def test_the_new_head_ending_before_its_push_event_is_told_once(world: Any, verdict: str) -> None:
    await _deliver(world, _run(OLD, 1))
    _bind(world, NEW)
    assert await _deliver(world, _run(NEW, 2, verdict), _push(NEW)) == [(NEW, verdict)]
    assert _binding(world)["ci"]["runs"]["workflow:ci"]["run_id"] == 2


@pytest.mark.parametrize("old_ends", ["success", "failure"])
async def test_the_run_that_recorded_the_new_head_is_not_told_the_old_one(world: Any, old_ends: str) -> None:
    world.row.status = "in_progress"
    await _deliver(world, _run(OLD, 1))
    _bind(world, NEW)
    await _deliver(world, _run(OLD, 1, old_ends), _push(NEW), _run(NEW, 2), _run(NEW, 2, "success"))
    notes = " ".join(n["text"] for n in world.row.claim_notes)
    assert OLD[:12] not in notes and notes.count(NEW[:12]) == 1


@pytest.mark.parametrize("doubted", [True, False])
async def test_the_ci_of_the_new_head_started_before_it_is_recorded_is_kept(world: Any, doubted: bool) -> None:
    late = (_run(OLD, 3, name="e2e"),) if doubted else ()
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 4, name="lint"), *late)
    _bind(world, NEW)
    assert set(_binding(world)["ci"]["runs"]) == {"workflow:ci", "workflow:lint"}
    assert await _deliver(world, _push(NEW), _run(NEW, 4, "success", name="lint")) == []
    assert await _deliver(world, _run(NEW, 2, "success")) == [(NEW, "success")]


async def test_recording_the_same_head_again_keeps_its_ci(world: Any) -> None:
    await _deliver(world, _run(OLD, 1), _run(OLD, 1, "success"))
    before = _binding(world)["ci"]
    _bind(world, OLD)
    assert _binding(world)["ci"] == before


async def test_the_ci_received_before_the_push_is_kept_after_a_late_start_of_the_old_head(world: Any) -> None:
    await _deliver(world, _run(OLD, 1), _run(NEW, 2), _run(NEW, 4, name="lint"), _run(OLD, 3, name="e2e"))
    await _deliver(world, _run(NEW, 2, "success"), _push(NEW))
    assert set(_binding(world)["ci"]["runs"]) == {"workflow:ci", "workflow:lint"}
    assert await _deliver(world, _run(NEW, 4, "success", name="lint")) == [(NEW, "success")]


async def test_a_red_told_before_the_push_event_never_turns_green_after_it(world: Any) -> None:
    first = (_run(OLD, 1), _run(NEW, 2), _run(NEW, 4, name="lint"), _run(NEW, 2, "failure"))
    await _deliver(world, *first, _run(OLD, 3, name="e2e"), _push(NEW), _run(NEW, 4, "success", name="lint"))
    assert set(world.said) == {(NEW, "failure")}


async def test_a_push_back_to_a_commit_kept_aside_is_told_again(world: Any) -> None:
    first = (_run(OLD, 1), _run(OLD, 1, "success"), _run(NEW, 2, name="e2e"))
    back = (_push(OLD), _run(OLD, 3), _run(OLD, 3, "success"))
    assert await _deliver(world, *first, *back) == [(OLD, "success")] * 2


# -- a late start event of a run that ended ------------------------------------------------


@pytest.mark.parametrize("ends", ["success", "skipped"])
async def test_a_late_start_of_an_ended_run_does_not_hide_the_green(world: Any, ends: str) -> None:
    _bind(world, NEW)
    e2e = (_run(NEW, 3, ends, name="e2e"), _run(NEW, 3, name="e2e"))
    said = await _deliver(world, _push(NEW), _run(NEW, 2), *e2e, _run(NEW, 2, "success"))
    assert said == [(NEW, "success")]
    assert _binding(world)["ci"]["runs"]["workflow:e2e"]["conclusion"] == ends


@pytest.mark.parametrize(("run_id", "attempt"), [(3, 2), (5, 1)])
async def test_a_new_attempt_or_a_new_run_reopens_an_ended_one(world: Any, run_id: int, attempt: int) -> None:
    again = _run(NEW, run_id, name="e2e", attempt=attempt)
    await _deliver(world, _push(NEW), _run(NEW, 3, "success", name="e2e"), again)
    assert wipr.ci_pending(_binding(world))
    said = await _deliver(world, replace(again, status="completed", conclusion="failure"))
    assert said == [(NEW, "success"), (NEW, "failure")]


async def test_a_check_suite_requested_again_is_reopened(world: Any) -> None:
    # A suite keeps its id and names no attempt: its new start is a real one.
    def suite(conclusion: str | None = None) -> PullRequestEvent:
        return replace(_run(NEW, 8, conclusion, name="scan", advisory=True), run_attempt=None)

    await _deliver(world, _push(NEW), _run(NEW, 2), suite("success"), suite(), _run(NEW, 2, "success"))
    assert world.said == []
    assert await _deliver(world, suite("success")) == [(NEW, "success")]
