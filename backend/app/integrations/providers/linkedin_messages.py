# SPDX-License-Identifier: Apache-2.0

"""A member's LinkedIn messages, read through the Member Data Portability API (#6591).

API docs: https://learn.microsoft.com/en-us/linkedin/dma/member-data-portability/member-data-portability-member/

LinkedIn answers a member's own messages to a token of its own (scope
``r_dma_portability_self_serve``, members of the EEA and Switzerland only), in
two reads this module merges:

- ``/rest/memberSnapshotData`` (``domain=INBOX``): the history, page by page. Its
  ``paging.total`` is documented as unreliable: the end is the "No data found for
  this memberId" error.
- ``/rest/memberChangeLogs``: the events of the last 28 days, after the consent.

Both answer only the API version :data:`PORTABILITY_VERSION`. LinkedIn documents
no sample of the ``INBOX`` rows, so they are read by field name whatever the case
or separator, and rows of another shape are an error naming the fields received,
never an empty inbox. Read only: LinkedIn reserves sending for approved partners.

Message text is personal and written by third parties: it is returned inside an
untrusted block, never logged, and kept only in this process's memory for
:data:`CACHE_SECONDS` (LinkedIn recommends one changelog read per member per hour).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.integrations.http import TRANSIENT_RETRY_STATUSES, AutoRefreshClient, bearer_auth_headers, safe_request
from app.services.content_safety import single_line, wrap_untrusted
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "LinkedIn"
_REST = "https://api.linkedin.com/rest"
#: The one version the portability endpoints answer (426 for any other).
PORTABILITY_VERSION = "202312"
PORTABILITY_SCOPE = "r_dma_portability_self_serve"

#: How far back the changelog goes, and the most events it answers per request.
_CHANGELOG_DAYS = 28
_CHANGELOG_COUNT = 50
#: How long an inbox read is served from memory: a complete one, and one a limit
#: or an error cut short.
CACHE_SECONDS = 3600.0
_PARTIAL_CACHE_SECONDS = 300.0
_MAX_CACHED_INBOXES = 8
#: Limits of one inbox read. A read that meets one says the inbox is partial.
_MAX_PAGES = 500
_READ_BUDGET_SECONDS = 120.0
#: How far apart the two sources may date the same message, in seconds.
_SAME_MESSAGE_SECONDS = 5.0
_SAME_MINUTE_SECONDS = 60.0

_MAX_LISTED = 50
_MAX_MESSAGES = 100

#: The fields of an ``INBOX`` row, by normalised name (see :func:`_field_key`).
_CONVERSATION = ("conversationid", "threadid", "conversation")
_SENDER = ("from", "sender", "sendername")
_SENT_AT = ("date", "sentat", "createdat", "timestamp")
_CONTENT = ("content", "message", "body", "text")
_SHAPE = {"conversation id": _CONVERSATION, "from": _SENDER, "date": _SENT_AT, "content": _CONTENT}

#: A key that reads as a field name: one to four short words, never a sentence.
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.~!-]{0,29}(?: [A-Za-z0-9_-]{1,15}){0,3}")
_HTML_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.IGNORECASE)
_HTML_TAG = re.compile(r"</?(?:p|br|div|span|a|b|i|u|strong|em|ul|ol|li)\b[^>]*>", re.IGNORECASE)


class PortabilityError(Exception):
    """A read of the member's messages LinkedIn refused; its text is the tool's answer."""


@dataclass(slots=True)
class Message:
    sent_at: datetime
    author: str
    author_url: str
    #: Whether the member wrote it; ``None`` when it cannot be told.
    mine: bool | None
    text: str


@dataclass(slots=True)
class Conversation:
    id: str
    title: str = ""
    folder: str = ""
    #: Everyone else in it: display name by profile link (or by name without one).
    others: dict[str, tuple[str, str]] = field(default_factory=dict)
    messages: list[Message] = field(default_factory=list)

    @property
    def last(self) -> Message:
        return self.messages[-1]


@dataclass(slots=True)
class Inbox:
    conversations: list[Conversation]
    read_at: datetime
    snapshot_newest: datetime | None
    changelog_read: bool
    #: What the read could not give, said with every answer.
    notes: list[str]
    complete: bool


@dataclass(slots=True)
class _ChangedMessage:
    """One message as the changelog's events leave it."""

    thread: str = ""
    sent_at: datetime | None = None
    author: str = ""
    author_url: str = ""
    mine: bool | None = None
    others: dict[str, tuple[str, str]] = field(default_factory=dict)
    texts: list[str] = field(default_factory=list)
    edited: bool = False
    deleted: bool = False


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


