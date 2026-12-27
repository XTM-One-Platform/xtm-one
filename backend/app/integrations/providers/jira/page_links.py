"""The Atlassian pages a decision card links to."""

from __future__ import annotations

import re

from app.integrations.page_links import PageLink

_KEY = re.compile(r"/browse/([A-Z][A-Z0-9]+-\d+)")


def read_page_link(url: str, host: str) -> PageLink | None:
    """The ticket *url* opens, without a key when it names none; ``None`` outside an Atlassian site."""
    if not host.endswith(".atlassian.net"):
        return None
    match = _KEY.search(url)
    key = match.group(1) if match else ""
    return PageLink("ticket", key, key or "Jira")
