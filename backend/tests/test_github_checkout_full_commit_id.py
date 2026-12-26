"""A GitHub checkout records the full id of its commit (#6733).

GitHub refuses some 7-character ids of commits that exist (most likely another object starts with the
same characters), and an archive's top directory names seven. A record holding them could no longer be
committed, grown or diffed. The real GitHub tools run here over an in-memory GitHub that refuses every
abbreviated id, through the real workspace tools.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import tarfile
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.integrations.providers.github import build_tools, commits, contents
from app.services.sandbox_workspace import history
from app.services.sandbox_workspace.checkout import RECORD_NAME, CheckoutRecord
from app.services.sandbox_workspace.eviction import _looks_pinned
from app.tools.base import CallableToolExecutor
from tests.test_sandbox_workspace_tools import _call, _composite, store  # noqa: F401

#: The in-memory workspace of the workspace tools' tests, for every test here.
pytestmark = pytest.mark.usefixtures("store")

SHORT = "3a98b7e"
OLD = SHORT + "c" * 33
NEW = "9f" * 20
#: Another commit that starts with the same seven characters as OLD.
TWIN = SHORT + "d" * 33
MADE = "5e" * 20

BASE = {"src/app.py": b"a\nb\nc\nd\ne\n", "src/util.py": b"VALUE = 1\n", "docs/guide.md": b"guide\n"}
MOVED = {**BASE, "src/app.py": b"a\nb\nc\nd\nE\n"}


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _tree(name: str) -> str:
    return hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest()


class _GitHub:
    """acme/app: one line of commits, the newest first, GitHub refusing every abbreviated id."""

    def __init__(self, *line: tuple[str, dict[str, bytes]]) -> None:
        self.line = list(line)
        self.resolves = True
        self.tarballs: list[str] = []
        self.committed: list[dict[str, Any]] = []
        #: Called when a ref was resolved: a push landing between that read and the archive's.
        self.on_resolve: Callable[[], None] = lambda: None

    @property
    def tip(self) -> str:
        return self.line[0][0]

    def resolve(self, ref: str) -> str:
        if ref in ("main", "HEAD", "v1"):
            return self.tip
        return ref if ref in dict(self.line) else ""

    def archive(self, commit: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for path, data in dict(self.line)[commit].items():
                info = tarfile.TarInfo(f"acme-app-{commit[:7]}/{path}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/graphql":
            self.committed.append(json.loads(request.content)["variables"]["input"])
            made = {"oid": MADE, "signature": {"isValid": True, "state": "VALID"}}
            return httpx.Response(200, json={"data": {"createCommitOnBranch": {"commit": made}}})
        rest = path.removeprefix("/repos/acme/app").strip("/")
        head, _, tail = rest.partition("/")
        missing = httpx.Response(404, json={"message": "Not Found"})
        if not rest:
            return httpx.Response(200, json={"full_name": "acme/app", "default_branch": "main"})
        if rest == "commits":
            return httpx.Response(200, json=[{"sha": sha} for sha, _files in self.line])
        if rest == "pulls":
            return httpx.Response(200, json=[])
        if head == "commits":
            sha = self.resolve(tail)
            if not self.resolves and sha != tail:
                return httpx.Response(500, json={"message": "Server Error"})
            if not sha:
                return httpx.Response(422, json={"message": f"No commit found for SHA: {tail}"})
            self.on_resolve()
            return httpx.Response(200, json={"sha": sha, "commit": {"tree": {"sha": _tree(sha)}}})
        if head == "tarball":
            self.tarballs.append(tail)
            sha = self.resolve(tail)
            return httpx.Response(200, content=self.archive(sha)) if sha else missing
        if head == "compare":
            base, other = (self.resolve(ref) for ref in tail.split("..."))
            if not base or not other:
                return missing
            order = [sha for sha, _files in self.line]
            behind = order.index(other) - order.index(base)
            older = max(base, other, key=order.index)
            status = "identical" if not behind else "behind" if behind > 0 else "ahead"
            return httpx.Response(200, json={"status": status, "merge_base_commit": {"sha": older}, "files": []})
        if head == "contents":
            sha = self.resolve(request.url.params["ref"])
            data = dict(self.line).get(sha, {}).get(tail)
            if data is None:
                return missing
            encoded = base64.b64encode(data).decode()
            file = {"type": "file", "size": len(data), "encoding": "base64", "content": encoded}
            return httpx.Response(200, json=file)
        if rest.startswith("git/ref/heads/"):
            return httpx.Response(200, json={"object": {"sha": self.tip, "type": "commit"}})
        if rest.startswith("git/commits/"):
            return httpx.Response(200, json={"sha": tail, "tree": {"sha": _tree(tail.rsplit("/", 1)[-1])}})
        if rest == "git/trees" or rest == "git/blobs":
            return httpx.Response(201, json={"sha": "c" * 40})
        if rest.startswith("git/trees/"):
            return self._listing(tail.rsplit("/", 1)[-1], recursive="recursive" in request.url.params)
        if rest.startswith("git/blobs/"):
            wanted = tail.rsplit("/", 1)[-1]
            data = next(d for _sha, files in self.line for d in files.values() if _blob(d) == wanted)
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(data).decode()})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    def _listing(self, tree: str, *, recursive: bool) -> httpx.Response:
        listed: list[dict[str, Any]]
        for sha, files in self.line:
            tops = sorted({path.split("/", 1)[0] for path in files})
            if tree == _tree(sha) and not recursive:
                listed = [{"path": t, "mode": "040000", "type": "tree", "sha": _tree(sha + t)} for t in tops]
                return httpx.Response(200, json={"sha": tree, "tree": listed, "truncated": False})
            for prefix in ("", *(f"{t}/" for t in tops)):
                if tree != _tree(sha + prefix.rstrip("/")):
                    continue
                listed = [
                    {
                        "path": path.removeprefix(prefix),
                        "mode": "100644",
                        "type": "blob",
                        "sha": _blob(data),
                        "size": len(data),
                    }
                    for path, data in files.items()
                    if path.startswith(prefix)
                ]
                return httpx.Response(200, json={"sha": tree, "tree": listed, "truncated": False})
        return httpx.Response(404, json={"message": "Not Found"})


async def _connected(monkeypatch: pytest.MonkeyPatch, github: _GitHub, **checkout: Any) -> tuple[Any, Any]:
    """A run holding the GitHub tools over *github*, with main checked out narrowly (``src``) at repo/."""

    def client(**_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(github), follow_redirects=True)

    monkeypatch.setattr(contents, "egress_client", client)
    monkeypatch.setattr(commits, "egress_client", client)
    composite, executor = _composite(uuid.uuid4(), uuid.uuid4())
    tools = CallableToolExecutor()
    composite.add_tools(build_tools("fake-token", tools), tools)
    arguments = {"ref": "main", "sub_paths": ["src"], **checkout}
    done = await _call(
        composite, "materialize_repository", provider="github", repository="acme/app", path="repo", **arguments
    )
    assert not done.is_error, done.content
    return composite, executor


async def _record(executor: Any) -> CheckoutRecord:
    _entry, data = await executor.session.get_bytes(f"repo/{RECORD_NAME}")
    return CheckoutRecord.from_json(data, path="repo")


async def _shorten(executor: Any) -> bytes:
    """The record as it was written before #6733: the archive's seven characters."""
    record = await _record(executor)
    short = dataclasses.replace(record, commit=record.commit[:7]).to_json()
    await executor.session.put_bytes(f"repo/{RECORD_NAME}", short)
    return short