def _headers(token: str) -> dict[str, str]:
    return bearer_auth_headers(
        token, extra={"LinkedIn-Version": PORTABILITY_VERSION, "X-Restli-Protocol-Version": "2.0.0"}
    )


def _is_end_marker(resp: httpx.Response) -> bool:
    """LinkedIn's "No data found for this memberId" error. Read on an error only:
    a page of messages may hold these words."""
    return not resp.is_success and "no data found" in (resp.text or "").lower()


def refusal(status: int | None, error: str) -> str:
    """What a refused portability request means for the member."""
    if status == 401:
        return (
            "Error: the LinkedIn member data portability token is expired or revoked. Generate a new one "
            f"in LinkedIn's OAuth Token Generator (scope {PORTABILITY_SCOPE}) and set it on the integration."
        )
    if status == 403:
        return (
            "Error: LinkedIn refused the member data portability token. Either it was generated without the "
            f"scope {PORTABILITY_SCOPE}, or the member is outside the European Economic Area and Switzerland, "
            "where LinkedIn does not offer this API."
        )
    if status == 429:
        return "Error: LinkedIn's rate limit for the member data portability API is reached. Try again in an hour."
    return error if error.lower().startswith("error") else f"Error: {error}"


async def _get(client: AutoRefreshClient, resource: str, params: dict[str, Any], action: str) -> dict[str, Any] | None:
    """The answer of a portability read, ``None`` at LinkedIn's end marker."""
    resp, err = await safe_request(
        client,
        "get",
        f"{_REST}/{resource}",
        _PROVIDER,
        action,
        expected_statuses={404},
        retry_statuses=TRANSIENT_RETRY_STATUSES,
        max_total_seconds=60,
        params=params,
    )
    if resp is not None and _is_end_marker(resp):
        return None
    if err or resp is None:
        raise PortabilityError(refusal(resp.status_code if resp is not None else None, err or "no answer"))
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        raise PortabilityError(f"Error: LinkedIn answered {action} with an unreadable body.")
    return payload


async def check_portability_token(token: str) -> tuple[bool, str]:
    """Whether the portability token is accepted, and the sentence that says so."""
    async with AutoRefreshClient(_headers(token), timeout=15) as client:
        try:
            page = await _get(
                client, "memberSnapshotData", {"q": "criteria", "domain": "PROFILE"}, "check the portability token"
            )
        except PortabilityError as exc:
            return False, str(exc).removeprefix("Error: ")
    if page is None:
        return True, "LinkedIn accepts the member data portability token but has not prepared the member's data yet."
    return True, "The member data portability token works."


async def _read_snapshot(
    client: AutoRefreshClient, domain: str, deadline: float
) -> tuple[list[Any], bool, PortabilityError | None]:
    """``(rows, whether LinkedIn's end marker was reached, the error that stopped it)``."""
    rows: list[Any] = []
    previous: Any = None
    for start in range(_MAX_PAGES):
        if time.monotonic() > deadline:
            return rows, False, None
        try:
            page = await _get(
                client,
                "memberSnapshotData",
                {"q": "criteria", "domain": domain, "start": start},
                f"read the {domain} snapshot",
            )
        except PortabilityError as exc:
            if not start:
                raise
            return rows, False, exc
        if page is None:
            return rows, True, None
        elements = page["elements"]
        # A page LinkedIn repeats, an empty one included, would be read for ever.
        if elements == previous:
            return rows, False, None
        previous = elements
        for element in elements:
            data = element.get("snapshotData") if isinstance(element, dict) else element
            rows.extend(data if isinstance(data, list) else [data])
    return rows, False, None


