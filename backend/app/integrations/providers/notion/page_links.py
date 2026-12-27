"""The Notion pages a decision card links to."""

from __future__ import annotations

from app.integrations.page_links import PageLink


def read_page_link(url: str, host: str) -> PageLink | None:
    """The page *url* opens, on Notion or on a published site; ``None`` elsewhere."""
    if host in ("notion.so", "notion.site") or host.endswith((".notion.so", ".notion.site")):
        return PageLink("page", "", "Notion page")
    return None
