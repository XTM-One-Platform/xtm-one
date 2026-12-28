"""A ``workflow_run`` reference released by the end of a run, whatever its conclusion (#7018).

``release_on`` ``terminal`` releases the item on a failed, a cancelled or a successful
run, by the delivery, by the polling fallback and at the write that blocks it, and the
note names the conclusion. ``succeeded`` stays the default and is still released by a
success only. The runs are read through the GitHub reader on a faked API answer, so the
filters (completed, created after the time, the branch) are exercised end to end.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations import reference_state
from app.integrations.providers.github import reference_state as gh
from app.integrations.pull_request_events import PullRequestEvent
from app.services import work_item_blocked_refs as refs_mod
from app.services.work_item_blocked_refs import BlockedRefError, blocked_why, normalize_blocked_on_refs
from app.services.work_item_graph import _ref_satisfied

REPO = "xtm-one-platform/xtm-one"
AFTER = "2026-12-28T03:00:00Z"
NOW = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
ENDS = ["failure", "cancelled", "success"]


def _wf(**extra: Any) -> dict[str, Any]:
    return {
        "repo": REPO,
        "kind": "workflow_run",
        "workflow": "ci.yml",
        "after": AFTER,
        "release_on": "terminal",
        **extra,
    }


def _run(run_id: int = 9, conclusion: str | None = "failure", **extra: Any) -> dict[str, Any]:
    return {
        "id": run_id,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "html_url": f"https://x/{run_id}",
        "created_at": "2026-12-28T04:00:00Z",
        "updated_at": "2026-12-28T04:30:00Z",
        "head_branch": "main",
        **extra,
    }


# -- the reference ------------------------------------------------------------------


def test_terminal_is_kept_and_succeeded_stays_the_default() -> None:
    entry = {"repo": REPO, "kind": "workflow_run", "workflow": "ci.yml", "after": AFTER}
    assert normalize_blocked_on_refs([entry]) == [_wf(release_on="succeeded")]
    assert normalize_blocked_on_refs([{**entry, "release_on": "terminal"}]) == [_wf()]


def test_the_two_waits_on_one_workflow_are_two_references() -> None:
    assert len(normalize_blocked_on_refs([_wf(), _wf(release_on="succeeded"), _wf()])) == 2


def test_a_stored_reference_without_release_on_keeps_its_key() -> None:
    stored = _wf()
    del stored["release_on"]
    assert refs_mod._ref_key(stored) == refs_mod._ref_key(_wf(release_on="succeeded"))
    assert refs_mod._ref_key(stored) != refs_mod._ref_key(_wf())


def test_the_refusal_names_both_values() -> None:
    with pytest.raises(BlockedRefError, match=r"succeeded .* or terminal .* got 'completed'"):
        normalize_blocked_on_refs([_wf(release_on="completed")])
    with pytest.raises(BlockedRefError, match='kind "workflow_run" or "a2a_task"'):
        normalize_blocked_on_refs([{"repo": REPO, "kind": "pull_request", "number": 1, "release_on": "terminal"}])


def test_a_recorded_end_survives_a_rewrite_but_never_meets_a_wait_for_a_success() -> None:
    ended = _wf(state="ended", at="x", run_id=9, run_url="https://x/9", run_at=AFTER, run_conclusion="failure")
    assert normalize_blocked_on_refs([ended]) == [ended]
    assert _ref_satisfied(ended) and refs_mod.open_refs([ended]) == []
    (rewritten,) = normalize_blocked_on_refs([{**ended, "release_on": "succeeded"}])
    assert rewritten == _wf(release_on="succeeded")
    assert not _ref_satisfied(rewritten) and refs_mod.open_refs([rewritten]) == [rewritten]


def test_the_waits_for_line_says_the_end_of_a_run() -> None:
    item = SimpleNamespace(
        status="blocked",
        blocked_on=None,
        blocked_on_refs=[_wf(branch="main")],
        blocked_reason=None,
        needs_human=None,
        action_mode=None,
    )
    why = blocked_why(item)
    assert why is not None and why["text"] == f"Waits for: the end of a {REPO} ci.yml run on main after {AFTER}"


# -- the release --------------------------------------------------------------------


class _Resp:
    status_code = 200

    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Session:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, statement: Any) -> Any:
        item = self.store["item"]
        refs = list(item.blocked_on_refs or [])
        return SimpleNamespace(
            all=lambda: [(item.id, item.user_id, refs)],
            scalar_one_or_none=lambda: item,
            one_or_none=lambda: (item.user_id, item.status, refs),
        )

    async def commit(self) -> None:
        self.store["commits"] += 1


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """One item blocked on the end of a run, and a GitHub whose runs are ``world["runs"]``."""
    item = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status="blocked",
        blocked_on=None,
        blocked_on_refs=[_wf()],
        blocked_reason=None,
        needs_human=None,
        claim_notes=[],
        description="brief",
        not_before=None,
        claimed_by_agent_id=uuid.uuid4(),
        claimed_by_run_id=None,
        claimed_at=None,
        last_activity_at=None,
    )
    store: dict[str, Any] = {"item": item, "runs": [], "asked": [], "published": [], "commits": 0}

    async def request(_client: object, _method: str, url: str, *_a: object, **kwargs: Any) -> tuple[Any, None]:
        """GitHub's runs listing: its ``status`` filter (a conclusion or ``completed``) and its ``branch``."""
        params = kwargs["params"]
        store["asked"].append(params)
        wanted, branch = params["status"], params.get("branch")
        runs = [
            r for r in store["runs"] if wanted in (r["status"], r["conclusion"]) and branch in (None, r["head_branch"])
        ]
        # Never empty: the reader would then read the workflow file for its triggers.
        older = _run(1, wanted if wanted == "success" else "failure", created_at="2026-12-01T00:00:00Z")
        return _Resp({"workflow_runs": [*runs, older]}), None

    @contextlib.asynccontextmanager
    async def client(**_k: object) -> AsyncIterator[object]:
        yield object()

    async def token(db: Any, provider: str, user_id: Any) -> str:
        return "tok"

    async def published(item_id: Any, note: str, run: dict[str, Any], matched: list[Any]) -> None:
        store["published"].append((note, run, matched))

    import app.core.database as database

    monkeypatch.setattr("app.integrations.providers.github._common.safe_request", request)
    monkeypatch.setattr(gh, "egress_client", client)
    monkeypatch.setattr(database, "async_session", lambda: _Session(store))
    monkeypatch.setattr(refs_mod, "reference_token", token)
    monkeypatch.setattr(refs_mod, "_publish_workflow_run", published)
    monkeypatch.setattr(refs_mod, "_last_polled", {})
    monkeypatch.setattr(refs_mod, "_budget_skipped", set())
    monkeypatch.setattr(reference_state, "_READERS", {})
    monkeypatch.setattr(reference_state, "_WORKFLOW_RUN_READERS", {"github": gh.read_first_workflow_run})
    return store


