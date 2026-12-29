"""The commit messages the merge and rebase tools write.

A ruleset can require every commit message of a pull request to match a pattern
(Conventional Commits), and GitHub applies it to each commit even when the pull
request is squashed. So every commit ``merge_github_branch``, ``manage_github_pr
update_branch`` and ``rebase_github_branch`` word themselves has a subject the
content tools would keep (``contents._normalize_commit_message``: scope
``github``). A subject stays within :data:`MAX_HEADLINE` characters: a full SHA
is shortened, a long ref name is cut, and the full name then goes to the body.

A call stopped midway is recognised by the headline of the branch's tip
(:data:`ALIGNMENT_HEADLINE_RE`, :data:`RESOLUTION_HEADLINE_RE`). Both forms
match, the one written today and the unprefixed one of older builds
(``Take main's version of ...``), because branches holding the latter remain.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from ._common import _coerce_str
from .contents import _GIT_OBJECT_ID_RE, _normalize_commit_message

#: Longest subject written here, the batch suffix included (the default limit of commit linters).
MAX_HEADLINE = 100
_PREFIX = "chore(github): "
#: Room kept for the ``(k/n)`` suffix of a step split into several commits.
_PART_ROOM = len(" (99/99)")
_SHORT_SHA = 12
#: A ref name is never cut under this, so it stays recognisable.
_MIN_REF = 16


class CommitText(NamedTuple):
    """The subject and the body of a commit message."""

    headline: str
    body: str = ""

    @property
    def message(self) -> str:
        return f"{self.headline}\n\n{self.body}" if self.body else self.headline


#: An alignment commit (step 1 of a conflicting merge), the batch suffix of a split included.
ALIGNMENT_HEADLINE_RE = re.compile(
    r"^(?:Take|chore\(github\): take) .+'s version of \d+ conflicting files? before the merge(?: \(\d+/\d+\))?$"
)
#: One resolution commit of a split (step 3), its batch number and count captured.
RESOLUTION_HEADLINE_RE = re.compile(
    r"^(?:Resolve|chore\(github\): resolve) the merge of .+: \d+ files?(?: left by a stopped call)?"
    r" \((?P<part>\d+)/(?P<of>\d+)\)$"
)
#: Every headline of older builds: what surrounds the ref name, and the batch suffix.
_OLD_HEADLINE_RES = tuple(
    re.compile(rf"^(?P<before>{before})(?P<ref>.+)(?P<after>{after})(?P<part> \(\d+/\d+\))?$")
    for before, after in (
        ("Take ", r"'s version of \d+ conflicting files? before the merge"),
        ("Resolve the merge of ", r": \d+ files?(?: left by a stopped call)?"),
        ("Restore ", r"'s version of the files a (?:stopped|refused) merge needed"),
    )
)


def _short(ref: str, room: int) -> str:
    """*ref* in at most *room* characters: a full SHA abbreviated, a long name cut."""
    if _GIT_OBJECT_ID_RE.fullmatch(ref):
        return ref[:_SHORT_SHA]
    room = max(room, _MIN_REF)
    return ref if len(ref) <= room else f"{ref[: room - 3]}..."


def _around(before: str, ref: str, after: str) -> CommitText:
    """The subject ``<before><ref><after>`` with room for a batch suffix; the full ref in the body when shortened."""
    shown = _short(ref, MAX_HEADLINE - _PART_ROOM - len(_PREFIX) - len(before) - len(after))
    return CommitText(f"{_PREFIX}{before}{shown}{after}", "" if shown == ref else f"Ref: {ref}")


def _files(count: int, kind: str = "") -> str:
    return f"{count} {kind}file{'s' if count != 1 else ''}"


def merge_text(message: Any, ref: str, branch: str) -> str:
    """The message of a merge commit: the caller's, its subject made conforming, or the default one."""
    given = _coerce_str(message).strip()
    if given:
        return _normalize_commit_message(given, branch, "merge")
    room = MAX_HEADLINE - len(f"{_PREFIX}merge  into ")
    source = _short(ref, max(room // 2, room - len(branch)))
    target = _short(branch, room - len(source))
    full = [f"Ref: {ref}"] if source != ref else []
    full += [f"Branch: {branch}"] if target != branch else []
    return CommitText(f"{_PREFIX}merge {source} into {target}", "\n".join(full)).message


def alignment_text(ref: str, count: int) -> CommitText:
    """Step 1 of a conflicting merge: the conflicting files take the ref's version."""
    return _around("take ", ref, f"'s version of {_files(count, 'conflicting ')} before the merge")


def resolution_text(ref: str, count: int, *, left: bool = False) -> CommitText:
    """Step 3: the resolved contents; *left* when they finish a stopped call."""
    return _around("resolve the merge of ", ref, f": {_files(count)}{' left by a stopped call' if left else ''}")


def restore_text(branch: str, why: str) -> CommitText:
    """The undo of step 1 after a *why* (``stopped`` or ``refused``) merge."""
    return _around("restore ", branch, f"'s version of the files a {why} merge needed")


def replayed_text(headline: str) -> CommitText:
    """*headline* as a rebase writes it: one an older build of the merge tool wrote takes today's form.

    Only the exact texts of that tool match; the headline of anyone else's commit is kept as it is.
    """
    for pattern in _OLD_HEADLINE_RES:
        found = pattern.fullmatch(headline)
        if found:
            before = found["before"]
            text = _around(before[0].lower() + before[1:], found["ref"], found["after"])
            return CommitText(text.headline + (found["part"] or ""), text.body)
    return CommitText(headline)
