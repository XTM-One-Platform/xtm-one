"""Whether a pull request conflicts with the ones already in the merge queue (#7500).

GitHub reads a pull request CLEAN against its base alone, so one that conflicts with a
pull request queued ahead of it is accepted in the queue, turns UNMERGEABLE there and has
to be taken out. :func:`check_against_queue` runs before the enqueue, on GETs and GraphQL
reads only: each queue entry's commit is built on the previous one, so the last entry's
commit holds every pull request ahead, and the paths it and the pull request both changed
are merged from it.

It refuses only on a conflict it can prove:

- the verdict is git's (:func:`git_verdict`), not the wider one of the line merge
  ``merge_github_branch`` lands, which also settles JSON keys and refuses what is over a
  budget or would not parse;
- the lines come from an entry that is staying: every change the queue made to the path is
  traced to an entry GitHub does not read UNMERGEABLE (:func:`_changed_by`). One about to
  leave the queue may still be held by the commits built after it.

Anything else (a read that failed, a path over a budget, a rename, changes that only touch
and that git may place apart, the time bound) lets the pull request be queued, and the
answer says what was not checked.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
from itertools import pairwise
from typing import Any

from app.services.sandbox_workspace.rebase import git_conflict_regions

from . import _common
from ._common import _BASE_URL
from .merge import changed_on_both_sides
from .merge_hunks import PathMerge, describe_conflicts, line_merge

#: The queue entries, read with the pull request's facts so that an empty queue costs no read.
ENTRIES_FIELDS = (
    "entries(last: 100) { nodes { position state pullRequest { number }"
    " headCommit { oid parents(first: 1) { nodes { oid } } } } }"
)

#: Seconds the whole check may take, and the line merge within it: past them the pull request is queued unchecked.
CHECK_SECONDS = 30.0
MERGE_SECONDS = 20.0
#: Conflicting paths traced to the entry that changed them; the rest are counted.
MAX_TRACED_PATHS = 10
_MAX_NAMED = 5
#: What git reads of a file to call it a binary: a NUL byte in its first bytes.
_GIT_BINARY_PROBE = 8000


@dataclass(frozen=True)
class QueueEntry:
    """One pull request in the merge queue."""

    number: int
    #: GitHub reads it UNMERGEABLE: it is about to leave the queue.
    leaving: bool
    #: The commit the queue built for it and the one that commit is built on ('' while it is not built).
    commit: str = ""
    parent: str = ""


@dataclass(frozen=True)
class QueueCheck:
    """The check's outcome: a conflict that refuses the enqueue, or the sentence the queued answer carries."""

    conflict: str = ""
    note: str = ""


def queue_entries(queue: Any) -> tuple[QueueEntry, ...]:
    """The entries of a GraphQL ``mergeQueue`` read with :data:`ENTRIES_FIELDS`, first to merge first."""
    listed = queue.get("entries") if isinstance(queue, dict) else None
    nodes = listed.get("nodes") if isinstance(listed, dict) else None
    entries: list[tuple[int, QueueEntry]] = []
    for node in nodes or []:
        pull = node.get("pullRequest") if isinstance(node, dict) else None
        if not isinstance(pull, dict) or not isinstance(pull.get("number"), int):
            continue
        raw = node.get("headCommit")
        built: dict[str, Any] = raw if isinstance(raw, dict) else {}
        parents = (built.get("parents") or {}).get("nodes") or []
        position = node.get("position")
        entries.append(
            (
                position if isinstance(position, int) else len(entries),
                QueueEntry(
                    number=pull["number"],
                    leaving=str(node.get("state") or "").upper() == "UNMERGEABLE",
                    commit=str(built.get("oid") or ""),
                    parent=str(parents[0].get("oid") or "") if parents and isinstance(parents[0], dict) else "",
                ),
            )
        )
    return tuple(entry for _position, entry in sorted(entries, key=lambda item: item[0]))