async def _read_changelog(client: AutoRefreshClient, deadline: float) -> tuple[list[dict[str, Any]], bool]:
    """The message events of the last 28 days, and whether all of them were read.

    LinkedIn pages by time: the next request starts at the latest ``processedAt``
    and answers that event again, so a page without a new event is the last one.
    """
    start = int((datetime.now(UTC) - timedelta(days=_CHANGELOG_DAYS)).timestamp() * 1000)
    seen: set[str] = set()
    events: list[dict[str, Any]] = []
    for _page in range(_MAX_PAGES):
        if time.monotonic() > deadline:
            return events, False
        page = await _get(
            client,
            "memberChangeLogs",
            {"q": "memberAndApplication", "startTime": start, "count": _CHANGELOG_COUNT},
            "read the latest messages",
        )
        elements = [e for e in (page or {}).get("elements", []) if isinstance(e, dict)]
        fresh = [e for e in elements if str(e.get("id")) not in seen]
        if not fresh:
            # A full page of one instant hides what follows it.
            return events, len(elements) < _CHANGELOG_COUNT
        seen.update(str(e.get("id")) for e in fresh)
        events.extend(e for e in fresh if e.get("resourceName") == "messages")
        start = max([start, *(e["processedAt"] for e in fresh if isinstance(e.get("processedAt"), int))])
    return events, False


# ---------------------------------------------------------------------------
# Snapshot rows
# ---------------------------------------------------------------------------


def _field_key(name: Any) -> str:
    """``CONVERSATION ID``, ``Conversation Id`` and ``conversationId`` as one key."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _pick(row: dict[str, Any], names: tuple[str, ...]) -> Any:
    return next((row[name] for name in names if name in row), None)


def parse_time(value: Any) -> datetime | None:
    """A LinkedIn date: epoch (seconds or milliseconds), ISO, or the export's own forms."""
    text = str(value if value is not None else "").strip()
    if text.isdigit():
        number = int(text)
        try:
            return datetime.fromtimestamp(number / 1000 if number > 10**11 else number, UTC)
        except (OverflowError, ValueError, OSError):
            return None
    text = text.removesuffix("UTC").strip()
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for form in ("%m/%d/%y, %I:%M %p", "%m/%d/%Y, %I:%M %p", "%m/%d/%y %I:%M %p", "%b %d, %Y, %I:%M %p"):
            try:
                parsed = datetime.strptime(text, form)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def plain_text(value: Any) -> str:
    """A message body as text: the snapshot writes some with HTML markup."""
    text = str(value or "")
    if _HTML_TAG.search(text):
        text = _HTML_TAG.sub("", _HTML_BREAK.sub("\n", text))
    return html.unescape(text).strip()


def _folded(text: str) -> str:
    return " ".join(text.split()).casefold()


def _field_names(rows: list[Any]) -> str:
    """The field names of *rows*, for an error: never a value, nor a key that reads as one."""
    names: dict[str, None] = {}
    odd = False
    for row in rows:
        for key in row if isinstance(row, dict) else ():
            if _FIELD_NAME.fullmatch(str(key)):
                names.setdefault(str(key))
            else:
                odd = True
    shown = list(names)[:30]
    if odd or len(names) > len(shown):
        shown.append("others not shown")
    return ", ".join(shown) or "none (the rows are not objects)"


def _person_key(name: str, url: str) -> str:
    return url.rstrip("/").casefold() or _folded(name)


def _parse_rows(rows: list[Any]) -> tuple[list[dict[str, Any]], list[Any]]:
    """The rows this module reads, and those of another shape."""
    read: list[dict[str, Any]] = []
    unread: list[Any] = []
    for raw in rows:
        row = {_field_key(key): value for key, value in raw.items()} if isinstance(raw, dict) else {}
        sent_at = parse_time(_pick(row, _SENT_AT))
        thread = str(_pick(row, _CONVERSATION) or "").strip()
        if not thread or sent_at is None or not all(any(n in row for n in names) for names in _SHAPE.values()):
            unread.append(raw)
            continue
        if str(row.get("ismessagedraft") or "").strip().lower() in ("yes", "true", "1"):
            continue
        read.append(
            {
                "thread": thread.rsplit(":", 1)[-1],
                "title": str(row.get("conversationtitle") or "").strip(),
                "folder": str(row.get("folder") or "").strip(),
                "author": str(_pick(row, _SENDER) or "").strip(),
                "author_url": str(row.get("senderprofileurl") or "").strip(),
                "to": str(row.get("to") or "").strip(),
                "to_urls": [u.strip() for u in str(row.get("recipientprofileurls") or "").split(",") if u.strip()],
                "sent_at": sent_at,
                "text": plain_text(_pick(row, _CONTENT)),
            }
        )
    return read, unread


