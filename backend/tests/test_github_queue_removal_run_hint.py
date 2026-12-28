"""A merge queue removal on failed checks names where its failing queue run is read (#2155).

Gaps queue-eject-notice-no-run-id and dequeue-note-without-failing-run: the
wake and the surfaced note said "removed (failed_checks)" and nothing else, so
the owner listed workflow runs by hand (five listings in run 5eb976a8) to find
the merge group run that failed. Gap comment-attachments-xtm-assets-race:
parallel comments with attachments raced on the assets branch tip and the
loser answered an error.
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.github import attachments
from app.integrations.providers.github.pr_events import parse_github_pull_request_event, queue_run_hint
from app.integrations.providers.github.reference_state import dequeued_from_timeline
from app.integrations.pull_request_events import PullRequestEvent
from app.services import work_item_pull_requests as wipr
from app.services.work_item_blocked_refs import dequeued_note

REPO = "acme/widget"
SHA = "c" * 40
NOW = datetime(2026, 11, 25, 14, 30, tzinfo=UTC)
REMOVED_AT = "2026-11-25T13:35:00Z"


def _payload(reason: str) -> dict[str, Any]:
    return {
        "action": "dequeued",
        "reason": reason,
        "repository": {"full_name": "Acme/Widget"},
        "pull_request": {
            "number": 7,
            "merged": False,
            # Older than the removal: GitHub does not move it when a pull request leaves the queue (#7031).
            "updated_at": "2026-11-25T09:00:00Z",
            "html_url": "https://github.com/Acme/Widget/pull/7",
            "head": {"ref": "feat/x", "sha": SHA},
        },
    }


@pytest.mark.parametrize("reason", ["FAILED_CHECKS", "CI_FAILURE", "CI_TIMEOUT"])
def test_a_check_failure_removal_carries_the_read_of_its_queue_run(reason: str) -> None:
    event = parse_github_pull_request_event("pull_request.dequeued", _payload(reason), REMOVED_AT)
    assert event is not None
    hint = event.extra["queue_run_hint"]
    # No status filter: a run stopped at its first failed job reads cancelled, not failure (#6663).
    assert _call(hint) == {
        "repo": REPO,
        "event": "merge_group",
        "created": "2026-11-25T06:35:00Z..2026-11-25T13:35:00Z",
        "count": 100,
    }
    assert 'on a branch with "pr-7-" that reads failure or cancelled' in hint
    assert "list_github_workflow_jobs on its run_id" in hint
    assert "even in a cancelled run" in hint


@pytest.mark.parametrize("reason", ["MERGE_CONFLICT", "MANUAL", "BRANCH_PROTECTION_FAILURE"])
def test_a_removal_that_is_no_check_failure_carries_no_run_hint(reason: str) -> None:
    event = parse_github_pull_request_event("pull_request.dequeued", _payload(reason), REMOVED_AT)
    assert event is not None
    assert "queue_run_hint" not in event.extra
    assert queue_run_hint(REPO, 7, reason.lower(), REMOVED_AT) is None


def test_the_wake_and_the_surfaced_note_quote_the_run_hint() -> None:
    event = parse_github_pull_request_event("pull_request.dequeued", _payload("FAILED_CHECKS"), REMOVED_AT)
    assert event is not None
    bound = wipr.bind_pull_request({}, repo="Acme/Widget", number=7, head_branch="feat/x", head_sha=SHA)
    _, out = wipr.apply_pull_request_event(bound, event, NOW)
    (wake,) = [o for o in out if isinstance(o, wipr.CiCompleted)]
    assert wake.run_name is not None
    assert wake.run_name.startswith("merge queue: removed (failed_checks); the failing queue run: ")
    note = dequeued_note([f"{REPO}#7"], event, NOW, still_blocked=False)
    assert "(failed_checks; the failing queue run: list_github_workflow_runs(" in note


def _timeline_event(reason: str, created_at: str) -> PullRequestEvent:
    data = {
        "repository": {
            "pullRequest": {
                "state": "OPEN",
                "isInMergeQueue": False,
                "url": "https://github.com/Acme/Widget/pull/7",
                "headRefName": "feat/x",
                "headRefOid": SHA,
                "timelineItems": {"nodes": [{"createdAt": created_at, "reason": reason}]},
            }
        }
    }
    event = dequeued_from_timeline("Acme/Widget", 7, data)
    assert event is not None
    return event


@pytest.mark.parametrize("reason", ["FAILED_CHECKS", "CI_FAILURE", "CI_TIMEOUT"])
def test_a_removal_read_from_the_timeline_carries_the_same_run_hint(reason: str) -> None:
    delivered = parse_github_pull_request_event("pull_request.dequeued", _payload(reason), REMOVED_AT)
    assert delivered is not None
    read = _timeline_event(reason, REMOVED_AT)
    assert read.extra["queue_run_hint"] == delivered.extra["queue_run_hint"]


def _call(hint: str) -> dict[str, Any]:
    """The arguments of the list_github_workflow_runs call *hint* tells its reader to make."""
    source = re.search(r"list_github_workflow_runs\([^)]*\)", hint)
    assert source is not None
    call = ast.parse(source.group(), mode="eval").body
    assert isinstance(call, ast.Call)
    return {str(k.arg): ast.literal_eval(k.value) for k in call.keywords}


def _window(hint: str) -> tuple[datetime, datetime]:
    start, end = _call(hint)["created"].split("..")
    return datetime.fromisoformat(start), datetime.fromisoformat(end)


def test_the_window_ends_at_the_removal_and_covers_the_longest_queue_wait() -> None:
    hint = queue_run_hint(REPO, 7, "FAILED_CHECKS", REMOVED_AT)
    assert hint is not None
    start, end = _window(hint)
    assert end == datetime.fromisoformat(REMOVED_AT)
    # GitHub's longest check timeout of a merge queue: 360 minutes.
    assert end - start > timedelta(minutes=360)


def test_a_removal_just_after_midnight_covers_the_evening_before() -> None:
    event = _timeline_event("FAILED_CHECKS", "2026-12-26T00:04:00Z")
    start, end = _window(event.extra["queue_run_hint"])
    assert start < datetime(2026, 12, 25, 23, 40, tzinfo=UTC) < end


def test_an_offset_is_written_in_utc() -> None:
    hint = queue_run_hint(REPO, 7, "FAILED_CHECKS", "2026-12-26T01:04:00+01:00")
    assert hint is not None
    assert _call(hint)["created"].endswith("..2026-12-26T00:04:00Z")


@pytest.mark.parametrize("removed_at", [None, "", "not a time", "2026-11-25"])
def test_an_unknown_removal_time_leaves_a_valid_call_with_no_date_filter(removed_at: str | None) -> None:
    hint = queue_run_hint(REPO, 7, "FAILED_CHECKS", removed_at)
    assert hint is not None
    assert _call(hint) == {"repo": REPO, "event": "merge_group", "count": 100}


def test_a_timed_out_run_may_still_be_going() -> None:
    timed_out = queue_run_hint(REPO, 7, "CI_TIMEOUT", REMOVED_AT)
    failed = queue_run_hint(REPO, 7, "FAILED_CHECKS", REMOVED_AT)
    assert timed_out is not None and failed is not None
    assert timed_out.startswith("the queue run that timed out: ")
    assert "is still running" in timed_out
    assert "still running" not in failed


def test_a_moved_tip_refusal_is_told_apart_from_other_errors() -> None:
    assert attachments.tip_moved('Error: Expected branch to point to "abc" but it did not.')
    assert not attachments.tip_moved("Error: GitHub returned HTTP 403.")
    assert not attachments.tip_moved(None)


async def test_attachments_retry_on_the_new_tip_when_another_comment_moved_it(monkeypatch) -> None:
    tips = iter(["a" * 40, "b" * 40])
    sent: list[str] = []

    async def _tip(*_args: Any) -> tuple[str, None]:
        return next(tips), None

    async def _graphql(_client, _headers, _query, variables, **_kw):
        sent.append(variables["input"]["expectedHeadOid"])
        if len(sent) == 1:
            return None, 'Error: Expected branch to point to "' + "a" * 40 + '" but it did not.'
        return {"createCommitOnBranch": {"commit": {"oid": "d" * 40}}}, None

    async def _read(_ctx, _file_id, **_kw):
        return b"\x89PNG", "shot.png", "image/png"

    monkeypatch.setattr(attachments, "_assets_tip", _tip)
    monkeypatch.setattr(attachments._common, "gh_graphql", _graphql)
    monkeypatch.setattr(attachments, "read_pipe_file", _read)
    lines, err = await attachments.attach_files(object(), {}, "acme/widget", 7, ["f1"], object())
    assert err is None
    assert sent == ["a" * 40, "b" * 40]
    assert lines and ("d" * 40) in lines[0]
