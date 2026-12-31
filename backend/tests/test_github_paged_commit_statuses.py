"""Every commit status and check run of a head is read, and a partial read never answers green (#7516).

GitHub pages the combined status by 100: a commit with 102 statuses, the only
failed one on page 2, read "all passed" in ``get_github_ci_status``, could read
``all_green`` in an event filter, and lost a required status in the work item
read. The fake below serves GitHub's pages, so each consumer is tested on what
it asks for.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.integrations.event_enrichment import EnrichmentError, PermanentEnrichmentError
from app.integrations.providers.github import build_tools, checks, event_enrichment, pr_states
from app.integrations.providers.github import reference_state as rs

SHA = "4b0a2779c5341b30ad775197c1c4e6af8b384f4e"
REPO = "acme/widget"
FACETS = frozenset({event_enrichment.CHECKS_FACET})


def _statuses(count: int, last: str = "success") -> list[dict[str, Any]]:
    """*count* passed statuses, the last one in state *last*."""
    states = ["success"] * (count - 1) + [last]
    return [
        {"context": f"ci/job-{i}", "state": state, "updated_at": "2024-12-01T10:00:00Z", "target_url": ""}
        for i, state in enumerate(states)
    ]


def _runs(count: int, last: str = "success") -> list[dict[str, Any]]:
    conclusions = ["success"] * (count - 1) + [last]
    return [
        {
            "id": i + 1,
            "name": f"check-{i}",
            "status": "completed",
            "conclusion": conclusion,
            "started_at": "2024-12-01T09:00:00Z",
            "completed_at": "2024-12-01T10:00:00Z",
            "html_url": f"https://github.com/{REPO}/runs/{i + 1}",
            "app": {"slug": "some-ci"},
            "head_sha": SHA,
        }
        for i, conclusion in enumerate(conclusions)
    ]


class FakeGitHub:
    """GitHub's paged REST answers for one head commit."""

    def __init__(
        self,
        statuses: list[dict[str, Any]],
        runs: list[dict[str, Any]] | None = None,
        *,
        required: list[str] | None = None,
        workflows: list[dict[str, Any]] | None = None,
        failing_page: int | None = None,
        state: str = "success",
    ) -> None:
        self.statuses = statuses
        self.runs = _runs(1) if runs is None else runs
        self.required = required or []
        self.workflows = workflows or []
        self.failing_page = failing_page
        self.state = state
        self.pages: list[tuple[str, int]] = []

    def asked(self, path: str) -> list[int]:
        return [page for name, page in self.pages if name == path]

    async def __call__(
        self, client: object, method: str, url: str, provider: str, action: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        parsed = httpx.URL(url)
        params = {**dict(parsed.params), **(kwargs.get("params") or {})}
        path = parsed.path
        page, size = int(params.get("page", 1)), int(params.get("per_page", 30))
        window = slice((page - 1) * size, page * size)
        if path.endswith("/status"):
            self.pages.append(("status", page))
            if page == self.failing_page:
                return None, "Error: 502 Bad Gateway"
            body: Any = {"state": self.state, "total_count": len(self.statuses), "statuses": self.statuses[window]}
        elif path.endswith("/check-runs"):
            self.pages.append(("check-runs", page))
            body = {"total_count": len(self.runs), "check_runs": self.runs[window]}
        elif path.endswith("/actions/runs"):
            body = {"total_count": len(self.workflows), "workflow_runs": self.workflows}
        elif "/rules/branches/" in path:
            contexts = [{"context": name} for name in self.required]
            body = [{"type": "required_status_checks", "parameters": {"required_status_checks": contexts}}]
        elif path.endswith("/pulls"):
            body = []
        elif path.endswith("/pulls/7"):
            body = {
                "number": 7,
                "title": "feat(x): change",
                "state": "open",
                "draft": True,
                "created_at": "2024-12-01T09:00:00Z",
                "updated_at": "2024-12-01T09:00:00Z",
                "html_url": f"https://github.com/{REPO}/pull/7",
                "user": {"login": "dev"},
                "head": {"sha": SHA, "ref": "feat/x"},
                "base": {"ref": "main"},
            }
        else:
            return None, "Error: 404 Not Found"
        return httpx.Response(200, json=body), None


Serve = Callable[[FakeGitHub], FakeGitHub]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Serve:
    @contextlib.asynccontextmanager
    async def client(**_kwargs: object) -> AsyncIterator[object]:
        yield object()

    def _serve(github: FakeGitHub) -> FakeGitHub:
        monkeypatch.setattr("app.integrations.providers.github._common.safe_request", github)
        monkeypatch.setattr(rs, "egress_client", client)
        return github

    return _serve


@pytest.fixture
def two_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page bound lowered to two pages: 200 of a head's statuses are read."""
    monkeypatch.setattr(checks, "_CI_MAX_PAGES", 2)


async def _tool(name: str, **arguments: Any) -> str:
    executor = MagicMock()
    build_tools("fake-token", executor)
    handlers = {call[0][0]: call[0][1] for call in executor.register.call_args_list}
    result = await handlers[name](**arguments)
    return result if isinstance(result, str) else str(result.content)


async def _head_checks() -> dict[str, Any]:
    payload = {
        "action": "completed",
        "repository": {"full_name": REPO},
        "check_suite": {"id": 1, "head_sha": SHA, "updated_at": "2024-12-01T10:00:00Z"},
    }
    facts = await event_enrichment.fetch("check_suite.completed", payload, "token", facets=FACETS)
    head: dict[str, Any] = facts["head"]["checks"]
    return head


# get_github_ci_status


@pytest.mark.asyncio
async def test_a_failed_status_on_page_two_is_a_failure_and_is_named(serve: Serve) -> None:
    github = serve(FakeGitHub(_statuses(102, "failure")))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "FAILURE" in text and "SUCCESS" not in text
    assert "102 passed, 1 failed" in text and "ci/job-101 [failure]" in text
    assert github.asked("status") == [1, 2]


@pytest.mark.asyncio
async def test_a_pending_status_on_page_two_is_pending(serve: Serve) -> None:
    serve(FakeGitHub(_statuses(102, "pending")))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "PENDING" in text and "Pending (1): ci/job-101" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 100])
