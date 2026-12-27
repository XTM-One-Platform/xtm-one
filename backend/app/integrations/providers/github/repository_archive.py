# SPDX-License-Identifier: Apache-2.0

"""A folder of a GitHub repository, read as the archive of the whole repository."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote, unquote, urlparse

from app.integrations.providers.github._common import _API_VERSION, GITHUB_API

_GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})


@dataclass(frozen=True, slots=True)
class GitHubFolder:
    """A folder of a GitHub repository; ``ref`` ``None`` is the default branch."""

    owner: str
    repo: str
    ref: str | None = None
    path: str = ""

    def archive_url(self) -> str:
        """The REST URL of the repository archive at the folder's ref."""
        base = f"{GITHUB_API}/repos/{quote(self.owner, safe='')}/{quote(self.repo, safe='')}/zipball"
        return f"{base}/{quote(self.ref, safe='')}" if self.ref else base

    def archive_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
        }


def parse_github_folder_url(url: str) -> GitHubFolder:
    """``https://github.com/<owner>/<repo>[/tree/<ref>[/<path>]]`` as a :class:`GitHubFolder`.

    The ref is the segment after ``tree``, as GitHub's own links read: a branch
    whose name holds a ``/`` cannot be told from a path and is not supported.
    Anything else (another host, a file link, a query) raises ``ValueError``.
    """
    try:
        parsed = urlparse(url.strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("The URL cannot be read.") from exc
    # GitHub's links percent-encode a folder or a ref ("Brand%20Assets"): the
    # archive names them decoded.
    segments = [unquote(segment) for segment in parsed.path.split("/") if segment]
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in _GITHUB_WEB_HOSTS
        or port is not None
        or parsed.username
        or parsed.query
        or parsed.fragment
        or len(segments) < 2
        or (len(segments) > 2 and (segments[2] != "tree" or len(segments) < 4))
        or any(segment in (".", "..") or "/" in segment or "\\" in segment for segment in segments)
    ):
        raise ValueError(
            "Use a GitHub folder URL: https://github.com/OWNER/REPO, optionally followed by /tree/BRANCH_OR_TAG/FOLDER."
        )
    repo = segments[1].removesuffix(".git")
    if not repo:
        raise ValueError("The URL names no repository.")
    if len(segments) == 2:
        return GitHubFolder(owner=segments[0], repo=repo)
    return GitHubFolder(owner=segments[0], repo=repo, ref=segments[3], path="/".join(segments[4:]))