async def _by_delivery(world: dict[str, Any]) -> dict[str, Any]:
    """The ``workflow_run`` completed delivery of the newest run of the world."""
    run = world["runs"][-1]
    event = PullRequestEvent(
        kind="ci",
        repo=REPO,
        head_branch=run["head_branch"],
        run_key="workflow:42",
        run_id=run["id"],
        status="completed",
        conclusion=run.get("delivered") or run["conclusion"],
        extra={"workflow_file": "ci.yml"},
    )
    return await refs_mod.release_from_workflow_run_delivery(event)


async def _by_polling(world: dict[str, Any]) -> dict[str, Any]:
    return await refs_mod.poll_blocked_on_refs(NOW)


async def _at_the_write(world: dict[str, Any]) -> dict[str, Any]:
    return await refs_mod.check_item_workflow_runs(world["item"].id)


PATHS = pytest.mark.parametrize("path", [_by_delivery, _by_polling, _at_the_write])


@PATHS
@pytest.mark.parametrize("conclusion", ENDS)
async def test_any_end_releases_the_item_and_the_note_names_it(
    world: dict[str, Any], path: Any, conclusion: str
) -> None:
    world["runs"] = [_run(9, conclusion)]
    counts = await path(world)
    item = world["item"]
    assert counts["released"] == 1 and item.status == "open" and item.blocked_on_refs is None
    assert item.description.startswith(
        f"released: the end of a {REPO} ci.yml run after {AFTER}: run 9 (https://x/9) "
        f"ended: {conclusion} at 2026-12-28T04:30:00Z"
    )
    assert world["published"][0][1]["conclusion"] == conclusion