async def test_a_hundred_statuses_or_fewer_are_one_request(serve: Serve, count: int) -> None:
    github = serve(FakeGitHub(_statuses(count) if count else []))
    assert "SUCCESS - all passed" in await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert github.asked("status") == [1]


@pytest.mark.asyncio
async def test_a_partial_read_is_said_and_is_not_a_success(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub(_statuses(250, "failure")))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "INCOMPLETE" in text and "SUCCESS" not in text and "GREEN" not in text
    assert "200 of 250 commit statuses" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "verdict"), [("failure", "FAILURE"), ("pending", "PENDING")])
async def test_a_known_failure_or_pending_wins_over_a_partial_read(
    serve: Serve, two_pages: None, state: str, verdict: str
) -> None:
    serve(FakeGitHub([*_statuses(1, state), *[{**s, "context": f"x/{s['context']}"} for s in _statuses(249)]]))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert verdict in text and "INCOMPLETE" not in text
    assert "200 of 250 commit statuses" in text


@pytest.mark.asyncio
async def test_a_running_workflow_wins_over_a_partial_read(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub(_statuses(250), workflows=[{"name": "E2E", "status": "queued"}]))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "PENDING" in text and "E2E" in text


@pytest.mark.asyncio
async def test_more_check_runs_than_the_bound_are_not_a_success(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub([], _runs(250)))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "INCOMPLETE" in text and "200 of 250 check runs" in text


@pytest.mark.asyncio
async def test_an_error_on_page_two_is_answered_as_the_error(serve: Serve) -> None:
    serve(FakeGitHub(_statuses(102), failing_page=2))
    assert await _tool("get_github_ci_status", repo=REPO, ref=SHA) == "Error: 502 Bad Gateway"
    assert await _tool("get_github_commit_status", repo=REPO, ref=SHA) == "Error: 502 Bad Gateway"


@pytest.mark.asyncio
async def test_a_status_missed_while_the_pages_shifted_is_a_partial_read(serve: Serve) -> None:
    # A status created between the two reads pushes the last of page 1 to page 2:
    # it is read twice and the new one never.
    statuses = _statuses(102)
    serve(FakeGitHub([*statuses[:100], statuses[99], *statuses[100:101]]))
    text = await _tool("get_github_ci_status", repo=REPO, ref=SHA)
    assert "INCOMPLETE" in text and "101 of 102 commit statuses" in text