def _recipients(row: dict[str, Any]) -> list[tuple[str, str]]:
    """The people a row was sent to: names and links pair up only when they are as many."""
    urls = row["to_urls"]
    names = [n.strip() for n in row["to"].split(",") if n.strip()]
    if len(urls) <= 1:
        return [(row["to"], urls[0] if urls else "")] if row["to"] or urls else []
    if len(names) == len(urls):
        return list(zip(names, urls, strict=True))
    return [("", url) for url in urls]


def _owner_keys(rows: list[dict[str, Any]], owner_name: str) -> set[str]:
    """What identifies the member in the rows: their profile link, else their name.

    The link is the one the member's name writes under, or without a name the
    one link present in every conversation (two conversations at least).
    """
    threads: dict[str, set[str]] = {}
    named: set[str] = set()
    for row in rows:
        for name, url in ((row["author"], row["author_url"]), *_recipients(row)):
            if not url:
                continue
            key = _person_key(name, url)
            threads.setdefault(key, set()).add(row["thread"])
            if owner_name and _folded(name) == _folded(owner_name):
                named.add(key)
    if named:
        # A namesake is met in fewer conversations than the member.
        return {max(sorted(named), key=lambda key: len(threads[key]))}
    everywhere = {row["thread"] for row in rows}
    common = [key for key, met in threads.items() if met == everywhere]
    return {common[0]} if len(everywhere) > 1 and len(common) == 1 else set()


def _snapshot_conversations(rows: list[dict[str, Any]], owner_name: str) -> dict[str, Conversation]:
    owner = _owner_keys(rows, owner_name)

    def _is_owner(name: str, url: str) -> bool | None:
        if url and owner:
            return _person_key(name, url) in owner
        if owner_name and name:
            return _folded(name) == _folded(owner_name)
        return None

    conversations: dict[str, Conversation] = {}
    seen: set[tuple[Any, ...]] = set()
    for row in rows:
        identity = (row["thread"], row["author_url"] or row["author"], row["sent_at"], row["text"])
        if identity in seen:
            continue
        seen.add(identity)
        conversation = conversations.setdefault(row["thread"], Conversation(row["thread"]))
        conversation.title = conversation.title or row["title"]
        conversation.folder = conversation.folder or row["folder"]
        for name, url in ((row["author"], row["author_url"]), *_recipients(row)):
            if (name or url) and not _is_owner(name, url):
                key = _person_key(name, url)
                known = conversation.others.get(key, ("", ""))
                conversation.others[key] = (known[0] or name, known[1] or url)
        conversation.messages.append(
            Message(
                row["sent_at"],
                row["author"],
                row["author_url"],
                _is_owner(row["author"], row["author_url"]),
                row["text"],
            )
        )
    return conversations


# ---------------------------------------------------------------------------
# Changelog events
# ---------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _decorated_person(person: Any) -> tuple[str, str]:
    """``(name, profile link)`` of a decorated member, ``""`` for what it does not give."""
    member = _dict(person)

    def _name(part: str) -> str:
        localized = member.get(f"localized{part[0].upper()}{part[1:]}")
        if isinstance(localized, str):
            return localized
        return next((v for v in _dict(_dict(member.get(part)).get("localized")).values() if isinstance(v, str)), "")

    vanity = member.get("vanityName")
    url = f"https://www.linkedin.com/in/{vanity}" if isinstance(vanity, str) and vanity else ""
    return " ".join(p for p in (_name("firstName"), _name("lastName")) if p), url


def _membership(processed: dict[str, Any], owner_urn: str) -> dict[str, tuple[str, str]]:
    """The other members of the event's thread."""
    others: dict[str, tuple[str, str]] = {}
    for entry in _dict(processed.get("thread~")).get("membership") or []:
        entry = _dict(entry)
        identity = _dict(entry.get("identity~"))
        urn = str(identity.get("member") or entry.get("identity") or "")
        if not urn or urn == owner_urn:
            continue
        name, url = _decorated_person(identity.get("member~") or identity)
        others[_person_key(name or urn, url)] = (name or urn, url)
    return others


def _event_text(activity: dict[str, Any]) -> str | None:
    content = _dict(activity.get("content"))
    text = content.get("fallback")
    if not isinstance(text, str):
        text = _dict(content.get("content")).get("string")
    return plain_text(text) if isinstance(text, str) else None


