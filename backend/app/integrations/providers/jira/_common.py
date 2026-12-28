"""Shared helpers for the Atlassian Jira integration package.

Holds the constants, credential parsing, HTTP wrapper, Atlassian Document
Format (ADF) conversion, and the issue / custom-field formatters used by every
Jira domain module. Mirrors the ``opencti/_common.py`` split.

Token format passed by the dispatcher: ``cloud_id||access_token`` (compound,
split by ``||``). The Atlassian ``cloud_id`` is prepended by ``_get_token`` in
``integration_tools.py`` from the integration's ``extra_config``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.http import (
    AutoRefreshClient,
    bearer_auth_headers,
    parse_compound_token,
    safe_request,
)

logger = logging.getLogger(__name__)

_PROVIDER = "Jira"
_SOURCE = "integration:jira"
_BASE_URL = "https://api.atlassian.com"

# Truncate large ADF descriptions / comment bodies for LLM context.
_MAX_BODY_CHARS = 4_000
# Per-field cap when rendering arbitrary custom-field values.
_MAX_FIELD_CHARS = 500
# A single comment read on purpose (get_jira_comment): the whole body, bounded
# only against a pathological payload.
_MAX_FULL_COMMENT_CHARS = 50_000
# Jira Cloud caps most list endpoints at 50/100; keep a single ceiling.
_MAX_PAGE = 100


# ---------------------------------------------------------------------------
# Credentials + URL builders
# ---------------------------------------------------------------------------


def parse_jira_token(compound: str) -> tuple[str, str]:
    """Split ``cloud_id||access_token`` into ``(site_base_url, access_token)``.

    ``site_base_url`` is ``https://api.atlassian.com/ex/jira/{cloud_id}`` with
    whitespace stripped from both halves so the bearer header and URLs never
    carry stray whitespace/control characters (which httpx rejects). Returns an
    empty ``site_base_url`` when no cloud_id is present so the caller degrades
    gracefully instead of issuing requests against an invalid site.
    """
    cloud_id, token = parse_compound_token(compound, 2)
    cloud_id = (cloud_id or "").strip()
    token = (token or "").strip()
    if cloud_id:
        return f"{_BASE_URL}/ex/jira/{cloud_id}", token
    return "", token


#: A browse link built on the OAuth API gateway (#3924): ``https://api.atlassian.com/ex/jira/<cloud_id>/browse/<KEY>``.
#: Atlassian answers it with a login redirect and a 404; a person opens ``<site_url>/browse/<KEY>``.
_GATEWAY_BROWSE = re.compile(r"^https://api\.atlassian\.com/ex/jira/([^/?#]+)/browse/([A-Za-z][A-Za-z0-9_]*-\d+)/?$")


def site_url_of(extra: dict[str, Any] | None) -> str:
    """The Jira site a person opens (``https://<site>.atlassian.net``) from an integration's ``extra_config``.

    ``site_url`` when the connect stored it (#3924), else the ``url`` of the
    accessible site whose id is the ``cloud_id`` (stored by every connect since
    the accessible resources are read), else ``""``: never the API gateway.
    """
    extra = extra or {}
    site = str(extra.get("site_url") or "").strip()
    if site:
        return site.rstrip("/")
    cloud_id = str(extra.get("cloud_id") or "").strip()
    for entry in extra.get("sites") or []:
        if isinstance(entry, dict) and cloud_id and str(entry.get("id") or "").strip() == cloud_id:
            return str(entry.get("url") or "").strip().rstrip("/")
    return ""


def browse_url(site_url: str, key: str) -> str:
    """The link a person opens for issue *key*: ``<site_url>/browse/<key>``, ``""`` without a site or a key."""
    site = (site_url or "").strip().rstrip("/")
    key = (key or "").strip()
    return f"{site}/browse/{key}" if site and key else ""


def person_browse_url(url: str | None, site_url: str) -> str | None:
    """*url* as a person can open it (#3924).

    A browse link built on the API gateway becomes ``<site_url>/browse/<KEY>``,
    or ``None`` without a site (the key is shown without a link); any other URL
    is returned unchanged.
    """
    parts = gateway_browse_parts(url)
    if parts is None:
        return url
    return browse_url(site_url, parts[1]) or None


def gateway_browse_parts(url: str | None) -> tuple[str, str] | None:
    """``(cloud_id, key)`` of a browse link wrongly built on the API gateway, else ``None`` (#3924)."""
    match = _GATEWAY_BROWSE.match((url or "").strip())
    return (match.group(1), match.group(2)) if match else None


async def fetch_site_url(token: str, cloud_id: str) -> str:
    """Read the site URL of *cloud_id* from the OAuth accessible resources, ``""`` when it cannot be read.

    For an integration connected before the site URL was stored (#3924); the
    caller caches the answer in the integration's ``extra_config``.
    """
    if not (token or "").strip() or not (cloud_id or "").strip():
        return ""
    try:
        async with egress_client(timeout=15) as client:
            resp = await client.get(
                f"{_BASE_URL}/oauth/token/accessible-resources",
                headers={"Authorization": f"Bearer {token.strip()}", "Accept": "application/json"},
            )
        if not resp.is_success:
            logger.warning("Jira accessible resources read failed (HTTP %d)", resp.status_code)
            return ""
        resources = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Jira accessible resources read failed: %s", type(exc).__name__)
        return ""
    for entry in resources if isinstance(resources, list) else []:
        if isinstance(entry, dict) and str(entry.get("id") or "").strip() == cloud_id.strip():
            return str(entry.get("url") or "").strip().rstrip("/")
    return ""


def api3(base: str) -> str:
    """Jira Platform REST API v3 root."""
    return f"{base}/rest/api/3"


def agile(base: str) -> str:
    """Jira Software (Agile) REST API root."""
    return f"{base}/rest/agile/1.0"


def jsm(base: str) -> str:
    """Jira Service Management REST API root."""
    return f"{base}/rest/servicedeskapi"


def jira_headers(token: str) -> dict[str, str]:
    """Build the standard ``Authorization: Bearer`` + ``Accept`` header dict.

    Uses :func:`bearer_auth_headers`, which guards against blank tokens so an
    empty credential surfaces as a clear error instead of an illegal
    ``Authorization: Bearer`` header.
    """
    return bearer_auth_headers(token, extra={"Accept": "application/json"})


class RefreshableHeaders(dict):
    """Header dict that also carries the dispatcher-supplied OAuth refresh hook.

    Atlassian access tokens expire after ~1 hour. The domain modules all pass
    the same shared ``headers`` dict into :func:`jira_request`, so attaching
    the refresh callback to that dict lets the HTTP wrapper route the call
    through :class:`AutoRefreshClient` — which refreshes on 401/403, retries
    once, and mutates this shared dict in place so every subsequent tool call
    picks up the fresh token — without threading an extra argument through
    every register()/tool signature.
    """

    refresh_fn: Any = None


def make_refreshable_headers(headers: dict[str, str], refresh_fn: Any) -> RefreshableHeaders:
    """Wrap *headers* so :func:`jira_request` can auto-refresh on 401/403."""
    wrapped = RefreshableHeaders(headers)
    wrapped.refresh_fn = refresh_fn
    return wrapped


# ---------------------------------------------------------------------------
# HTTP wrapper
# ---------------------------------------------------------------------------


async def jira_request(
    method: str,
    url: str,
    action: str,
    *,
    timeout: float = 30.0,
    expected_statuses: set[int] | None = None,
    follow_redirects: bool = False,
    **kwargs: Any,
) -> tuple[httpx.Response | None, str | None]:
    """Execute a Jira HTTP request via the shared ``safe_request`` helper.

    Opens a short-lived async client (the integration tool surface is mostly
    one request per call), applies standardised error handling + 429 retry, and
    returns ``(response, None)`` on success or ``(None, error_string)`` on
    failure (or ``(response, error_string)`` when ``expected_statuses`` is set,
    so callers can branch on a benign 404/403).

    When the caller's ``headers`` is a :class:`RefreshableHeaders` (built by
    ``build_tools`` with the dispatcher's ``refresh_fn``), the request routes
    through :class:`AutoRefreshClient` so an expired Atlassian access token is
    refreshed and the request retried instead of surfacing "re-authorize".
    """
    refresh_fn = getattr(kwargs.get("headers"), "refresh_fn", None)
    if refresh_fn is not None:
        if follow_redirects:
            kwargs["follow_redirects"] = True
        async with AutoRefreshClient(kwargs["headers"], refresh_fn, timeout=int(timeout)) as client:
            return await safe_request(
                client,
                method,
                url,
                _PROVIDER,
                action,
                expected_statuses=expected_statuses,
                **kwargs,
            )
    async with egress_client(timeout=timeout, follow_redirects=follow_redirects) as client:
        return await safe_request(
            client,
            method,
            url,
            _PROVIDER,
            action,
            expected_statuses=expected_statuses,
            **kwargs,
        )


def clamp(count: Any, default: int, ceiling: int = _MAX_PAGE) -> int:
    """Coerce a model-supplied count into a sane positive int <= ceiling."""
    try:
        value = int(count)
    except (TypeError, ValueError):
        return default
    if value < 1:
        return default
    return min(value, ceiling)


# ---------------------------------------------------------------------------
# Atlassian Document Format (ADF) <-> plain text
# ---------------------------------------------------------------------------


# A user mention in agent-written text, the Jira wiki syntax: [~accountid:ID].
_MENTION_TOKEN = re.compile(r"\[~accountid:([A-Za-z0-9:_-]+)\]")


def _line_to_inline(line: str) -> list[dict[str, Any]]:
    """Split one line into text nodes and ADF ``mention`` nodes."""
    nodes: list[dict[str, Any]] = []
    cursor = 0
    for match in _MENTION_TOKEN.finditer(line):
        if match.start() > cursor:
            nodes.append({"type": "text", "text": line[cursor : match.start()]})
        nodes.append({"type": "mention", "attrs": {"id": match.group(1)}})
        cursor = match.end()
    if cursor < len(line):
        nodes.append({"type": "text", "text": line[cursor:]})
    return nodes


def text_to_adf(text: str) -> dict[str, Any]:
    """Wrap a plain-text string in a minimal Atlassian Document Format doc.

    Each line becomes a paragraph so line breaks survive, and each
    ``[~accountid:ID]`` token becomes a ``mention`` node, so the person is
    notified. Used by every tool that writes a rich-text field (description,
    comment body, worklog comment).
    """
    content: list[dict[str, Any]] = []
    for line in (text or "").split("\n"):
        node: dict[str, Any] = {"type": "paragraph", "content": _line_to_inline(line)}
        content.append(node)
    if not content:
        content = [{"type": "paragraph", "content": []}]
    return {"type": "doc", "version": 1, "content": content}


# Markdown the CTEM ticket bodies are written in (#5688), rendered to ADF by markdown_to_adf.
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_BULLET = re.compile(r"^\s*[-*]\s+(.*)$")
_MD_ORDERED = re.compile(r"^\s*(\d{1,4})[.)]\s+(.*)$")
_MD_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_MD_INLINE = re.compile(
    r"\[((?:\\.|[^\]\\\n])+)\]\((https?://[^)\s]+)\)"  # [text](url), \[ and \] escaped in text
    r"|\*\*([^*\n]+)\*\*"  # **bold**
    r"|`([^`\n]+)`"  # `code`
    r"|(https?://[^\s<>()]+[^\s<>().,;:!?'\"])"  # a bare URL
)


def _md_inline(text: str) -> list[dict[str, Any]]:
    """ADF inline nodes of one Markdown line: links, bold, code, bare URLs and mention tokens."""
    nodes: list[dict[str, Any]] = []
    cursor = 0
    for match in _MD_INLINE.finditer(text):
        if match.start() > cursor:
            nodes.extend(_line_to_inline(text[cursor : match.start()]))
        label, href, bold, code, bare = match.groups()
        if href:
            label_text = re.sub(r"\\(.)", r"\1", label)
            nodes.append({"type": "text", "text": label_text, "marks": [{"type": "link", "attrs": {"href": href}}]})
        elif bold:
            nodes.extend(
                {**n, "marks": [*n.get("marks", []), {"type": "strong"}]} if n["type"] == "text" else n
                for n in _md_inline(bold)
            )
        elif code:
            nodes.append({"type": "text", "text": code, "marks": [{"type": "code"}]})
        else:
            nodes.append({"type": "text", "text": bare, "marks": [{"type": "link", "attrs": {"href": bare}}]})
        cursor = match.end()
    if cursor < len(text):
        nodes.extend(_line_to_inline(text[cursor:]))
    return nodes


_ADF_MARKS = {"strong": "**", "em": "_", "strike": "~~", "code": "`"}
#: The ADF containers :func:`adf_to_marked_text` writes without naming them: their text says what they hold.
_ADF_PLAIN = frozenset({"doc", "paragraph", "heading", "bulletList", "orderedList", "listItem", "codeBlock"})


def _adf_run(node: dict[str, Any]) -> tuple[str, str, str]:
    """The opening marks, the text and the closing marks of one ADF text node."""
    marks = [m for m in node.get("marks") or [] if isinstance(m, dict)]
    kinds = [str(m.get("type") or "") for m in marks]
    signs = "".join(sorted(_ADF_MARKS.get(kind, f"<{kind}>") for kind in kinds if kind != "link"))
    href = next((str((m.get("attrs") or {}).get("href") or "") for m in marks if m.get("type") == "link"), "")
    return (f"{signs}[", node.get("text", ""), f"]({href}){signs}") if href else (signs, node.get("text", ""), signs)


def adf_to_marked_text(node: Any) -> str:
    """An ADF tree as text that keeps what a person can change in it (#6448).

    Unlike :func:`adf_to_text`, a struck, bold or linked text keeps its marks, a list its order, and a node
    that holds no text (an image, a date, a task's box) is named, so two bodies that differ read differently.
    Consecutive runs with the same marks are joined: the split of a text into nodes is Jira's own.
    """
    if not isinstance(node, dict):
        return str(node or "")
    kind = str(node.get("type") or "")
    if kind == "hardBreak":
        return "\n"
    if kind == "rule":
        return "---\n"
    out: list[str] = []
    if kind not in _ADF_PLAIN:
        attrs = node.get("attrs") or {}
        named = " ".join(str(attrs[k]) for k in ("id", "url", "text", "state", "timestamp") if attrs.get(k))
        out.append(f"[{kind}{' ' + named if named else ''}]")
    open_run: tuple[str, str, str] | None = None
    for index, child in enumerate(node.get("content") or []):
        if isinstance(child, dict) and child.get("type") == "text":
            run = _adf_run(child)
            if open_run is not None and (open_run[0], open_run[2]) == (run[0], run[2]):
                open_run = (run[0], open_run[1] + run[1], run[2])
                continue
            if open_run is not None:
                out.append("".join(open_run))
            open_run = run
            continue
        if open_run is not None:
            out.append("".join(open_run))
            open_run = None
        if kind == "orderedList":
            out.append(f"{int((node.get('attrs') or {}).get('order') or 1) + index}. ")
        elif kind == "bulletList":
            out.append("- ")
        out.append(adf_to_marked_text(child))
    if open_run is not None:
        out.append("".join(open_run))
    text = "".join(out)
    return text if kind in {"doc", "bulletList", "orderedList", "listItem"} or text.endswith("\n") else text + "\n"


def markdown_to_adf(text: str) -> dict[str, Any]:
    """A small Markdown subset as an Atlassian Document Format doc (#5688), so a Jira body reads like GitHub's.

    ``#`` headings, ``-`` / ``*`` bullet lists, ``1.`` ordered lists, fenced code blocks, ``---``
    rules and paragraphs (consecutive lines joined by hard breaks); inline ``[text](url)`` and bare
    URLs become links, ``**bold**`` strong, `` `code` `` code, and ``[~accountid:ID]`` a mention.
    """
    content: list[dict[str, Any]] = []
    paragraph: list[str] = []
    items: list[str] = []
    kind = ""
    start = 1

    def flush() -> None:
        nonlocal paragraph, items, kind
        if paragraph:
            inline: list[dict[str, Any]] = []
            for i, line in enumerate(paragraph):
                if i:
                    inline.append({"type": "hardBreak"})
                inline.extend(_md_inline(line))
            content.append({"type": "paragraph", "content": inline})
            paragraph = []
        if items:
            list_items = [
                {"type": "listItem", "content": [{"type": "paragraph", "content": _md_inline(item)}]} for item in items
            ]
            node: dict[str, Any] = {"type": kind, "content": list_items}
            if kind == "orderedList":
                node["attrs"] = {"order": start}
            content.append(node)
            items, kind = [], ""

    lines = (text or "").split("\n")
    at = 0
    while at < len(lines):
        line = lines[at]
        at += 1
        if line.strip().startswith("```"):
            flush()
            language = line.strip()[3:].strip()
            code: list[str] = []
            while at < len(lines) and not lines[at].strip().startswith("```"):
                code.append(lines[at])
                at += 1
            at += 1
            block: dict[str, Any] = {"type": "codeBlock", "content": [{"type": "text", "text": "\n".join(code)}]}
            if language:
                block["attrs"] = {"language": language}
            if not code:
                block["content"] = []
            content.append(block)
            continue
        if not line.strip():
            flush()
            continue
        if _MD_RULE.match(line):
            flush()
            content.append({"type": "rule"})
            continue
        heading = _MD_HEADING.match(line)
        if heading:
            flush()
            content.append(
                {"type": "heading", "attrs": {"level": len(heading.group(1))}, "content": _md_inline(heading.group(2))}
            )
            continue
        ordered = _MD_ORDERED.match(line)
        bullet = None if ordered else _MD_BULLET.match(line)
        if ordered or bullet:
            wanted = "orderedList" if ordered else "bulletList"
            if paragraph or (items and kind != wanted):
                flush()
            if not items and ordered:
                start = int(ordered.group(1))
            kind = wanted
            items.append(ordered.group(2) if ordered else bullet.group(1))  # type: ignore[union-attr]
            continue
        if items:
            flush()
        paragraph.append(line)
    flush()
    if not content:
        content = [{"type": "paragraph", "content": []}]
    return {"type": "doc", "version": 1, "content": content}


_ADF_BLOCK_TYPES = {
    "paragraph",
    "heading",
    "blockquote",
    "listItem",
    "codeBlock",
    "rule",
    "tableRow",
}


def adf_to_text(node: Any) -> str:
    """Recursively extract readable plain text from an ADF tree.

    Block-level nodes (paragraphs, headings, list items, ...) are separated by
    newlines and ``hardBreak`` nodes become line breaks, so the rendered text
    keeps a reasonable shape for the LLM. Plain strings pass through unchanged.
    """
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return str(node)
    node_type = node.get("type")
    if node_type == "text":
        return node.get("text", "")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "mention":
        attrs = node.get("attrs") or {}
        return attrs.get("text") or f"@{attrs.get('id', '')}"
    inner = "".join(adf_to_text(child) for child in node.get("content", []))
    if node_type in _ADF_BLOCK_TYPES:
        return inner + "\n"
    return inner


def body_text(body: Any) -> str:
    """Normalise a Jira body (plain string or ADF dict) to stripped text."""
    if body is None:
        return ""
    if isinstance(body, str):
        return body.strip()
    if isinstance(body, dict):
        return adf_to_text(body).strip()
    return str(body).strip()


def truncate(text: str, limit: int = _MAX_FIELD_CHARS) -> str:
    """Trim *text* to *limit* characters with an ellipsis marker."""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def truncate_body(text: str, limit: int = _MAX_BODY_CHARS, *, read_more: str = "") -> str:
    """Trim a long body, saying how much was cut and how to read the rest.

    A bare ``...`` reads as the end of the text; an agent summarizing a ticket
    must know the comment continues.
    """
    text = text or ""
    if len(text) <= limit:
        return text
    hint = f"; {read_more}" if read_more else ""
    return f"{text[:limit]}... [truncated: {limit:,} of {len(text):,} characters{hint}]"


def comment_body(comment: dict[str, Any], issue_key: str) -> str:
    """A comment body up to the body cap, pointing at ``get_jira_comment`` past it."""
    return truncate_body(
        body_text(comment.get("body")),
        read_more=(
            f"read it in full with get_jira_comment(issue_key='{issue_key}', comment_id='{comment.get('id', '?')}')"
        ),
    )


# ---------------------------------------------------------------------------
# Field value formatting
# ---------------------------------------------------------------------------


def format_field_value(value: Any) -> str:
    """Render an arbitrary Jira field value (system or custom) as readable text.

    Handles the common Jira shapes: scalars, option objects (``{"value": ...}``),
    named objects (priority/status/resolution ``{"name": ...}``), user objects
    (``{"displayName": ...}``), ADF rich text (``{"type": "doc", ...}``), and
    lists of any of those. Falls back to a compact ``str`` for unknown shapes.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        rendered = [format_field_value(item) for item in value]
        return ", ".join(part for part in rendered if part)
    if isinstance(value, dict):
        if value.get("type") == "doc":  # ADF rich-text field
            return body_text(value)
        for key in (
            "displayName",
            "name",
            "value",
            "emailAddress",
            "key",
            "label",
            "text",
            "id",
        ):
            if value.get(key):
                return str(value[key])
        # Unknown object shape (e.g. a custom field whose value is an object
        # with none of the keys above): fall back to a compact str rather than
        # silently dropping the value, which would hide real custom-field data.
        return str(value)
    return str(value)


def _format_custom_fields(
    fields: dict[str, Any], names: dict[str, str] | None, named: list[str] | None = None
) -> list[str]:
    """Render every populated ``customfield_*`` value as ``Label: value`` lines.

    This is what makes custom fields (e.g. a "Github url" field) actually
    surface to the agent. ``names`` maps field IDs to human labels and is
    present when the issue was fetched with ``expand=names``; without it the
    field ID is shown so the agent can still cross-reference it. An empty value
    is skipped, unless the caller named the field: then it reads ``none``.
    """
    lines: list[str] = []
    for key, raw in fields.items():
        if not key.startswith("customfield_"):
            continue
        rendered = truncate(format_field_value(raw))
        if not rendered.strip():
            if key not in (named or []):
                continue
            rendered = "none"
        label = (names or {}).get(key, key)
        lines.append(f"  {label}: {rendered}")
    return lines


def format_attachment(a: dict[str, Any]) -> str:
    """One line for a Jira attachment: name, size, type, id, author, date, content URL."""
    size_kb = round((a.get("size") or 0) / 1024, 1)
    author = (a.get("author") or {}).get("displayName", "?")
    line = (
        f"{a.get('filename', '?')} ({size_kb} KB, {a.get('mimeType', '?')}) "
        f"- id: {a.get('id', '?')}, by {author} on {(a.get('created') or '?')[:10]}"
    )
    if a.get("content"):
        line += f" - download: {a['content']}"
    return line


# Long text in a list of up to 50 issues; get_jira_issue reads it whole.
_MAX_LIST_TEXT_CHARS = 300

# Standard fields a list row lays out by itself, in the order it shows them.
_LIST_HEAD_FIELDS = (("Type", "issuetype"), ("Status", "status"), ("Priority", "priority"))
_LIST_OWNER_FIELDS = (("Assignee", "assignee"), ("Reporter", "reporter"))
_LIST_FACT_FIELDS = (
    ("Labels", "labels"),
    ("Components", "components"),
    ("Fix Versions", "fixVersions"),
    ("Created", "created"),
    ("Updated", "updated"),
    ("Due", "duedate"),
    ("Resolution", "resolution"),
    ("Resolved", "resolutiondate"),
    ("Parent", "parent"),
    ("Description", "description"),
)
_LIST_FIELDS = frozenset(
    {"summary"} | {field for _, field in (*_LIST_HEAD_FIELDS, *_LIST_OWNER_FIELDS, *_LIST_FACT_FIELDS)}
)
# Asked for as fields, answered beside them: at the top level of the issue.
_TOP_LEVEL_FIELDS = frozenset({"id", "key", "issuekey"})


def named_fields(requested: list[str] | None) -> list[str]:
    """The field ids a caller named one by one, without wildcards and exclusions.

    ``*all`` / ``*navigable`` name no field, and ``-comment`` takes one out, so
    a field both named and excluded is not expected in the answer.
    """
    requested = requested or []
    excluded = {field[1:] for field in requested if field.startswith("-")}
    return [f for f in dict.fromkeys(requested) if not f.startswith(("*", "-")) and f not in excluded]


def _parent_text(parent: dict[str, Any]) -> str:
    return f"{parent.get('key', '?')} - {(parent.get('fields') or {}).get('summary', '?')}"


def _link_text(link: dict[str, Any]) -> str:
    kind = link.get("type") or {}
    for side in ("outward", "inward"):
        other = link.get(f"{side}Issue")
        if other:
            return f"{kind.get(side) or kind.get('name') or 'linked to'} {other.get('key', '?')}"
    return ""


def _list_value(field: str, value: Any) -> str:
    """One field as single-line text for a list row; "" when it holds nothing."""
    if value is None or value in ("", [], {}):
        return ""
    if field == "parent" and isinstance(value, dict):
        return _parent_text(value)
    if field == "issuelinks" and isinstance(value, list):
        return truncate(", ".join(filter(None, map(_link_text, value))))
    if field == "attachment" and isinstance(value, list):
        return truncate(", ".join(str(a.get("filename", "?")) for a in value))
    if field == "comment" and isinstance(value, dict):
        return f"{value.get('total', '?')} (read with get_jira_issue)"
    if field == "worklog" and isinstance(value, dict):
        return f"{value.get('total', '?')} entries"
    if field == "votes" and isinstance(value, dict):
        return str(value.get("votes", "?"))
    if field == "watches" and isinstance(value, dict):
        return str(value.get("watchCount", "?"))
    text = " ".join(format_field_value(value).split())
    if field == "description":
        return truncate_body(text, _MAX_LIST_TEXT_CHARS, read_more="read it with get_jira_issue")
    return truncate(text)


def _format_list_issue(issue: dict[str, Any], named: list[str]) -> str:
    """One issue of a list, showing only what Jira returned.

    A field absent from the answer is unknown, never empty, so it is left out.
    An empty field reads ``none`` when the caller named it, else stays quiet;
    an empty assignee always reads ``Unassigned``.
    """
    fields = issue.get("fields") or {}
    key = issue.get("key", "?")
    summary = _list_value("summary", fields.get("summary"))

    def shown(label: str, field: str) -> str | None:
        if field not in fields:
            return None
        text = _list_value(field, fields[field])
        if not text and field == "assignee":
            text = "Unassigned"
        elif not text and field in named:
            text = "none"
        return f"{label}: {text}" if text else None

    lines = [f"{key}: {summary}" if summary else str(key)]
    if "id" in named and issue.get("id"):
        lines.append(f"  Id: {issue['id']}")
    for group in (_LIST_HEAD_FIELDS, _LIST_OWNER_FIELDS):
        parts = [part for label, field in group if (part := shown(label, field))]
        if parts:
            lines.append(f"  {' | '.join(parts)}")
    others = [(f, f) for f in named if f not in _LIST_FIELDS and not f.startswith("customfield_")]
    lines.extend(f"  {part}" for label, field in (*_LIST_FACT_FIELDS, *others) if (part := shown(label, field)))
    lines.extend(_format_custom_fields(fields, issue.get("names") or None, named))
    return "\n".join(lines)


def _record_value(field: str, value: Any) -> Any:
    """One field as plain data: scalars as Jira sent them, an object by its label, a list item by item."""
    if field == "parent" and isinstance(value, dict):
        return value.get("key")
    if field in ("comment", "worklog", "votes", "watches"):
        return _list_value(field, value)
    if field == "issuelinks" and isinstance(value, list):
        return [_link_text(link) for link in value]
    if field == "attachment" and isinstance(value, list):
        return [a.get("filename") for a in value]
    if isinstance(value, list):
        return [format_field_value(item) for item in value]
    return format_field_value(value) if isinstance(value, dict) else value


def issue_records(issues: list[dict[str, Any]], named: list[str]) -> tuple[list[dict[str, Any]], bool]:
    """*issues* as records (``key``, ``id``, then each returned field), and whether one is incomplete.

    An empty field is ``None`` or ``[]``. A field Jira did not return is left
    out, never shown empty: when the caller named it, the records are
    incomplete, as they are when a text was cut.
    """
    incomplete = False
    records: list[dict[str, Any]] = []
    for issue in issues:
        fields = issue.get("fields") or {}
        record: dict[str, Any] = {"key": issue.get("key"), "id": issue.get("id")}
        for field, raw in fields.items():
            value = _record_value(field, raw)
            if isinstance(value, str) and len(value) > _MAX_BODY_CHARS:
                value, incomplete = value[:_MAX_BODY_CHARS], True
            record[field] = value
        incomplete = incomplete or any(f not in fields and f not in _TOP_LEVEL_FIELDS for f in named)
        records.append(record)
    return records, incomplete


def list_field_notes(issues: list[dict[str, Any]], named: list[str]) -> list[str]:
    """What a list of issues does not show: named fields Jira left out, and returned ones not rendered."""
    notes: list[str] = []
    nowhere: list[str] = []
    partly: list[str] = []
    for field in named:
        if field in _TOP_LEVEL_FIELDS:
            continue
        without = [str(i.get("key", "?")) for i in issues if field not in (i.get("fields") or {})]
        if len(without) == len(issues):
            nowhere.append(field)
        elif without:
            partly.append(f"{field} ({', '.join(without)})")
    if nowhere:
        notes.append(
            f"[Not returned by Jira: {', '.join(nowhere)}. The id may be wrong (ids are case-sensitive, see "
            "list_jira_fields), or the field hidden or without a value on these issues.]"
        )
    if partly:
        notes.append(f"[Not returned by Jira for some issues, hidden or without a value there: {'; '.join(partly)}.]")
    unshown = {
        field
        for issue in issues
        for field, value in (issue.get("fields") or {}).items()
        if field not in _LIST_FIELDS
        and field not in named
        and not field.startswith("customfield_")
        and _list_value(field, value)
    }
    if unshown:
        notes.append(f"[Returned but not shown, name them in 'fields' to read them: {', '.join(sorted(unshown))}.]")
    return notes


def format_issue(issue: dict[str, Any], *, detail: bool = False, named: list[str] | None = None) -> str:
    """Format a Jira issue dict into a readable string.

    When ``detail`` is set, includes description, resolution, parent, time
    tracking and (crucially) every populated custom field. The custom-field
    labels are resolved from the issue's ``names`` map when it was fetched with
    ``expand=names``. Without it, a compact list row of the returned fields;
    ``named`` holds the fields the caller asked for one by one, whose empty
    values are said.
    """
    if not detail:
        return _format_list_issue(issue, named or [])
    fields = issue.get("fields") or {}
    names = issue.get("names") or None
    key = issue.get("key", "?")
    status = (fields.get("status") or {}).get("name", "?")
    issue_type = (fields.get("issuetype") or {}).get("name", "?")
    priority = (fields.get("priority") or {}).get("name", "?")
    reporter = (fields.get("reporter") or {}).get("displayName", "?")

    lines = [f"{key}: {fields['summary']}" if "summary" in fields else str(key)]
    lines.append(f"  Type: {issue_type} | Status: {status} | Priority: {priority}")
    # An assignee Jira left out is unknown, not "Unassigned".
    owner = ""
    if "assignee" in fields:
        owner = f"Assignee: {(fields['assignee'] or {}).get('displayName', 'Unassigned')} | "
    lines.append(f"  {owner}Reporter: {reporter}")

    labels = fields.get("labels")
    if labels:
        lines.append(f"  Labels: {', '.join(labels)}")

    components = fields.get("components")
    if components:
        lines.append(f"  Components: {', '.join(c.get('name', '') for c in components)}")

    fix_versions = fields.get("fixVersions")
    if fix_versions:
        lines.append(f"  Fix Versions: {', '.join(v.get('name', '') for v in fix_versions)}")

    lines.append(f"  Created: {fields.get('created', '?')} | Updated: {fields.get('updated', '?')}")
    due = fields.get("duedate")
    if due:
        lines.append(f"  Due: {due}")
    resolution = (fields.get("resolution") or {}).get("name")
    if resolution:
        lines.append(f"  Resolution: {resolution}")
    parent = fields.get("parent")
    if parent:
        lines.append(f"  Parent: {_parent_text(parent)}")
    desc = fields.get("description")
    if desc:
        lines.append(f"\n  Description: {truncate(body_text(desc), _MAX_BODY_CHARS)}")
    attachments = [a for a in fields.get("attachment") or [] if isinstance(a, dict)]
    if attachments:
        lines.append(f"  Attachments ({len(attachments)}):")
        lines.extend(f"    {format_attachment(a)}" for a in attachments)
    # Custom fields - the whole point of the deep dive.
    custom_lines = _format_custom_fields(fields, names)
    if custom_lines:
        lines.append("  Custom fields:")
        lines.extend(custom_lines)

    return "\n".join(lines)
