"""A checkout's git history (#4622): the server-made bundle and the command prelude that builds its .git."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services.sandbox_workspace import history
from app.services.sandbox_workspace.checkout import CHECKOUT_FILES, RECORD_NAME
from app.services.sandbox_workspace.history import (
    BUNDLE_NAME,
    HISTORY_PRELUDE,
    HistoryError,
    bundle_path,
    holds_bundle,
    is_bundle_name,
    make_bundle,
    stale_bundle_paths,
    with_history,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - a fixed git command on the test's own repository
        ["git", *args],  # noqa: S607
        cwd=cwd,
        env=_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A repository with main (two commits), a feature branch adding a document, and a tag."""
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "docs").mkdir()
    (repo / "docs" / "PRD-0001.md").write_text("one\n")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print(1)\n")
    # Committed executable; a checkout writes it without the bit (_checkout, as materialize_repository does).
    (repo / "src" / "app.py").chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    _git(repo, "tag", "v1")
    (repo / "src" / "app.py").write_text("print(2)\n")
    _git(repo, "commit", "-q", "-am", "second")
    _git(repo, "switch", "-q", "-c", "prd-0002")
    (repo / "docs" / "PRD-0002.md").write_text("two\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "prd 2")
    _git(repo, "switch", "-q", "main")
    return repo


def _checkout(origin: Path, dest: Path, ref: str, paths: list[str] | None = None) -> None:
    """What materialize_repository writes: the tree at *ref* (only *paths* when given), the record, no .git."""
    dest.mkdir(parents=True)
    listed = _git(origin, "ls-tree", "-r", "--name-only", ref).split()
    for path in listed:
        if paths and not any(path == p or path.startswith(p + "/") for p in paths):
            continue
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_git(origin, "show", f"{ref}:{path}"))
    (dest / RECORD_NAME).write_text("{}")


async def _bundle_into(origin: Path, dest: Path, ref: str) -> history.Bundle:
    bundle = await make_bundle(f"file://{origin}", ref=ref, default_branch="main")
    (dest / BUNDLE_NAME).write_bytes(bundle.data)
    return bundle