def _changed_messages(events: list[dict[str, Any]]) -> tuple[list[_ChangedMessage], int]:
    """Each message as its events leave it, and how many could not be read."""
    states: dict[str, _ChangedMessage] = {}
    for event in sorted(events, key=lambda e: e["processedAt"] if isinstance(e.get("processedAt"), int) else 0):
        activity = _dict(event.get("activity"))
        processed = _dict(event.get("processedActivity"))
        resource = str(event.get("resourceId") or "")
        if not resource or resource.startswith("Unable_to_process"):
            resource = str(activity.get("id") or event.get("activityId") or event.get("id"))
        state = states.setdefault(resource, _ChangedMessage())
        method = str(event.get("method") or "").upper()
        if method == "DELETE":
            state.deleted = True
            continue
        state.deleted = False
        state.edited = state.edited or method != "CREATE"
        source = activity if activity.get("thread") else processed
        if source.get("thread"):
            state.thread = str(source["thread"]).rsplit(":", 1)[-1]
        created = source.get("createdAt") or (event.get("capturedAt") if method == "CREATE" else None)
        state.sent_at = parse_time(created) or state.sent_at
        owner_urn = str(event.get("owner") or "")
        author = str(source.get("author") or (event.get("actor") if method == "CREATE" else "") or "")
        if author:
            name, url = _decorated_person(processed.get("author~"))
            state.author, state.author_url = name or state.author or author, url or state.author_url
            state.mine = author == owner_urn if owner_urn else state.mine
        state.others.update(_membership(processed, owner_urn))
        text = _event_text(source)
        if text is not None:
            state.texts.append(text)
    readable = [s for s in states.values() if s.thread and s.sent_at is not None]
    unread = sum(1 for s in states.values() if not s.deleted and not (s.thread and s.sent_at is not None))
    return readable, unread


def _is_same(message: Message, changed: _ChangedMessage) -> bool:
    """Whether a snapshot message and a changelog one are the same: no identifier is
    documented in both, so by author side, time and text (an edited text differs)."""
    if changed.sent_at is None:
        return False
    if message.mine is not None and changed.mine is not None and message.mine != changed.mine:
        return False
    # A snapshot date written to the minute carries no second.
    tolerance = _SAME_MESSAGE_SECONDS if message.sent_at.second else _SAME_MINUTE_SECONDS
    if abs((message.sent_at - changed.sent_at).total_seconds()) > tolerance:
        return False
    return changed.edited or _folded(message.text) in {_folded(text) for text in changed.texts}


def _thread_targets(conversations: dict[str, Conversation], changes: list[_ChangedMessage]) -> dict[str, str]:
    """The snapshot conversation of each changelog thread.

    By identifier. When the two sources share none, by a message found in one
    conversation only, then by the one other person of a one-to-one thread.
    """
    threads = {change.thread for change in changes}
    targets = {thread: thread for thread in threads if thread in conversations}
    if targets:
        return targets
    by_text: dict[str, list[tuple[str, Message]]] = {}
    by_person: dict[str, list[str]] = {}
    for conversation in conversations.values():
        for message in conversation.messages:
            if message.text:
                by_text.setdefault(_folded(message.text), []).append((conversation.id, message))
        if len(conversation.others) == 1:
            by_person.setdefault(next(iter(conversation.others)), []).append(conversation.id)
    for change in changes:
        if change.thread in targets:
            continue
        met = {
            target
            for text in change.texts
            for target, message in by_text.get(_folded(text), [])
            if _is_same(message, change)
        }
        if len(met) == 1:
            targets[change.thread] = met.pop()
    for change in changes:
        if change.thread not in targets and len(change.others) == 1:
            known = by_person.get(next(iter(change.others)), [])
            if len(known) == 1:
                targets[change.thread] = known[0]
    return targets


