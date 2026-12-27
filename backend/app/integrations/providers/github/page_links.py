"""The GitHub pages a decision card links to, and the address of a reference."""

from __future__ import annotations

import re

from app.integrations.page_links import PageLink

_OBJECT = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/(pull|issues)/(\d+)")


def read_page_link(url: str, host: str) -> PageLink | None:
    """The pull request or issue *url* opens, ``None`` for any other page."""
    match = _OBJECT.match(url) if host == "github.com" else None
    if match is None:
        return None
    repo, number = match.group(2), match.group(4)
    if match.group(3) == "pull":
        return PageLink("pull_request", number, f"{repo} PR #{number}")
    return PageLink("issue", number, f"{repo} Issue #{number}")


def reference_address(repo: str, kind: str, number: int) -> str:
    """The page of the pull request or issue *number* of *repo* (``owner/name``)."""
    return f"https://github.com/{repo}/{'issues' if kind == 'issue' else 'pull'}/{number}"
