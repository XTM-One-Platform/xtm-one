"""merge_github_pr compares a pull request with the ones already in the merge queue (#7500).

GitHub reads the pull request CLEAN against its base alone. The check merges it, without
writing anything, on top of the last commit the queue built, and refuses the enqueue on a
conflict git would refuse too; whatever it cannot prove lets the enqueue go, and says so.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.integrations.providers.github import build_tools, merge_hunks, queue_check
from app.integrations.providers.github.queue_check import git_verdict, queue_entries
from app.services.sandbox_workspace.rebase import git_conflict_regions, merge_text

API = "https://api.github.com/repos/acme/app"
MAIN, HEAD = "b" * 40, "a" * 40
Q1, Q2, Q3 = "1" * 40, "2" * 40, "3" * 40
TEXT = "".join(f"line {n}\n" for n in range(1, 11))
Files = dict[str, str]


def _edit(number: int, new: str, text: str = TEXT) -> str:
    return text.replace(f"line {number}\n", new)


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


def _entry(number: int, position: int, commit: str | None, parent: str = MAIN, state: str = "QUEUED") -> dict[str, Any]:
    head = {"oid": commit, "parents": {"nodes": [{"oid": parent}]}} if commit else None
    return {"position": position, "state": state, "pullRequest": {"number": number}, "headCommit": head}


class _GitHub:
    """A repository as ``{commit: files}``, its merge queue, and every call made to it."""

    def __init__(self, commits: dict[str, Files], entries: list[dict[str, Any]], *, state: str = "CLEAN") -> None:
        self.commits = commits
        self.entries = entries
        self.state = state
        self.head = HEAD
        self.renamed: dict[str, str] = {}
        self.fail = ""
        self.delay = 0.0
        self.refuse_merge = False
        self.calls: list[tuple[str, str]] = []
        self.queries: list[str] = []

    @property
    def enqueued(self) -> bool:
        return any("enqueuePullRequest" in query for query in self.queries)

    @property
    def writes(self) -> list[str]:
        """Everything sent that is not a read."""
        rest = [f"{verb} {url}" for verb, url in self.calls if verb != "get" and not url.endswith("/graphql")]
        return rest + [query for query in self.queries if query.lstrip().startswith("mutation")]

    def _files(self, side: str) -> list[dict[str, Any]]:
        old, new = self.commits[MAIN], self.commits[side]
        files: list[dict[str, Any]] = []
        for path in sorted(set(old) | set(new)):
            if old.get(path) == new.get(path):
                continue
            files.append(
                {
                    "filename": path,
                    "status": "modified" if path in new else "removed",
                    "sha": _sha(new[path]) if path in new else None,
                }
            )
            if path in self.renamed:
                files[-1] |= {"status": "renamed", "previous_filename": self.renamed[path]}
        return files

    def _graphql(self, body: dict[str, Any]) -> dict[str, Any]:
        query, variables = body["query"], body.get("variables") or {}
        self.queries.append(query)
        if "enqueuePullRequest" in query:
            return {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"position": 4, "state": "QUEUED"}}}}
        if "object(expression" in query:
            if self.fail == "blobs":
                return {"errors": [{"message": "boom"}]}
            held: dict[str, Any] = {}
            for alias, expression in variables.items():
                if alias in ("owner", "name"):
                    continue
                ref, path = expression.split(":", 1)
                files = self.commits[MAIN if ref == "refs/heads/main" else ref]
                held[alias] = {"oid": _sha(files[path])} if path in files else None
            return {"data": {"repository": held}}
        pull = {
            "id": "PR_node",
            "isDraft": False,
            "headRefOid": self.head,
            "mergeStateStatus": self.state,
            "reviewDecision": "APPROVED",
            "isInMergeQueue": False,
            "mergeQueueEntry": None,
        }
        queue = {"id": "MQ_1", "entries": {"nodes": self.entries}}
        return {"data": {"repository": {"mergeQueue": queue, "pullRequest": pull}}}

    async def handle(self, client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any) -> Any:
        self.calls.append((method, url))

        def ok(payload: Any) -> tuple[httpx.Response, None]:
            return httpx.Response(200, json=payload), None

        if url.endswith("/graphql"):
            return ok(self._graphql(kwargs["json"]))
        path = url.removeprefix(API)
        if self.fail and path.startswith(self.fail):
            return None, "Error: GitHub API error (502): Bad Gateway"
        if path.startswith("/compare/"):
            await asyncio.sleep(self.delay)
            left, right = path.removeprefix("/compare/").split("...")
            return ok(
                {
                    "status": "ahead" if left == MAIN else "diverged",
                    "merge_base_commit": {"sha": MAIN},
                    "files": self._files(right),
                }
            )
        if path.startswith("/commits/"):
            sha = path.removeprefix("/commits/")
            return ok({"sha": sha, "commit": {"tree": {"sha": sha}}})
        if path.startswith("/git/trees/"):
            files = self.commits[path.removeprefix("/git/trees/")]
            tree = [
                {"path": name, "type": "blob", "mode": "100644", "sha": _sha(text), "size": len(text)}
                for name, text in files.items()
            ]
            return ok({"tree": tree, "truncated": False})
        if path.startswith("/git/blobs/"):
            text = next(t for files in self.commits.values() for t in files.values() if _sha(t) == path[11:])
            return ok({"encoding": "base64", "content": base64.b64encode(text.encode()).decode()})
        if method == "get" and path == "/pulls/12":
            pull = {
                "title": "fix(x): y (#1)",
                "body": "Closes #1",
                "head": {"sha": HEAD},
                "base": {"ref": "main"},
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
            }
            return ok(pull)
        return ok([] if path.endswith("/commits") else {})


async def _run(github: _GitHub, **kwargs: Any) -> str:
    executor = MagicMock()
    build_tools("fake-token", executor)
    merge = next(call[0][1] for call in executor.register.call_args_list if call[0][0] == "merge_github_pr")
    with patch("app.integrations.providers.github._common.safe_request", side_effect=github.handle):
        return str(
            await merge(repo="acme/app", number=12, merge_method="squash", commit_title="fix(x): y (#1)", **kwargs)
        )


def _one_ahead(queued: Files, mine: Files, base: Files | None = None, **kwargs: Any) -> _GitHub:
    """One queued pull request (#7) and the one to add."""
    commits = {MAIN: base or {"a.py": TEXT}, Q1: queued, HEAD: mine}
    return _GitHub(commits, [_entry(7, 1, Q1)], **kwargs)


def _reads_of_the_check(github: _GitHub) -> list[str]:
    return [url for _verb, url in github.calls if "/compare/" in url or "/git/" in url]


@pytest.mark.asyncio
async def test_an_empty_queue_costs_no_read_and_changes_no_answer() -> None:
    github = _GitHub({MAIN: {}, HEAD: {}}, [])

    result = await _run(github)

    assert result.startswith("PR #12 in acme/app queued") and "Check" not in result
    assert _reads_of_the_check(github) == []
    assert not any("object(expression" in query for query in github.queries)


@pytest.mark.asyncio
async def test_a_shared_file_that_merges_is_enqueued_and_the_commit_checked_is_named() -> None:
    github = _one_ahead({"a.py": _edit(2, "queued\n")}, {"a.py": _edit(8, "mine\n")})

    result = await _run(github)

    assert result.startswith("PR #12 in acme/app queued")
    assert f"Checked before queueing against {Q1[:12]}, the queue's commit for #7: no conflict found." in result
    # The clean merge is never landed by the check: the enqueue is the only write.
    assert len(github.writes) == 1 and "enqueuePullRequest" in github.writes[0]


@pytest.mark.asyncio
async def test_an_overlap_with_an_entry_ahead_is_refused_with_its_file_hunk_and_pull_request() -> None:
    commits = {
        MAIN: {"a.py": TEXT, "b.py": TEXT},
        Q1: {"a.py": _edit(5, "queued\n"), "b.py": TEXT},
        Q2: {"a.py": _edit(5, "queued\n"), "b.py": _edit(1, "other\n")},
        HEAD: {"a.py": _edit(5, "mine\n"), "b.py": TEXT},
    }
    github = _GitHub(commits, [_entry(8, 2, Q2, Q1), _entry(7, 1, Q1)])

    result = await _run(github)

    assert result.startswith("Error: PR #12 in acme/app is NOT merged and was NOT added to the merge queue")
    assert "- a.py: changed by #7" in result and "#8" not in result
    assert "'merge queue' line 5, '#12' line 5" in result
    assert "| queued" in result and "| mine" in result
    assert "Call `merge_github_pr` again once #7 merged or left the queue" in result
    assert github.writes == []


@pytest.mark.asyncio
async def test_a_last_entry_github_reads_unmergeable_is_skipped_for_the_one_before_it() -> None:
    commits = {
        MAIN: {"a.py": TEXT},
        Q1: {"a.py": _edit(2, "queued\n")},
        Q2: {"a.py": _edit(2, "queued\n", _edit(8, "leaving\n"))},
        HEAD: {"a.py": _edit(8, "mine\n")},
    }
    github = _GitHub(commits, [_entry(7, 1, Q1), _entry(8, 2, Q2, Q1, "UNMERGEABLE")])

    result = await _run(github)

    assert github.enqueued and f"against {Q1[:12]}" in result and "no conflict found." in result


@pytest.mark.parametrize("built", [True, False])
@pytest.mark.asyncio
async def test_a_conflict_that_only_an_entry_about_to_leave_brings_does_not_refuse(built: bool) -> None:
    leaving = {"a.py": _edit(8, "leaving\n")}
    commits = {MAIN: {"a.py": TEXT}, Q1: leaving, Q2: {**leaving, "b.py": "new\n"}, HEAD: {"a.py": _edit(8, "mine\n")}}
    github = _GitHub(commits, [_entry(7, 1, Q1 if built else None, MAIN, "UNMERGEABLE"), _entry(8, 2, Q2, Q1)])

    result = await _run(github)

    assert github.enqueued and "Check not made for a.py" in result and "no conflict found." in result


@pytest.mark.asyncio
async def test_lines_of_an_entry_about_to_leave_between_two_that_stay_do_not_refuse() -> None:
    one = {"a.py": _edit(2, "first\n")}
    two = {"a.py": _edit(8, "leaving\n", one["a.py"])}
    commits = {MAIN: {"a.py": TEXT}, Q1: one, Q2: two, Q3: {**two, "b.py": "x\n"}, HEAD: {"a.py": _edit(8, "mine\n")}}
    entries = [_entry(7, 1, Q1), _entry(8, 2, Q2, Q1, "UNMERGEABLE"), _entry(9, 3, Q3, Q2)]

    github = _GitHub(commits, entries)

    assert "Check not made for a.py" in await _run(github)
    assert github.enqueued


@pytest.mark.asyncio
async def test_a_catalog_whose_keys_merge_but_whose_lines_overlap_is_refused_as_git_does() -> None:
    base = {"en.json": json.dumps({"a": "1", "z": "9"}, indent=2) + "\n"}
    queued = {"en.json": json.dumps({"a": "1", "m": "queued", "z": "9"}, indent=2) + "\n"}
    mine = {"en.json": json.dumps({"a": "1", "n": "mine", "z": "9"}, indent=2) + "\n"}
    versions = [side["en.json"].encode() for side in (base, queued, mine)]
    assert merge_hunks.merge_path("en.json", *versions, ref_first=True).clean

    github = _one_ahead(queued, mine, base)
    result = await _run(github)

    assert "NOT added to the merge queue" in result and "en.json: changed by #7" in result
    assert not github.enqueued


@pytest.mark.asyncio
async def test_a_path_over_its_budget_is_enqueued_and_said_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_hunks, "MAX_MERGE_READ_BYTES", 10)
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})

    result = await _run(github)

    assert github.enqueued and "Check not made for a.py" in result