def merge_changelog(conversations: dict[str, Conversation], changes: list[_ChangedMessage], owner_name: str) -> None:
    """Add the changelog's messages to the snapshot's conversations, each message once."""
    targets = _thread_targets(conversations, changes)
    unmatched = {key: list(conversation.messages) for key, conversation in conversations.items()}
    for change in sorted(changes, key=lambda c: c.sent_at or datetime.min.replace(tzinfo=UTC)):
        if change.sent_at is None:
            continue
        sent_at = change.sent_at
        key = targets.get(change.thread, change.thread)
        conversation = conversations.get(key)
        same = min(
            (m for m in unmatched.get(key, []) if _is_same(m, change)),
            key=lambda m: abs((m.sent_at - sent_at).total_seconds()),
            default=None,
        )
        if conversation is not None and same is not None:
            unmatched[key].remove(same)
            if change.deleted:
                conversation.messages = [m for m in conversation.messages if m is not same]
            elif change.texts:
                same.text = change.texts[-1]
            continue
        if change.deleted:
            continue
        if conversation is None:
            conversation = conversations.setdefault(key, Conversation(key))
        if not conversation.others:
            conversation.others.update(change.others)
        author, url = change.author, change.author_url
        if author.startswith("urn:") or not author:
            if change.mine:
                author = owner_name or "The member"
            elif len(conversation.others) == 1:
                author, url = next(iter(conversation.others.values()))
        if change.mine is False and not conversation.others and author:
            conversation.others[_person_key(author, url)] = (author, url)
        conversation.messages.append(
            Message(sent_at, author, url, change.mine, change.texts[-1] if change.texts else "")
        )


# ---------------------------------------------------------------------------
# The inbox
# ---------------------------------------------------------------------------


async def _read_owner_name(client: AutoRefreshClient, deadline: float) -> str:
    """The member's name from the PROFILE snapshot, ``""`` when LinkedIn does not give it."""
    try:
        rows, _complete, _error = await _read_snapshot(client, "PROFILE", deadline)
    except PortabilityError:
        return ""
    for raw in rows:
        row = {_field_key(key): value for key, value in raw.items()} if isinstance(raw, dict) else {}
        name = " ".join(str(row.get(part) or "").strip() for part in ("firstname", "lastname")).strip()
        if name:
            return name
    return ""


async def read_inbox(token: str) -> Inbox:
    """The member's conversations, history and latest messages merged."""
    deadline = time.monotonic() + _READ_BUDGET_SECONDS
    notes: list[str] = []
    async with AutoRefreshClient(_headers(token), timeout=60) as client:
        rows, whole, stopped = await _read_snapshot(client, "INBOX", deadline)
        ready = bool(rows) or not whole
        read, unread = _parse_rows(rows)
        if unread and not read:
            raise PortabilityError(
                f"Error: LinkedIn answered {len(rows)} inbox rows in a shape this integration does not read, so "
                f"no conversation can be listed. Fields received: {_field_names(unread)}. "
                f"Fields expected: {', '.join(_SHAPE)}, with a readable date."
            )
        if unread:
            notes.append(f"{len(unread)} inbox rows could not be read. Their fields: {_field_names(unread)}.")
        if not whole:
            notes.append(
                "The history is partial: the read stopped before LinkedIn's end marker"
                + (f" ({str(stopped).removeprefix('Error: ')})" if stopped else "")
                + ". A conversation or its latest message may be missing."
            )
        changelog_read, all_events = False, False
        events: list[dict[str, Any]] = []
        try:
            events, all_events = await _read_changelog(client, deadline)
            changelog_read = True
        except PortabilityError as exc:
            notes.append(f"The latest messages could not be read: {str(exc).removeprefix('Error: ')}")
        if changelog_read and not all_events:
            notes.append("Not every event of the last 28 days was read: the latest messages may be missing.")
        owner_name = await _read_owner_name(client, deadline) if read or events else ""

    conversations = _snapshot_conversations(read, owner_name)
    snapshot_newest = max((row["sent_at"] for row in read), default=None)
    changes, unread_events = _changed_messages(events)
    if unread_events:
        notes.append(f"{unread_events} recent messages could not be read from LinkedIn's changelog.")
    merge_changelog(conversations, changes, owner_name)
    kept = [c for c in conversations.values() if c.messages]
    for conversation in kept:
        conversation.messages.sort(key=lambda m: m.sent_at)
    if not ready:
        pending = (
            "LinkedIn has not prepared the member's inbox snapshot yet (it does so after the consent). Try again later."
        )
        if not kept:
            raise PortabilityError(f"Error: {pending}")
        notes.append(f"{pending} Only messages of the last 28 days are listed.")
    kept.sort(key=lambda c: c.last.sent_at, reverse=True)
    complete = ready and whole and changelog_read and all_events
    return Inbox(kept, datetime.now(UTC), snapshot_newest, changelog_read, notes, complete)


#: Inboxes by token digest: ``(monotonic expiry, inbox)``. In memory only.
_INBOXES: dict[str, tuple[float, Inbox]] = {}