async def _commit(composite: Any) -> Any:
    return await _call(
        composite, "create_github_commit", repo="acme/app", message="fix(app): x", from_checkout="repo", branch="main"
    )


@pytest.mark.parametrize("checkout", [{}, {"sub_paths": []}, {"ref": "v1"}, {"ref": ""}, {"ref": OLD}])
async def test_a_checkout_records_the_full_commit_id_and_keeps_its_ref(
    monkeypatch: pytest.MonkeyPatch, checkout: dict[str, Any]
) -> None:
    github = _GitHub((OLD, BASE))
    _run, executor = await _connected(monkeypatch, github, **checkout)
    record = await _record(executor)
    assert (record.commit, record.ref) == (OLD, checkout.get("ref", "main"))
    assert github.tarballs == [OLD], "the archive is read at the resolved id"
    assert _looks_pinned(record) is (record.ref == OLD), "a branch checkout is not taken for a commit's"


async def test_a_commit_diff_and_grow_work_when_github_refuses_the_short_id(monkeypatch: pytest.MonkeyPatch) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    diff = await _call(composite, "sandbox_checkout_diff", checkout="repo")
    assert "+A" in diff.content and "Not diffed" not in diff.content, diff.content
    grown = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/app",
        path="repo",
        add_paths=["docs"],
    )
    assert not grown.is_error, grown.content
    assert (await executor.session.get_bytes("repo/docs/guide.md"))[1] == b"guide\n"
    made = await _commit(composite)
    assert made.content.startswith("Committed 1 file change(s)"), made.content
    assert [c["expectedHeadOid"] for c in github.committed] == [OLD]