@pytest.mark.asyncio
async def test_a_path_past_the_time_of_the_merge_is_enqueued_and_said_unchecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_check, "MERGE_SECONDS", 0.0)
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})

    result = await _run(github)

    assert github.enqueued and "Check not made for a.py" in result


@pytest.mark.asyncio
async def test_a_check_past_its_own_time_is_enqueued_and_said_not_made(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(queue_check, "CHECK_SECONDS", 0.01)
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})
    github.delay = 5.0

    result = await _run(github)

    assert github.enqueued and "already queued not made: it took more than 0.01 seconds" in result


@pytest.mark.parametrize("fail", ["/compare/", f"/compare/{MAIN}", "/git/trees/", "/git/blobs/", "blobs"])
@pytest.mark.asyncio
async def test_a_read_that_fails_is_enqueued_and_said_not_made(fail: str) -> None:
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})
    github.fail = fail

    result = await _run(github)

    assert github.enqueued and "Check against the pull requests already queued not made: " in result


@pytest.mark.asyncio
async def test_a_queue_with_no_commit_built_yet_is_enqueued_and_said_not_made() -> None:
    github = _GitHub({MAIN: {}, HEAD: {}}, [_entry(7, 1, None)])

    result = await _run(github)

    assert github.enqueued and "not made: GitHub has built no commit yet" in result
    assert _reads_of_the_check(github) == []