def _cached(key: str) -> Inbox | None:
    now = time.monotonic()
    for stale in [k for k, (expiry, _inbox) in _INBOXES.items() if expiry <= now]:
        del _INBOXES[stale]
    return _INBOXES[key][1] if key in _INBOXES else None


def _remember(key: str, inbox: Inbox) -> None:
    while len(_INBOXES) >= _MAX_CACHED_INBOXES:
        del _INBOXES[min(_INBOXES, key=lambda k: _INBOXES[k][0])]
    _INBOXES[key] = (time.monotonic() + (CACHE_SECONDS if inbox.complete else _PARTIAL_CACHE_SECONDS), inbox)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M:%S UTC")


def _freshness(inbox: Inbox) -> str:
    lines = [f"Read from LinkedIn at {_stamp(inbox.read_at)} and served from memory for up to an hour."]
    if inbox.snapshot_newest:
        lines.append(f"Newest message of the history snapshot: {_stamp(inbox.snapshot_newest)}.")
    if inbox.changelog_read:
        lines.append("Messages of the last 28 days were added from the changelog.")
    return " ".join([*lines, *inbox.notes])


def _side(message: Message) -> str:
    if message.mine is None:
        return " (unknown whether the member)"
    return " (the member)" if message.mine else ""


def _people(conversation: Conversation) -> str:
    listed = [
        single_line(" - ".join(part for part in person if part)) for person in list(conversation.others.values())[:10]
    ]
    if len(conversation.others) > len(listed):
        listed.append(f"{len(conversation.others) - len(listed)} more")
    return "; ".join(listed) or "not given by LinkedIn"


def _conversation_line(conversation: Conversation) -> str:
    last = conversation.last
    excerpt = single_line(last.text)
    lines = [
        f"- Conversation ID: {single_line(conversation.id)}",
        f"  With: {_people(conversation)}",
        f"  Last message: {_stamp(last.sent_at)} by {single_line(last.author) or 'unknown'}{_side(last)}",
        f"  Messages: {len(conversation.messages)}",
        f"  Excerpt: {excerpt[:200] + ('...' if len(excerpt) > 200 else '') or '(no text)'}",
    ]
    if conversation.title:
        lines.insert(1, f"  Title: {single_line(conversation.title)}")
    if conversation.folder:
        lines.append(f"  Folder: {single_line(conversation.folder)}")
    return "\n".join(lines)


def _day_bound(value: str, name: str, *, end: bool = False) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    parsed = parse_time(text)
    if parsed is None or text.isdigit():
        raise PortabilityError(f"Error: {name} is a date (2026-01-31) or an ISO date and time, not '{text[:40]}'.")
    return parsed + timedelta(days=1, microseconds=-1) if end and len(text) == 10 else parsed


def _matches(conversation: Conversation, needle: str) -> bool:
    haystack = [conversation.title, *(p for person in conversation.others.values() for p in person)]
    return any(needle in _folded(t) for t in haystack) or any(needle in _folded(m.text) for m in conversation.messages)


