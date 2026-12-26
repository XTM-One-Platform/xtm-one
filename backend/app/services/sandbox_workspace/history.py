# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A checkout's git history, for the commands run on it (#4622).

A checkout is a tree with no ``.git`` (:mod:`checkout`): the sandbox is offline
and never holds a credential. A command that reads the history (``git log
--all``, ``git merge-base origin/main HEAD``, ``git show <ref>:<path>``,
``git switch -c``) found nothing. ``materialize_repository(history=true)``
writes ONE more file into the checkout, :data:`BUNDLE_NAME`: a git bundle the
server made from the provider (:func:`make_bundle`, the credential passed to
``git`` in its environment, never on disk nor in its argv), holding every
branch as ``refs/remotes/origin/<b>``, every tag, the checked-out commit
(``refs/xtm/checkout``), the default branch (``refs/xtm/default/<b>``) and
the checked-out branch (``refs/xtm/branch/<b>``).

Every command run in a workspace holding a bundle starts with
:data:`HISTORY_PRELUDE` (:func:`with_history`): from its directory up to the
workspace root, the first checkout with a bundle and no ``.git`` gets one
built from it, in the container only (``IGNORED_PATTERNS`` keeps ``.git/``
out of the manifest): ``origin/*``, ``origin/HEAD``, ``HEAD`` on the
checked-out branch at the checked-out commit, the index read from it and the
files a narrow checkout does not hold marked skip-worktree, so ``git status``
is clean on an untouched checkout (``core.fileMode`` is off: a checkout does
not keep the executable bit, and a commit from it never changes a mode).
The build needs ``git`` in the image the command runs on: without it, or when
it fails, the command runs with no ``.git`` and its answer says so
(:func:`not_built_words`). The bundle is never a change of the
checkout (:func:`is_bundle_name`), so ``create_github_commit(from_checkout)``
and ``sandbox_checkout_status`` are unchanged.

Generic: no provider is known here; :func:`make_bundle` takes a clone URL and
the HTTP header that authenticates it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from time import monotonic

logger = logging.getLogger(__name__)

#: The file a history checkout carries at its root (one of ``checkout.CHECKOUT_FILES``).
BUNDLE_NAME = ".xtm-history.bundle"
#: Bytes a bundle may take at most: over it the checkout is written without history, and the answer says so.
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
#: Seconds the server's fetch of the history may take.
FETCH_TIMEOUT_SECONDS = 300
#: Bytes of fetched packs over which the server computes the deltas again before it makes the bundle (:func:`_repack`).
REPACK_OVER_BYTES = 256 * 1024 * 1024
#: Seconds a repack may take, and the seconds after the start of the fetch by which it has ended: the rest of the
#: tool call's time writes the checkout.
REPACK_TIMEOUT_SECONDS, REPACK_DEADLINE_SECONDS = 90, 150
#: What a repack may use: two threads, 64 MiB of delta window each, no delta search in a file over 64 MiB. A
#: 528 MB history peaked at 764 MB of memory with them.
REPACK_LIMITS = (
    *("-c", "pack.threads=2"),
    *("-c", "pack.windowMemory=64m"),
    *("-c", "pack.deltaCacheSize=64m"),
    *("-c", "core.bigFileThreshold=64m"),
)
#: One repack at a time in a process; the wait counts in the repack's seconds.
_REPACKING = asyncio.Semaphore(1)


def is_bundle_name(name: str) -> bool:
    """Whether *name* (a file name or a path) names a checkout's history bundle."""
    return name.rsplit("/", 1)[-1] == BUNDLE_NAME


def holds_bundle(paths: Iterable[str]) -> bool:
    """Whether the workspace *paths* hold a history bundle anywhere."""
    return any(is_bundle_name(str(p)) for p in paths)


def bundle_path(root: str) -> str:
    """Where the history bundle of the checkout at *root* sits."""
    return f"{root}/{BUNDLE_NAME}" if root else BUNDLE_NAME


def stale_bundle_paths(root: str, *, writes_bundle: bool) -> list[str]:
    """The workspace paths a rewrite of the checkout at *root* removes: the bundle an earlier ``history=true``
    checkout left, when the new tree writes none. A narrow checkout replaces only its sub_paths, so without this
    the prelude would build ``.git`` from the old bundle, at the old commit, against the new tree.
    """
    return [] if writes_bundle else [bundle_path(root)]


#: What :data:`HISTORY_PRELUDE` writes in its note file when it left a history checkout without ``.git``.
NO_GIT, BUILD_FAILED = "no-git", "failed"

#: Run before a command (``sh -c HISTORY_PRELUDE xtm-history <workspace root> <note file> <argv...>``): builds
#: the ``.git`` of the nearest checkout that carries a bundle, then runs the command. An image without git and a
#: build that fails leave no ``.git``: the note file says which, and the command runs as it would have. The identity
#: and ``safe.directory`` are given through ``GIT_CONFIG_*`` (another user than the command's owns the files).
HISTORY_PRELUDE = r"""set -u
ws="$1"; note="$2"; shift 2
export GIT_CONFIG_COUNT=3 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*' \
  GIT_CONFIG_KEY_1=user.name GIT_CONFIG_VALUE_1=xtm-one GIT_CONFIG_KEY_2=user.email \
  GIT_CONFIG_VALUE_2=xtm-one@localhost GIT_TERMINAL_PROMPT=0
d=$(pwd)
while :; do
  if [ -f "$d/.xtm-history.bundle" ]; then
    if [ -e "$d/.git" ]; then :
    elif ! command -v git >/dev/null 2>&1; then echo no-git >"$note"
    else
      t=$(mktemp -d "${TMPDIR:-/tmp}/xtm-history.XXXXXX")
      # Never on the left of && or ||: set -e is ignored there, and a half-built .git would be moved in.
      (
        set -e
        export GIT_DIR="$t" GIT_WORK_TREE="$d"
        g() { git -c init.defaultBranch=xtm-unborn "$@"; }
        g init -q
        g config core.fileMode false
        g fetch -q --no-write-fetch-head "$d/.xtm-history.bundle" '+refs/*:refs/*'
        head=$(g rev-parse -q --verify 'refs/xtm/checkout^{commit}')
        default=$(g for-each-ref --format='%(refname:lstrip=3)' refs/xtm/default/ | head -n 1)
        branch=$(g for-each-ref --format='%(refname:lstrip=3)' refs/xtm/branch/ | head -n 1)
        g config remote.origin.url "origin"
        g config remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'
        if [ -n "$default" ]; then g symbolic-ref refs/remotes/origin/HEAD "refs/remotes/origin/$default"; fi
        if [ -n "$branch" ]; then
          g update-ref "refs/heads/$branch" "$head"
          g symbolic-ref HEAD "refs/heads/$branch"
          g config "branch.$branch.remote" origin
          g config "branch.$branch.merge" "refs/heads/$branch"
        else
          g update-ref --no-deref HEAD "$head"
        fi
        g config --unset core.worktree >/dev/null 2>&1 || true
        mkdir -p "$t/info"
        printf '%s\n' .xtm-checkout .xtm-history.bundle .xtm/ >>"$t/info/exclude"
        g read-tree HEAD
        g ls-files -z --deleted | xargs -0 -r git update-index --skip-worktree --
        g update-index -q --refresh >/dev/null 2>&1 || true
      )
      [ $? -eq 0 ] && mv "$t" "$d/.git" 2>/dev/null
      rm -rf "$t" 2>/dev/null
      [ -e "$d/.git" ] || echo failed >"$note"
    fi
    break
  fi
  if [ "$d" = "$ws" ] || [ "$d" = / ]; then break; fi
  d=$(dirname "$d")
done
exec "$@"
"""


def with_history(argv: Iterable[str], workspace_root: str, note_path: str) -> tuple[str, ...]:
    """*argv* run after :data:`HISTORY_PRELUDE`, which stops its walk at *workspace_root* and writes why it built
    no ``.git`` to *note_path* (container paths, the note outside the workspace)."""
    return ("sh", "-c", HISTORY_PRELUDE, "xtm-history", workspace_root, note_path, *argv)


def not_built_words(note: str, image: str) -> str:
    """The answer line for the prelude's *note* on a command run on *image* (``""`` when it built or found one)."""
    state = note.strip()
    if state == NO_GIT:
        return (
            f"The checkout's git history was not built: the image {image!r} has no git, so a git call inside this "
            'command fails. Run git as the program of its own argv (argv=["git", "log", "-1"]): it goes to the first '
            "configured image that has it. For several git calls in one command, run a .py file with the script check."
        )
    if state == BUILD_FAILED:
        return (
            f"The checkout's git history was not built: git could not read {BUNDLE_NAME} on the image {image!r}, so "
            "a git call inside this command finds no repository."
        )
    return ""


class HistoryError(RuntimeError):
    """The history could not be bundled; ``str()`` says why, never with a credential."""


@dataclass(frozen=True)
class Bundle:
    data: bytes
    branches: int
    tags: int
    #: The commit the checkout is pinned at.
    commit: str = ""
    #: The branch checked out, "" for a tag or a commit.
    branch: str = ""


def _branch_ref(name: str) -> bool:
    return bool(name) and not name.startswith("-") and ".." not in name and " " not in name


async def _git(args: list[str], *, env: Mapping[str, str], cwd: str, timeout: float, secret: str = "") -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env={**env},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        # The whole group: git runs its work in children (pack-objects, index-pack), which outlive it otherwise.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise HistoryError(f"git {args[0]} took over {int(timeout)} s") from exc
    if proc.returncode != 0:
        message = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["no output"]
        text = message[0][:300]
        if secret:
            text = text.replace(secret, "***")
        raise HistoryError(f"git {args[0]} failed: {text}")
    return out.decode("utf-8", errors="replace")


def _packed_bytes(work: str) -> int:
    """Bytes of the packs of the repository in *work*, what a bundle of it weighs."""
    with os.scandir(os.path.join(work, "repo.git", "objects", "pack")) as found:
        return sum(entry.stat().st_size for entry in found if entry.name.endswith(".pack"))


async def _repack(env: Mapping[str, str], work: str, *, seconds: float) -> None:
    """Compute the deltas of a large fetched history again, within *seconds*.

    A provider serves the deltas it has: many versions of one file, each pushed apart, stay stored almost whole,
    and the bundle would keep them. Only space is at stake: a repack that is refused, fails or runs out of time
    leaves the fetched pack as it was, and the bundle is made from it.
    """
    before = _packed_bytes(work)
    if before <= REPACK_OVER_BYTES or seconds <= 0:
        return
    started = monotonic()
    try:
        async with asyncio.timeout(seconds), _REPACKING:
            await _git(
                [*REPACK_LIMITS, "repack", "-a", "-d", "-f", "-q", "--window=10"], env=env, cwd=work, timeout=seconds
            )
    except (HistoryError, TimeoutError) as exc:
        logger.warning("history of %d bytes kept as fetched after %.1f s: %s", before, monotonic() - started, exc)
        return
    logger.info("history repacked from %d to %d bytes in %.1f s", before, _packed_bytes(work), monotonic() - started)


async def make_bundle(
    clone_url: str,
    *,
    ref: str,
    default_branch: str = "",
    auth_header: str = "",
    max_bytes: int = MAX_BUNDLE_BYTES,
    timeout: float = FETCH_TIMEOUT_SECONDS,
) -> Bundle:
    """A git bundle of every branch and tag of *clone_url*, *ref* (a branch, a tag or a commit) pinned.

    *ref* names a branch when ``origin/<ref>`` exists: that branch is recorded as the one checked out. An
    empty *ref* pins *default_branch*.

    *auth_header* (``Authorization: ...``) reaches ``git`` through ``GIT_CONFIG_*`` in its environment: never in
    its argv, a file or an error message. The work directory is removed whatever happens.
    """
    if shutil.which("git") is None:
        raise HistoryError("git is not installed on the server")
    work = tempfile.mkdtemp(prefix="xtm-history-")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": work,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_DIR": os.path.join(work, "repo.git"),
    }
    if auth_header:
        env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": auth_header}
    secret = auth_header.split(" ", 2)[-1] if auth_header else ""
    started = monotonic()
    try:
        await _git(["init", "-q", "--bare"], env=env, cwd=work, timeout=30)
        await _git(
            [
                "fetch",
                "-q",
                "--no-write-fetch-head",
                clone_url,
                "+refs/heads/*:refs/remotes/origin/*",
                "+refs/tags/*:refs/tags/*",
            ],
            env=env,
            cwd=work,
            timeout=timeout,
            secret=secret,
        )
        refs = (await _git(["for-each-ref", "--format=%(refname)"], env=env, cwd=work, timeout=30)).split()
        wanted = ref.strip() or default_branch
        if not wanted or wanted.startswith("-"):
            raise HistoryError(f"{wanted!r} is no ref to pin the checkout at")
        branch = wanted if f"refs/remotes/origin/{wanted}" in refs else ""
        target = (
            f"refs/remotes/origin/{wanted}"
            if branch
            else (f"refs/tags/{wanted}" if f"refs/tags/{wanted}" in refs else wanted)
        )
        try:
            resolved = (
                await _git(["rev-parse", "-q", "--verify", f"{target}^{{commit}}"], env=env, cwd=work, timeout=30)
            ).strip()
        except HistoryError as exc:
            raise HistoryError(f"{wanted} is no branch, tag or commit of the fetched history") from exc
        await _git(["update-ref", "refs/xtm/checkout", resolved], env=env, cwd=work, timeout=30)
        if _branch_ref(default_branch) and f"refs/remotes/origin/{default_branch}" in refs:
            await _git(
                ["update-ref", f"refs/xtm/default/{default_branch}", f"refs/remotes/origin/{default_branch}"],
                env=env,
                cwd=work,
                timeout=30,
            )
        if _branch_ref(branch):
            await _git(["update-ref", f"refs/xtm/branch/{branch}", resolved], env=env, cwd=work, timeout=30)
        await _repack(env, work, seconds=min(REPACK_TIMEOUT_SECONDS, started + REPACK_DEADLINE_SECONDS - monotonic()))
        out = os.path.join(work, "history.bundle")
        await _git(["bundle", "create", "-q", out, "--all"], env=env, cwd=work, timeout=timeout)
        size = os.path.getsize(out)
        if size > max_bytes:
            raise HistoryError(
                f"the history is {size // 1024 // 1024} MB, over the {max_bytes // 1024 // 1024} MB bound"
            )
        with open(out, "rb") as handle:
            data = handle.read()
        return Bundle(
            data=data,
            branches=sum(1 for r in refs if r.startswith("refs/remotes/origin/")),
            tags=sum(1 for r in refs if r.startswith("refs/tags/")),
            commit=resolved,
            branch=branch,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