def git_verdict(
    path: str, base: bytes | None, ours: bytes | None, theirs: bytes | None, *, moved: frozenset[str] | None
) -> PathMerge:
    """Whether a plain ``git merge`` of *path* conflicts: *ours* is the queue's version, *theirs* the pull request's.

    A path neither ``clean`` nor ``refused_by_git`` is one git's verdict cannot be told for: *moved* holds the old
    and new names of the renames of both sides, which git merges under the other name, None when they are not known.
    """
    if (base is None or ours is None or theirs is None) and (moved is None or path in moved):
        return PathMerge(path, reason="it may be a rename, which git merges under the other name")
    if ours is None or theirs is None:
        gone, kept = ("queue", "pull request") if ours is None else ("pull request", "queue")
        return PathMerge(path, reason=f"removed by the {gone}, changed by the {kept}", refused_by_git=True)
    old = base or b""
    if any(b"\0" in data[:_GIT_BINARY_PROBE] for data in (old, ours, theirs)):
        return PathMerge(path, reason="a binary file changed on both sides", refused_by_git=True)
    regions, unsure = git_conflict_regions(old, ours, theirs)
    if not regions:
        return (
            PathMerge(path, reason="its changes touch and git may merge them") if unsure else PathMerge(path, merged="")
        )
    return PathMerge(
        path,
        reason="added on both sides" if base is None else "",
        ours=_lines(ours),
        theirs=_lines(theirs),
        regions=regions,
        refused_by_git=True,
    )


def _lines(data: bytes) -> tuple[str, ...]:
    return tuple(line.rstrip("\r") for line in data.decode("utf-8", errors="replace").split("\n"))


async def check_against_queue(
    client: Any, headers: dict[str, str], repo: str, number: int, base: str, head: str, entries: tuple[QueueEntry, ...]
) -> QueueCheck:
    """Merge *head* on top of the queue without writing anything; an empty queue reads nothing."""
    if not entries:
        return QueueCheck()
    built = [index for index, entry in enumerate(entries) if entry.commit and not entry.leaving]
    if not built:
        return _not_made("GitHub has built no commit yet for the entries ahead")
    ahead = entries[: built[-1] + 1]
    try:
        async with asyncio.timeout(CHECK_SECONDS):
            checked = await _merge_on_top(client, headers, repo, number, base, head, ahead)
    except TimeoutError:
        return _not_made(f"it took more than {CHECK_SECONDS:g} seconds")
    late = [entry for entry in entries[len(ahead) :] if not entry.leaving]
    if late and checked.note:
        return QueueCheck(note=f"{checked.note} Not compared, GitHub has not built them yet: {_numbers(late)}.")
    return checked


async def _merge_on_top(
    client: Any, headers: dict[str, str], repo: str, number: int, base: str, head: str, ahead: tuple[QueueEntry, ...]
) -> QueueCheck:
    tip = ahead[-1].commit
    repo_url = f"{_BASE_URL}/repos/{repo}"
    sides = await changed_on_both_sides(client, headers, repo, repo_url, tip, head)
    if isinstance(sides, str):
        return _not_made(sides)
    merges: list[PathMerge] = []
    if sides.both:
        merged = await line_merge(
            client,
            headers,
            repo,
            repo_url,
            sides.merge_base,
            tip,
            head,
            list(sides.both),
            merge_one=partial(git_verdict, moved=sides.moved),
            seconds=MERGE_SECONDS,
        )
        if isinstance(merged, str):
            return _not_made(merged)
        merges = [merged.merges[path] for path in merged.conflicting]
    unknown = [merge.path for merge in merges if not merge.refused_by_git]
    conflicts = [merge for merge in merges if merge.refused_by_git]
    if conflicts:
        traced = await _changed_by(client, headers, repo, base, ahead, [m.path for m in conflicts[:MAX_TRACED_PATHS]])
        if traced is None:
            return _not_made("the queued pull request that changes a conflicting file could not be read")
        proven = [merge for merge in conflicts if traced.get(merge.path)]
        if proven:
            return QueueCheck(conflict=_conflict_text(proven, len(conflicts) - len(proven), traced, number, tip))
        unknown += [merge.path for merge in conflicts]
    note = (
        f" Checked before queueing against {tip[:12]}, the queue's commit for #{ahead[-1].number}: no conflict found."
    )
    if unknown:
        named = ", ".join(sorted(unknown)[:_MAX_NAMED])
        more = f" and {len(unknown) - _MAX_NAMED} more" if len(unknown) > _MAX_NAMED else ""
        note += f" Check not made for {named}{more}."
    if sides.incomplete:
        note += f" {sides.incomplete}"
    return QueueCheck(note=note)


