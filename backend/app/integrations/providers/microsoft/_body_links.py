"""The link targets of an Outlook body, each destination once and never cut in silence.

The mail and calendar readers answer a body as plain text, which drops every
anchor's target - among them the link of a cloud-file (reference) attachment -
so they list the targets beside it. In a long thread most of them are the same
signature links, quoted again with every message and wrapped by Safe Links in a
URL that differs at each occurrence. A Safe Link is therefore read as the
destination it carries, the links of the new message come before those of the
quoted history, and a list that stops at the limit says how many it leaves out.
"""

from __future__ import annotations

import re
from html import unescape as _html_unescape
from urllib.parse import unquote, urlsplit

#: Links one read lists, unless every one is asked for.
MAX_BODY_LINKS = 20

#: Hosts of the Safe Links wrapper: one per region, under these domains.
_SAFE_LINKS_DOMAINS = (".safelinks.protection.outlook.com", ".safelinks.protection.office365.us")
#: A link forwarded between protected mailboxes is wrapped once by each.
_MAX_UNWRAPS = 5

_TOKEN_RE = re.compile(
    r"""href\s*=\s*["'](?P<href>https?://[^"'\s>]+)["']"""
    r"""|(?P<quote><blockquote\b)|(?P<unquote></blockquote\s*>)"""
    r"""|(?P<thread><div[^>]*\bid\s*=\s*["'](?:x_)?(?:divRplyFwdMsg|appendonsend)["'])""",
    re.IGNORECASE,
)


def _safe_links_destination(url: str) -> str | None:
    """The http(s) URL a Safe Link carries in its ``url`` parameter, or ``None`` when *url* is not one."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if not host.endswith(_SAFE_LINKS_DOMAINS):
        return None
    for parameter in parts.query.split("&"):
        name, _, value = parameter.partition("=")
        if name.lower() != "url":
            continue
        destination = unquote(value)
        # The destination becomes one line of the answer: one that holds a
        # space or a control character stays wrapped.
        if re.match(r"https?://\S", destination, re.IGNORECASE) and not re.search(r"[\s\x00-\x1f\x7f]", destination):
            return destination
        return None
    return None


def link_destination(url: str) -> str:
    """*url*, or the destination it leads to when it is a Safe Link."""
    for _ in range(_MAX_UNWRAPS):
        destination = _safe_links_destination(url)
        if destination is None:
            break
        url = destination
    return url


def body_links(html: str | None) -> list[str]:
    """Every http(s) destination of a body, each once: the new message's, then the quoted history's."""
    new: dict[str, None] = {}
    quoted: dict[str, None] = {}
    depth = 0
    in_thread = False
    for token in _TOKEN_RE.finditer(html or ""):
        if token["href"]:
            links = quoted if in_thread or depth else new
            links.setdefault(link_destination(_html_unescape(token["href"])))
        elif token["quote"]:
            depth += 1
        elif token["unquote"]:
            depth = max(0, depth - 1)
        else:
            in_thread = True
    return list(new | quoted)


def format_body_links(html: str | None, heading: str, *, full: bool = False) -> str:
    """The *heading* block of a body's links, or ``""`` without one: ``MAX_BODY_LINKS`` of them, all when *full*."""
    links = body_links(html)
    if not links:
        return ""
    shown = links if full else links[:MAX_BODY_LINKS]
    lines = [f"{heading}:", *(f"- {url}" for url in shown)]
    if left := len(links) - len(shown):
        lines.append(f"[{left} more link{'s' if left > 1 else ''} left out; call again with full_lists=true for all]")
    return "\n".join(lines) + "\n"