@PATHS
@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
async def test_a_wait_for_a_success_is_never_released_by_another_end(
    world: dict[str, Any], path: Any, conclusion: str
) -> None:
    world["item"].blocked_on_refs = [_wf(release_on="succeeded")]
    world["runs"] = [_run(9, conclusion)]
    counts = await path(world)
    assert counts["released"] == 0 and world["item"].status == "blocked" and world["commits"] == 0


@PATHS
@pytest.mark.parametrize("extra", [{"head_branch": "feat/x"}, {"created_at": "2026-12-28T02:59:59Z"}])
async def test_a_run_of_another_branch_or_created_before_the_time_releases_nothing(
    world: dict[str, Any], path: Any, extra: dict[str, str]
) -> None:
    world["item"].blocked_on_refs = [_wf(branch="main")]
    world["runs"] = [_run(9, "failure", **extra)]
    counts = await path(world)
    assert counts["released"] == 0 and world["item"].status == "blocked"


@PATHS
async def test_a_run_running_again_has_not_ended(world: dict[str, Any], path: Any) -> None:
    # Attempt 1 failed and attempt 2 runs: same id, same creation time, no conclusion. The late
    # delivery of attempt 1 is read back and releases nothing; the end of attempt 2 does.
    world["runs"] = [_run(9, None, run_attempt=2, delivered="failure")]
    assert (await path(world))["released"] == 0 and world["item"].status == "blocked"
    refs_mod._last_polled.clear()
    world["runs"] = [_run(9, "success", run_attempt=2)]
    assert (await path(world))["released"] == 1
    assert "run 9 (https://x/9) ended: success" in world["item"].description


async def test_the_first_run_to_end_after_the_time_is_the_one_reported(world: dict[str, Any]) -> None:
    world["runs"] = [
        _run(12, "success", created_at="2026-12-28T05:00:00Z"),
        _run(11, "cancelled", created_at="2026-12-28T04:10:00Z"),
        _run(10, None, created_at="2026-12-28T04:00:00Z"),
    ]
    await refs_mod.poll_blocked_on_refs(NOW)
    assert "run 11 (https://x/11) ended: cancelled" in world["item"].description


async def test_a_partial_release_records_the_end_and_its_conclusion(world: dict[str, Any]) -> None:
    item = world["item"]
    item.blocked_on_refs = [_wf(), {"repo": "o/r", "kind": "issue", "number": 3, "release_on": "closed"}]
    world["runs"] = [_run(9, "failure")]
    counts = await refs_mod.poll_blocked_on_refs(NOW)
    ref = item.blocked_on_refs[0]
    assert counts["noted"] == 1 and item.status == "blocked"
    assert ref["state"] == "ended" and ref["run_conclusion"] == "failure" and ref["run_id"] == 9
    assert refs_mod.open_refs(item.blocked_on_refs) == [item.blocked_on_refs[1]]


async def test_both_waits_on_one_run_are_read_apart(world: dict[str, Any]) -> None:
    item = world["item"]
    item.blocked_on_refs = [_wf(), _wf(release_on="succeeded")]
    world["runs"] = [_run(9, "failure")]
    await refs_mod.poll_blocked_on_refs(NOW)
    assert [p["status"] for p in world["asked"]] == ["completed", "success"]
    assert item.status == "blocked" and "state" not in item.blocked_on_refs[1]


async def test_the_released_event_carries_the_conclusion(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import platform_events, work_item

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Get(_Session):
        async def get(self, _model: Any, _id: Any) -> Any:
            return SimpleNamespace(id=_id)

    async def transition(*_a: Any, **_k: Any) -> None:
        return None

    async def publish(event: str, data: dict[str, Any]) -> None:
        sent.append((event, data))

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Get({}))
    monkeypatch.setattr(work_item, "publish_transition", transition)
    monkeypatch.setattr(platform_events, "work_item_data", lambda *_a, **_k: {})
    monkeypatch.setattr(platform_events, "publish", publish)
    run = {"id": 9, "url": "https://x/9", "conclusion": "failure"}
    await refs_mod._publish_workflow_run(uuid.uuid4(), "note", run, [_wf()])
    assert sent[0][0] == "work_item.released"
    assert sent[0][1]["released_by"]["conclusion"] == "failure"