@pytest.mark.asyncio
async def test_an_entry_not_built_yet_after_the_commit_checked_is_named() -> None:
    github = _one_ahead({"a.py": _edit(2, "queued\n")}, {"a.py": _edit(8, "mine\n")})
    github.entries.append(_entry(9, 2, None))

    result = await _run(github)

    assert "no conflict found. Not compared, GitHub has not built them yet: #9." in result


@pytest.mark.asyncio
async def test_a_file_removed_ahead_and_changed_here_is_refused() -> None:
    github = _one_ahead({}, {"a.py": _edit(5, "mine\n")})

    result = await _run(github)

    assert "a.py: removed by the queue, changed by the pull request" in result and not github.enqueued


@pytest.mark.asyncio
async def test_a_file_renamed_ahead_is_left_to_git() -> None:
    github = _one_ahead({"new.py": TEXT}, {"a.py": _edit(5, "mine\n")})
    github.renamed = {"new.py": "a.py"}

    result = await _run(github)

    assert github.enqueued and "Check not made for a.py" in result


@pytest.mark.asyncio
async def test_a_head_that_moved_is_refused_before_the_queue_is_compared() -> None:
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})
    github.head = "c" * 40

    result = await _run(github)

    assert "its head moved" in result and _reads_of_the_check(github) == [] and not github.enqueued