def build_message_tools(token: str, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """The two read-only message tools of an integration holding a portability token."""
    key = hashlib.sha256(token.encode()).hexdigest()
    # Parallel calls of one turn share one read.
    reading = asyncio.Lock()

    async def _inbox() -> Inbox:
        async with reading:
            inbox = _cached(key)
            if inbox is None:
                inbox = await read_inbox(token)
                _remember(key, inbox)
            return inbox

    async def list_linkedin_conversations(
        awaiting_reply: bool = False,
        since: str = "",
        until: str = "",
        text: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> str:
        """List the member's LinkedIn conversations, the latest first."""
        try:
            after, before = _day_bound(since, "since"), _day_bound(until, "until", end=True)
            inbox = await _inbox()
        except PortabilityError as exc:
            return str(exc)
        needle = _folded(str(text or ""))
        found = [
            c
            for c in inbox.conversations
            if (after is None or c.last.sent_at >= after)
            and (before is None or c.last.sent_at <= before)
            and (not needle or _matches(c, needle))
        ]
        head = ""
        if awaiting_reply:
            unknown = sum(1 for c in found if c.last.mine is None)
            found = [c for c in found if c.last.mine is False]
            if unknown:
                head = f" {unknown} more left out: LinkedIn's data does not tell whether the member wrote last."
        first = max(int(offset or 0), 0)
        shown = found[first : first + min(max(int(limit or 20), 1), _MAX_LISTED)]
        what = "conversations where the other person wrote last" if awaiting_reply else "conversations"
        if not shown:
            return f"{len(found)} LinkedIn {what} match, none at offset {first}.{head}\n{_freshness(inbox)}"
        head = f"LinkedIn {what}: {first + 1} to {first + len(shown)} of {len(found)}.{head}"
        if first + len(shown) < len(found):
            head += f" Next page: offset={first + len(shown)}."
        body = "\n\n".join(_conversation_line(c) for c in shown)
        return f"{head}\n{_freshness(inbox)}\n{wrap_untrusted(body, 'LinkedIn conversations')}"

    async def read_linkedin_messages(conversation_id: str, limit: int = 50, offset: int | None = None) -> str:
        """Read one LinkedIn conversation, oldest to newest."""
        try:
            inbox = await _inbox()
        except PortabilityError as exc:
            return str(exc)
        wanted = str(conversation_id or "").strip().rsplit(":", 1)[-1]
        conversation = next((c for c in inbox.conversations if c.id == wanted), None)
        if conversation is None:
            return (
                "Error: no LinkedIn conversation has this ID. Take it from list_linkedin_conversations.\n"
                + _freshness(inbox)
            )
        total = len(conversation.messages)
        size = min(max(int(limit or 50), 1), _MAX_MESSAGES)
        first = max(total - size, 0) if offset is None else max(int(offset), 0)
        shown = conversation.messages[first : first + size]
        if not shown:
            return f"The conversation holds {total} messages, none at offset {first}.\n{_freshness(inbox)}"
        head = f"LinkedIn messages {first + 1} to {first + len(shown)} of {total}, oldest to newest."
        if first:
            head += f" Earlier ones: offset={max(first - size, 0)}."
        if first + len(shown) < total:
            head += f" Later ones: offset={first + len(shown)}."
        blocks = [f"With: {_people(conversation)}"]
        for message in shown:
            author = " - ".join(p for p in (single_line(message.author), single_line(message.author_url)) if p)
            blocks.append(
                f"[{_stamp(message.sent_at)}] {author or 'unknown'}{_side(message)}:\n{message.text or '(no text)'}"
            )
        return f"{head}\n{_freshness(inbox)}\n{wrap_untrusted('\n\n'.join(blocks), 'LinkedIn messages')}"

    executor.register("list_linkedin_conversations", list_linkedin_conversations)
    executor.register("read_linkedin_messages", read_linkedin_messages)

    source = "integration:linkedin"
    return [
        ToolDefinition(
            name="list_linkedin_conversations",
            effects=Effects.READ,
            description=(
                "List the LinkedIn conversations of the connected member, the latest first: participants with "
                "their profile link, date and author of the last message, message count. awaiting_reply keeps "
                "those where the other person wrote last. The answer says how fresh the data is. Needs the "
                "integration's member data portability token. Messages cannot be sent: draft the reply for the "
                "member to send in LinkedIn."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "awaiting_reply": {
                        "type": "boolean",
                        "description": "Only conversations where the other person wrote last",
                        "default": False,
                    },
                    "since": {"type": "string", "description": "Last message on or after this ISO date"},
                    "until": {"type": "string", "description": "Last message on or before this ISO date"},
                    "text": {"type": "string", "description": "Text found in a message, a participant or the title"},
                    "limit": {
                        "type": "integer",
                        "description": f"Conversations per page (max {_MAX_LISTED})",
                        "default": 20,
                    },
                    "offset": {"type": "integer", "description": "Conversations to skip", "default": 0},
                },
                "required": [],
            },
            source=source,
            priority=1,
            read_only=True,
        ),
        ToolDefinition(
            name="read_linkedin_messages",
            effects=Effects.READ,
            description=(
                "Read one LinkedIn conversation of the connected member, oldest to newest, with the author, date "
                "and text of each message. Without offset: the latest page. Needs the integration's member data "
                "portability token."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "conversation_id": {
                        "type": "string",
                        "description": "Conversation ID from list_linkedin_conversations",
                    },
                    "limit": {
                        "type": "integer",
                        "description": f"Messages per page (max {_MAX_MESSAGES})",
                        "default": 50,
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Messages to skip from the oldest one (default: the latest page)",
                    },
                },
                "required": ["conversation_id"],
            },
            source=source,
            priority=1,
            read_only=True,
        ),
    ]