async def _changed_by(
    client: Any, headers: dict[str, str], repo: str, base: str, ahead: tuple[QueueEntry, ...], paths: list[str]
) -> dict[str, list[int]] | None:
    """The staying entries that changed each path, none when another change of the queue is in it too.

    Read from the blob each queue commit and the base hold: a step between two staying entries that no staying
    entry made is one of an entry about to leave, whose lines may be the conflicting ones. None: not read.
    """
    staying = [entry for entry in ahead if entry.commit and not entry.leaving]
    if not all(entry.parent for entry in staying):
        return None
    tip = f"refs/heads/{base}"
    refs = [tip, *(ref for entry in staying for ref in (entry.parent, entry.commit))]
    unique = list(dict.fromkeys(refs))
    names = {(ref, path): f"b{i}_{j}" for i, ref in enumerate(unique) for j, path in enumerate(paths)}
    owner, name = repo.split("/", 1)
    variables: dict[str, Any] = {"owner": owner, "name": name}
    variables |= {alias: f"{ref}:{path}" for (ref, path), alias in names.items()}
    data, err = await _common.gh_graphql(
        client,
        headers,
        f"query($owner: String!, $name: String!, {', '.join(f'${alias}: String!' for alias in names.values())}) {{"
        " repository(owner: $owner, name: $name) {"
        f" {' '.join(f'{alias}: object(expression: ${alias}) {{ oid }}' for alias in names.values())} }} }}",
        variables,
        action=f"read the files of the merge queue in {repo}",
    )
    held = (data or {}).get("repository")
    if err or not isinstance(held, dict):
        return None

    def blob(ref: str, path: str) -> str:
        found = held.get(names[ref, path])
        return str(found.get("oid") or "") if isinstance(found, dict) else ""

    traced: dict[str, list[int]] = {}
    for path in paths:
        steps = [(tip, staying[0].parent), *((a.commit, b.parent) for a, b in pairwise(staying))]
        untold = any(blob(before, path) != blob(after, path) for before, after in steps)
        changed = [entry.number for entry in staying if blob(entry.parent, path) != blob(entry.commit, path)]
        traced[path] = [] if untold else changed
    return traced


def _conflict_text(proven: list[PathMerge], others: int, traced: dict[str, list[int]], number: int, tip: str) -> str:
    ahead = sorted({pull for merge in proven for pull in traced[merge.path]})
    changed = "\n".join(f"- {merge.path}: changed by {_joined(traced[merge.path])}" for merge in proven)
    more = f"\n{others} more file(s) may conflict too." if others else ""
    return (
        f"it conflicts with {_joined(ahead)}, already in the queue ahead of it (checked against the queue's commit "
        f"{tip[:12]}). Nothing was written. Call `merge_github_pr` again once {_joined(ahead)} merged or left the "
        f"queue: after a merge the conflict is with the base, and `manage_github_pr` action='update_branch' names "
        f"the hunks to resolve.\n{changed}{more}\n{describe_conflicts(proven, 'merge queue', f'#{number}')}"
    )


def _not_made(why: str) -> QueueCheck:
    reason = why.removeprefix("Error: ").rstrip(".")
    return QueueCheck(note=f" Check against the pull requests already queued not made: {reason}.")


def _joined(numbers: list[int]) -> str:
    return ", ".join(f"#{number}" for number in numbers)


def _numbers(entries: list[QueueEntry]) -> str:
    return _joined([entry.number for entry in entries])