def _run(workspace: Path, cwd: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in _ENV.items() if not k.startswith("GIT_CONFIG")}
    return subprocess.run(  # noqa: S603 - the prelude under test
        list(with_history(argv, str(workspace), str(workspace.parent / "note"))),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


async def test_the_bundle_holds_every_branch_and_tag_pinned_at_the_ref(origin: Path, tmp_path: Path) -> None:
    dest = tmp_path / "ws" / "repo"
    _checkout(origin, dest, "main")
    bundle = await _bundle_into(origin, dest, "main")
    assert (bundle.branches, bundle.tags, bundle.branch) == (2, 1, "main")
    assert bundle.commit == _git(origin, "rev-parse", "main").strip()


async def test_a_command_sees_the_whole_history_and_a_clean_status(origin: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    dest = workspace / "repo"
    _checkout(origin, dest, "main")
    await _bundle_into(origin, dest, "main")

    branches = _run(workspace, dest / "src", "git", "branch", "-r")
    assert branches.returncode == 0, branches.stderr
    assert "origin/prd-0002" in branches.stdout and "origin/HEAD -> origin/main" in branches.stdout
    docs = _run(workspace, dest, "git", "log", "--all", "--name-only", "--format=", "--", "docs").stdout.split()
    assert "docs/PRD-0002.md" in docs
    assert _run(workspace, dest, "git", "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert _run(workspace, dest, "git", "merge-base", "origin/main", "origin/prd-0002").returncode == 0
    assert _run(workspace, dest, "git", "show", "origin/prd-0002:docs/PRD-0002.md").stdout == "two\n"
    assert _run(workspace, dest, "git", "tag").stdout.split() == ["v1"]
    assert _run(workspace, dest, "git", "status", "--porcelain").stdout == ""

    assert _git(origin, "ls-files", "-s", "src/app.py").startswith("100755")
    assert not os.access(dest / "src" / "app.py", os.X_OK)
    assert not (workspace.parent / "note").exists()

    (dest / "src" / "app.py").write_text("print(3)\n")
    assert _run(workspace, dest, "git", "status", "--porcelain").stdout.strip() == "M src/app.py"
    switched = _run(workspace, dest, "git", "switch", "-c", "prd-0003")
    assert switched.returncode == 0, switched.stderr


async def test_a_narrow_checkout_is_clean_and_the_files_it_lacks_stay_absent(origin: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    dest = workspace / "repo"
    _checkout(origin, dest, "main", paths=["docs"])
    await _bundle_into(origin, dest, "main")
    assert _run(workspace, dest, "git", "status", "--porcelain").stdout == ""
    assert not (dest / "src").exists()
    assert _run(workspace, dest, "git", "ls-files").stdout.split() == ["docs/PRD-0001.md", "src/app.py"]


async def test_a_tag_or_a_commit_is_checked_out_detached(origin: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    dest = workspace / "repo"
    _checkout(origin, dest, "v1")
    bundle = await _bundle_into(origin, dest, "v1")
    assert bundle.branch == ""
    assert _run(workspace, dest, "git", "rev-parse", "HEAD").stdout.strip() == _git(origin, "rev-parse", "v1").strip()
    assert _run(workspace, dest, "git", "status", "--porcelain").stdout == ""


async def test_an_unknown_ref_or_a_dash_ref_is_refused_without_a_credential_in_the_message(origin: Path) -> None:
    with pytest.raises(HistoryError) as unknown:
        await make_bundle(f"file://{origin}", ref="nope", auth_header="Authorization: Basic c2VjcmV0")
    assert "nope" in str(unknown.value) and "c2VjcmV0" not in str(unknown.value)
    with pytest.raises(HistoryError):
        await make_bundle(f"file://{origin}", ref="--upload-pack=x")
    with pytest.raises(HistoryError) as missing:
        await make_bundle("file:///nowhere", ref="main", auth_header="Authorization: Basic c2VjcmV0")
    assert "c2VjcmV0" not in str(missing.value)


async def test_an_existing_git_and_a_workspace_without_bundle_are_left_alone(origin: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    plain = workspace / "plain"
    _checkout(origin, plain, "main")
    assert _run(workspace, plain, "sh", "-c", "test -e .git && echo yes || echo no").stdout.strip() == "no"
    dest = workspace / "repo"
    _checkout(origin, dest, "main")
    await _bundle_into(origin, dest, "main")
    (dest / ".git").mkdir()
    assert _run(workspace, dest, "sh", "-c", "ls .git | wc -l").stdout.strip() == "0"


def test_the_bundle_is_a_checkout_file_never_a_change() -> None:
    assert BUNDLE_NAME in CHECKOUT_FILES
    assert is_bundle_name(f"repo/{BUNDLE_NAME}") and not is_bundle_name("repo/x.bundle")
    assert holds_bundle(["a/b.py", f"a/{BUNDLE_NAME}"]) and not holds_bundle(["a/b.py"])
    assert with_history(("pytest", "-q"), "/tmp/workspace", "/tmp/run/note") == (  # noqa: S108
        "sh",
        "-c",
        HISTORY_PRELUDE,
        "xtm-history",
        "/tmp/workspace",  # noqa: S108
        "/tmp/run/note",  # noqa: S108
        "pytest",
        "-q",
    )


def test_a_history_that_could_not_be_built_is_noted_and_the_command_still_runs(tmp_path: Path) -> None:
    dest = tmp_path / "ws" / "repo"
    dest.mkdir(parents=True)
    (dest / BUNDLE_NAME).write_bytes(b"not a bundle")
    ran = _run(tmp_path / "ws", dest, "sh", "-c", "echo ran; test -e .git || echo no repository")
    assert ran.stdout.split("\n")[:2] == ["ran", "no repository"]
    note = (tmp_path / "note").read_text()
    assert "could not read .xtm-history.bundle on the image 'x'" in history.not_built_words(note, "x")
    assert "the image 'x' has no git" in history.not_built_words("no-git\n", "x")
    assert history.not_built_words("", "x") == ""


@pytest.fixture
def heavy(tmp_path: Path) -> Path:
    """A repository served as its provider packed it: every version of one file stored whole, no delta.

    Over 100 objects: git keeps a smaller fetch as loose files, whose deltas the bundle computes by itself.
    """
    repo = tmp_path / "heavy"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    lines = [hashlib.sha256(str(n).encode()).hexdigest() for n in range(800)]
    for version in range(40):
        lines[version] = f"version {version}"
        (repo / "catalog.txt").write_text("\n".join(lines))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"v{version}")
    _git(repo, "repack", "-a", "-d", "-f", "-q", "--depth=0", "--window=0")
    # Served with the deltas it has, as a provider does: none is computed for the fetch.
    _git(repo, "config", "pack.window", "0")
    return repo


def _objects(bundle: history.Bundle, tmp_path: Path, name: str) -> list[str]:
    (tmp_path / f"{name}.bundle").write_bytes(bundle.data)
    _git(tmp_path, "clone", "-q", "--mirror", f"{name}.bundle", f"{name}.git")
    _git(tmp_path / f"{name}.git", "fsck", "--full", "--strict")
    return sorted(_git(tmp_path / f"{name}.git", "rev-list", "--all", "--objects").splitlines())


async def test_a_history_over_the_threshold_is_repacked_with_every_object(
    heavy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched = await make_bundle(f"file://{heavy}", ref="main")
    monkeypatch.setattr(history, "REPACK_OVER_BYTES", 1024)
    repacked = await make_bundle(f"file://{heavy}", ref="main")
    assert len(repacked.data) * 3 < len(fetched.data)
    assert repacked.commit == fetched.commit and repacked.branches == fetched.branches
    assert _objects(repacked, tmp_path, "repacked") == _objects(fetched, tmp_path, "fetched")
    # A history over the bound as it was fetched is served once its deltas are computed again.
    bound = len(repacked.data) * 2
    assert (await make_bundle(f"file://{heavy}", ref="main", max_bytes=bound)).commit == fetched.commit
    monkeypatch.setattr(history, "REPACK_OVER_BYTES", 1024**3)
    with pytest.raises(HistoryError, match="over the"):
        await make_bundle(f"file://{heavy}", ref="main", max_bytes=bound)


@pytest.mark.parametrize("broken", ["fails", "times out", "no time left"])
async def test_a_repack_that_does_not_end_leaves_the_history_as_fetched(
    heavy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    fetched = await make_bundle(f"file://{heavy}", ref="main")
    monkeypatch.setattr(history, "REPACK_OVER_BYTES", 1024)
    if broken == "fails":
        monkeypatch.setattr(history, "REPACK_LIMITS", ("-c", "pack.threads=many"))
    elif broken == "times out":
        monkeypatch.setattr(history, "REPACK_TIMEOUT_SECONDS", 0.001)
    else:
        monkeypatch.setattr(history, "REPACK_DEADLINE_SECONDS", 0)
    kept = await make_bundle(f"file://{heavy}", ref="main")
    assert _objects(kept, tmp_path, "kept") == _objects(fetched, tmp_path, "fetched")
    assert len(kept.data) > len(fetched.data) // 2


@pytest.mark.parametrize("cancelled", [False, True])
async def test_git_stopped_early_leaves_no_child_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text(
        f"#!/bin/sh\nsleep 60 &\necho $! >{tmp_path}/child.tmp\nmv {tmp_path}/child.tmp {tmp_path}/child\nwait\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    env = {"PATH": os.environ["PATH"]}
    running = asyncio.create_task(history._git(["repack"], env=env, cwd=str(tmp_path), timeout=60 if cancelled else 2))
    for _ in range(100):
        if (tmp_path / "child").exists():
            break
        await asyncio.sleep(0.02)
    child = int((tmp_path / "child").read_text())
    if cancelled:
        running.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else HistoryError):
        await running
    for _ in range(100):
        if not _alive(child):
            break
        await asyncio.sleep(0.02)
    assert not _alive(child)


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # ended before the open, or between the open and the read
        return False


def test_a_process_that_ends_during_the_read_is_not_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen(["/bin/sleep", "60"])

    def ends_after_the_open(path: Path) -> str:
        with open(path) as stat:
            process.kill()
            process.wait()
            return stat.read()

    monkeypatch.setattr(Path, "read_text", ends_after_the_open)
    assert not _alive(process.pid)


def test_a_rewrite_without_history_removes_the_bundle_an_earlier_checkout_left() -> None:
    # A narrow checkout replaces only its sub_paths: the root bundle of an earlier history=true checkout at the
    # same path is removed by name, or the prelude would build .git at the old commit against the new tree.
    assert bundle_path("repo") == f"repo/{BUNDLE_NAME}" and bundle_path("") == BUNDLE_NAME
    assert stale_bundle_paths("repo", writes_bundle=False) == [f"repo/{BUNDLE_NAME}"]
    assert stale_bundle_paths("repo", writes_bundle=True) == []
    assert is_bundle_name(stale_bundle_paths("a/b", writes_bundle=False)[0])