@pytest.mark.asyncio
async def test_a_conflict_with_the_base_is_answered_before_the_queue_is_compared() -> None:
    github = _one_ahead({"a.py": TEXT}, {"a.py": TEXT}, state="DIRTY")

    assert "it conflicts with its base" in await _run(github)
    assert _reads_of_the_check(github) == []


@pytest.mark.asyncio
async def test_a_direct_merge_does_not_compare_with_the_queue() -> None:
    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})

    await _run(github, direct_merge=True)

    assert _reads_of_the_check(github) == [] and not github.enqueued


@pytest.mark.asyncio
async def test_the_answer_to_a_405_refuses_the_same_conflict() -> None:
    from app.integrations.providers.github.merge_refusals import refusal_answer

    github = _one_ahead({"a.py": _edit(5, "queued\n")}, {"a.py": _edit(5, "mine\n")})
    with patch("app.integrations.providers.github._common.safe_request", side_effect=github.handle):
        answer = await refusal_answer(None, {}, "acme", "app", 12, "main", HEAD, "Not mergeable")

    assert answer and "a.py: changed by #7" in answer and "GitHub answered: Not mergeable" in answer
    assert github.writes == []


@pytest.mark.parametrize("queue", [None, {}, {"entries": None}, {"entries": {"nodes": [None, {"pullRequest": None}]}}])
def test_a_queue_read_without_entries_holds_none(queue: Any) -> None:
    assert queue_entries(queue) == ()


def test_git_refuses_a_hunk_one_side_carries_whole_and_the_line_merge_settles_it() -> None:
    base, wide, narrow = "a\nb\nc\n", "a\nX\nY\nc\n", "a\nX\nc\n"
    assert merge_text(base, wide, narrow).conflicts == 0
    regions, unsure = git_conflict_regions(base.encode(), wide.encode(), narrow.encode())
    assert len(regions) == 1 and not unsure


@pytest.mark.parametrize(
    ("ours", "theirs", "conflicts"),
    [
        (b"a\nB\nc\nd\n", b"a\nb\nC\nd\n", 1),
        (b"A\nb\nc\nd\n", b"a\nb\nC\nd\n", 0),
        (b"a\nB\nc\nd\n", b"a\nB\nc\nd\n", 0),
        (b"a\nB\nc\nd\n", b"a\nB\nc\nD\n", 0),
        (b"a\nb\nc\nd\nours\n", b"a\nb\nc\nd\ntheirs\n", 1),
    ],
)
def test_changes_of_lines_that_touch_conflict_as_in_git(ours: bytes, theirs: bytes, conflicts: int) -> None:
    regions, unsure = git_conflict_regions(b"a\nb\nc\nd\n", ours, theirs)
    assert len(regions) == conflicts and not unsure


@pytest.mark.parametrize(
    ("base", "ours", "theirs"),
    [
        # A paragraph inserted before the blank line or after it gives the same text.
        (b"one\n\ntwo\n", b"one\n\nnew\n\ntwo\n", b"one\n\nTWO\n"),
        # One of two equal lines removed: the first or the second gives the same text.
        (b"one\nx\nx\ntwo\n", b"one\nx\ntwo\n", b"one\nx\nx\nTWO\n"),
    ],
)
def test_a_block_git_may_place_away_from_the_other_change_is_not_a_proven_conflict(
    base: bytes, ours: bytes, theirs: bytes
) -> None:
    assert git_conflict_regions(base, ours, theirs) == ((), True)
    assert git_conflict_regions(base, theirs, ours) == ((), True)
    verdict = git_verdict("a.md", base, ours, theirs, moved=frozenset())
    assert not verdict.refused_by_git and not verdict.clean


def test_a_binary_changed_on_both_sides_is_refused_and_a_possible_rename_is_not() -> None:
    assert git_verdict("x.png", b"\0a", b"\0b", b"\0c", moved=frozenset()).refused_by_git
    unknown = git_verdict("a.py", b"a\n", None, b"b\n", moved=None)
    assert not unknown.clean and not unknown.refused_by_git