async def test_a_rebase_records_the_full_commit_id_and_the_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    github.line.insert(0, (NEW, MOVED))
    result = await _call(composite, "sandbox_checkout_rebase", checkout="repo", ref="main")
    assert not result.is_error and "In conflict" not in result.content, result.content
    record = await _record(executor)
    assert (record.commit, record.ref) == (NEW, "main")
    assert (await executor.session.get_bytes("repo/src/app.py"))[1] == b"A\nb\nc\nd\nE\n"


async def test_a_branch_that_moves_after_the_resolve_leaves_record_and_tree_on_one_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _GitHub((OLD, BASE))

    def push() -> None:
        if github.tip == OLD:
            github.line.insert(0, (NEW, MOVED))

    github.on_resolve = push
    _run, executor = await _connected(monkeypatch, github)
    assert github.tip == NEW
    assert (await _record(executor)).commit == OLD
    assert (await executor.session.get_bytes("repo/src/app.py"))[1] == BASE["src/app.py"]


@pytest.mark.parametrize("sub_paths", [["src"], []])
async def test_a_ref_that_cannot_be_resolved_is_still_checked_out(
    monkeypatch: pytest.MonkeyPatch, sub_paths: list[str]
) -> None:
    github = _GitHub((OLD, BASE))
    github.resolves = False
    _run, executor = await _connected(monkeypatch, github, sub_paths=sub_paths)
    record = await _record(executor)
    assert (record.commit, record.ref) == (SHORT, "main")
    assert github.tarballs == ["main"]