def test_the_order_of_the_verdicts_on_a_partial_read() -> None:
    def verdict(stale: int = 0, **counts: int) -> str:
        return checks.ci_verdict(counts, partial=True, stale=stale)

    assert verdict(passed=3, failed=1, pending=1) == "failure"
    assert verdict(passed=3, pending=1) == "pending"
    # Stale optional checks alone read green on a whole read only.
    assert verdict(passed=3, pending=1, stale=1) == "pending"
    assert verdict(passed=3) == checks.INCOMPLETE
    assert verdict() == checks.INCOMPLETE
    assert checks.ci_verdict({"passed": 3}, conflict=True, partial=True) == "conflict"
    assert checks.ci_verdict({"passed": 3, "pending": 1}, stale=1) == checks.GREEN_STALE_OPTIONAL


# get_github_commit_status


@pytest.mark.asyncio
async def test_the_combined_status_lists_every_status(serve: Serve) -> None:
    github = serve(FakeGitHub(_statuses(102, "failure"), state="failure"))
    text = await _tool("get_github_commit_status", repo=REPO, ref=SHA)
    assert "FAILURE" in text and "Individual statuses (102):" in text
    assert text.count("ci/job-") == 102
    assert github.asked("status") == [1, 2]


@pytest.mark.asyncio
async def test_a_partial_combined_status_is_said_and_is_not_a_success(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub(_statuses(250)))
    text = await _tool("get_github_commit_status", repo=REPO, ref=SHA)
    assert "INCOMPLETE" in text and "SUCCESS" not in text and "200 of 250 commit statuses" in text


# get_github_pr


@pytest.mark.asyncio
async def test_the_pull_request_line_is_not_a_success_on_a_partial_read(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub(_statuses(250)))
    text = await _tool("get_github_pr", repo=REPO, number=7)
    assert "Checks on head: incomplete" in text and "200 of 250 commit statuses" in text


# list_github_pr_states