async def test_the_history_is_made_for_the_branch_not_the_commit_id(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def make_bundle(_url: str, *, ref: str, **_kwargs: Any) -> Any:
        asked.append(ref)
        return SimpleNamespace(data=b"# v2 git bundle\n", branches=1, tags=0, commit=OLD, branch=ref)

    monkeypatch.setattr(history, "make_bundle", make_bundle)
    _run, executor = await _connected(monkeypatch, _GitHub((OLD, BASE)), history=True)
    assert asked == ["main"]
    assert (await _record(executor)).commit == OLD


# -- a record written before the fix, with an id GitHub refuses ------------------


async def test_an_old_short_record_on_the_tip_is_committed_after_the_rebase_the_refusal_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    await _shorten(executor)
    refused = await _commit(composite)
    assert f"names commit {SHORT}, which could not be read" in refused.content
    assert 'sandbox_checkout_rebase(checkout="repo", ref="main")' in refused.content
    assert github.committed == []

    rebased = await _call(composite, "sandbox_checkout_rebase", checkout="repo", ref="main")
    assert not rebased.is_error and "already sits on acme/app@main" in rebased.content, rebased.content
    assert (await _record(executor)).commit == OLD
    made = await _commit(composite)
    assert made.content.startswith("Committed 1 file change(s)"), made.content


async def test_an_old_short_record_behind_the_branch_is_merged_from_its_own_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    await _shorten(executor)
    github.line.insert(0, (NEW, MOVED))
    result = await _call(composite, "sandbox_checkout_rebase", checkout="repo", ref="main")
    assert "Merged cleanly (1): src/app.py." in result.content, result.content
    assert (await executor.session.get_bytes("repo/src/app.py"))[1] == b"A\nb\nc\nd\nE\n"
    assert (await _record(executor)).commit == NEW


async def test_an_old_short_record_is_diffed_and_grown_at_the_commit_it_was_read_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    await _shorten(executor)
    github.line.insert(0, (NEW, {**MOVED, "docs/guide.md": b"newer guide\n"}))
    diff = await _call(composite, "sandbox_checkout_diff", checkout="repo")
    assert "+A" in diff.content and "Not diffed" not in diff.content, diff.content
    grown = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/app",
        path="repo",
        add_paths=["docs"],
    )
    assert not grown.is_error, grown.content
    assert (await executor.session.get_bytes("repo/docs/guide.md"))[1] == b"guide\n"
    assert (await _record(executor)).commit == OLD


@pytest.mark.parametrize("why", ["two commits match", "the files differ"])
async def test_an_old_short_record_is_never_guessed(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    github = _GitHub((OLD, BASE))
    composite, executor = await _connected(monkeypatch, github)
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    short = await _shorten(executor)
    if why == "two commits match":
        github.line.insert(0, (TWIN, BASE))
    else:
        github.line[0] = (TWIN, {**BASE, "src/util.py": b"VALUE = 2\n"})
    grown = await _call(
        composite,
        "materialize_repository",
        provider="github",
        repository="acme/app",
        path="repo",
        add_paths=["docs"],
    )
    assert grown.is_error, grown.content
    refused = await _commit(composite)
    assert "nothing was committed" in refused.content and github.committed == []
    assert (await executor.session.get_bytes(f"repo/{RECORD_NAME}"))[1] == short, "nothing was written"
    with pytest.raises(FileNotFoundError):
        await executor.session.get_bytes("repo/docs/guide.md")


async def test_a_files_commit_on_the_recorded_tip_moves_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """The parent GitHub names is a full id: a short record never equalled it, so the record stayed behind."""
    composite, executor = await _connected(monkeypatch, _GitHub((OLD, BASE)))
    await executor.session.put_bytes("repo/src/app.py", b"A\nb\nc\nd\ne\n")
    made = await _call(
        composite,
        "create_github_commit",
        repo="acme/app",
        message="fix(app): x",
        branch="main",
        files=[{"path": "src/app.py", "workspace_path": "repo/src/app.py"}],
    )
    assert not made.is_error and "Committed 1 file change(s)" in made.content, made.content
    assert (await _record(executor)).commit == MADE
    status = await _call(composite, "sandbox_checkout_status", checkout="repo")
    assert "is clean" in status.content, status.content


async def test_the_archive_s_own_directory_wins_over_an_id_that_contradicts_it() -> None:
    from app.services.builtin_tools.sandbox_workspace import _tree_commit

    assert _tree_commit(OLD, f"acme-app-{SHORT}") == OLD
    assert _tree_commit(NEW, f"acme-app-{SHORT}") == SHORT
    assert _tree_commit(None, f"acme-app-{SHORT}") == SHORT
    assert _tree_commit(OLD, "app") == OLD