def _graphql(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    contexts = {
        "checkRunCountsByState": [{"state": "SUCCESS", "count": 1}],
        "statusContextCountsByState": [{"state": "SUCCESS", "count": 249}, {"state": state, "count": 1}],
    }
    node = {
        "number": 7,
        "title": "feat(x): change",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": SHA,
        "baseRefName": "main",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": contexts}}}]},
    }

    async def answer(*_args: object, **_kwargs: object) -> tuple[dict[str, Any], None]:
        return {"repository": {"pr7": node}}, None

    monkeypatch.setattr("app.integrations.providers.github._common.gh_graphql", answer)


@pytest.mark.asyncio
async def test_pr_states_never_answers_success_on_a_partial_reread(
    serve: Serve, two_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(FakeGitHub(_statuses(250, "failure")))
    _graphql(monkeypatch, "FAILURE")
    text = await _tool("list_github_pr_states", repo=REPO, numbers=[7])
    assert "checks incomplete (201 passed, 0 failed" in text and "200 of 250 commit statuses" in text


@pytest.mark.asyncio
async def test_pr_states_reads_the_running_workflows_of_a_partial_reread(
    serve: Serve, two_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(FakeGitHub(_statuses(250, "failure"), workflows=[{"name": "E2E", "status": "queued"}]))
    _graphql(monkeypatch, "FAILURE")
    assert "checks pending (" in await _tool("list_github_pr_states", repo=REPO, numbers=[7])


@pytest.mark.asyncio
async def test_pr_states_keeps_a_known_failure_on_a_partial_reread(
    serve: Serve, two_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(FakeGitHub([*reversed(_statuses(250, "failure"))]))
    _graphql(monkeypatch, "FAILURE")
    text = await _tool("list_github_pr_states", repo=REPO, numbers=[7])
    assert "checks failure (200 passed, 1 failed" in text and "200 of 250 commit statuses" in text


@pytest.mark.asyncio
async def test_pr_states_never_reads_stale_optional_green_on_a_partial_reread(
    serve: Serve, two_pages: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The required check passed and one optional status is pending for a month.
    statuses = [*reversed(_statuses(250, "pending"))]
    _graphql(monkeypatch, "PENDING")
    serve(FakeGitHub(statuses, required=["check-0"]))
    text = await _tool("list_github_pr_states", repo=REPO, numbers=[7])
    assert "checks pending (250 passed, 0 failed, 1 pending" in text
    monkeypatch.setattr(checks, "_CI_MAX_PAGES", 10)
    text = await _tool("list_github_pr_states", repo=REPO, numbers=[7])
    assert f"checks {checks.GREEN_STALE_OPTIONAL} (" in text


def test_the_pr_line_says_a_partial_reread() -> None:
    counts = {"passed": 5, "failed": 0, "pending": 0, "skipped": 0}
    line = pr_states.format_pr(7, {"state": "OPEN"}, latest=counts, partial="200 of 250 commit statuses read")
    assert "checks incomplete (" in line and "200 of 250 commit statuses read" in line


# The event enrichment


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failure", "pending"])
async def test_an_event_head_is_not_green_on_a_status_of_page_two(serve: Serve, state: str) -> None:
    github = serve(FakeGitHub(_statuses(102, state)))
    head = await _head_checks()
    assert head["all_green"] is False
    assert "status:ci/job-101" in [n["name"] for n in head["names"]]
    assert github.asked("status") == [1, 2]


@pytest.mark.asyncio
async def test_an_event_head_with_every_status_passed_is_green(serve: Serve) -> None:
    serve(FakeGitHub(_statuses(102)))
    assert (await _head_checks())["all_green"] is True


@pytest.mark.asyncio
async def test_an_event_read_fails_rather_than_answer_a_partial_state(serve: Serve, two_pages: None) -> None:
    serve(FakeGitHub(_statuses(250)))
    with pytest.raises(PermanentEnrichmentError, match="200 of 250 commit statuses"):
        await _head_checks()
    serve(FakeGitHub(_statuses(102), failing_page=2))
    with pytest.raises(EnrichmentError, match="502"):
        await _head_checks()


@pytest.mark.asyncio
async def test_statuses_that_moved_between_two_pages_are_read_again_later(serve: Serve) -> None:
    statuses = _statuses(102)
    serve(FakeGitHub([*statuses[:100], statuses[99], statuses[100]]))
    with pytest.raises(EnrichmentError) as raised:
        await _head_checks()
    assert not isinstance(raised.value, PermanentEnrichmentError)


# The work item read


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "conclusion"), [("success", "success"), ("failure", "failure"), ("pending", None)])
async def test_a_required_status_on_page_two_decides(serve: Serve, state: str, conclusion: str | None) -> None:
    serve(FakeGitHub(_statuses(102, state), required=["check-0", "ci/job-101"]))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] == conclusion


@pytest.mark.asyncio
async def test_a_red_check_run_on_page_two_fails_the_head(serve: Serve) -> None:
    github = serve(FakeGitHub([], _runs(102, "failure")))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] == "failure"
    assert github.asked("check-runs") == [1, 2]


@pytest.mark.asyncio
async def test_a_required_red_check_run_on_page_two_fails_the_head(serve: Serve) -> None:
    serve(FakeGitHub(_statuses(5), _runs(102, "failure"), required=["check-0", "check-101"]))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] == "failure"


@pytest.mark.asyncio
async def test_a_running_check_run_on_page_two_holds_the_head(serve: Serve) -> None:
    # Read as one page, 100 check runs and 5 statuses counted as the head's 102 checks: it read green.
    runs = _runs(102)
    runs[-1].update(status="in_progress", conclusion=None, started_at="2099-01-01T00:00:00Z")
    serve(FakeGitHub(_statuses(5), runs, required=["check-0"]))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] is None


@pytest.mark.asyncio
async def test_statuses_never_fill_the_gap_of_unread_check_runs(serve: Serve, two_pages: None) -> None:
    # 200 of 203 check runs and 5 statuses: more entries than check runs, still a partial read.
    runs = _runs(203)
    runs[-1].update(status="in_progress", conclusion=None, started_at="2099-01-01T00:00:00Z")
    serve(FakeGitHub(_statuses(5), runs, required=["check-0"]))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_page", [None, 2])
async def test_a_partial_status_read_leaves_the_head_undecided(
    serve: Serve, two_pages: None, failing_page: int | None
) -> None:
    serve(FakeGitHub(_statuses(250, "pending"), required=["check-0"], failing_page=failing_page))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] is None


@pytest.mark.asyncio
async def test_unreadable_statuses_keep_the_verdict_of_the_required_check_runs(serve: Serve) -> None:
    serve(FakeGitHub(_statuses(3), required=["check-0"], failing_page=1))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] == "success"
    serve(FakeGitHub(_statuses(3), required=["check-0", "ci/job-1"], failing_page=1))
    read = await rs.read_pull_request_ci(REPO, 7, "token")
    assert read is not None and read["conclusion"] is None
