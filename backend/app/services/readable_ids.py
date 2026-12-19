# SPDX-License-Identifier: Apache-2.0

"""Internal identifiers out of the prose a person reads (#3577).

An agent-written briefing names things: "the Chisel tunneling case", not
"case 96ba1fe7". The prompt says so; this module enforces it on the structured
output, so a model that still prints an id never puts it on screen.

What counts as an internal id: a UUID, a short hexadecimal id (7 to 12
characters, at least one digit and one letter a-f), and any token of six or
more hexadecimal characters with a digit written right after an object noun
("case 6480a2f2", "decision 79537392", "sim 3f864b83"). Public identifiers that
are names stay: CVE ids, CERT-FR references, ATT&CK technique ids, Jira keys,
hostnames, IP addresses, ports, product versions, and file hashes (32, 40 or 64
hexadecimal characters, observables a reader looks up, even after a noun).
Addresses (URLs, markdown link targets, dotted hostnames) and a host named
after a host noun ("host cafe1234", "endpoint web01", a single-label name that
looks like a short id) are never touched.

A scrub never leaves structure behind (#6287): an id the caller can name (``names``,
full id to title, read from the store) is replaced by its quoted title; a list item
that held only ids is dropped and the items dropped together become one line saying
how many were not named; a run of bare ids with its commas and "and" becomes "an
unnamed item" or "N unnamed items". :func:`prose_damage` names what a scrub may still
leave (an empty bullet, an orphan separator) so a reader can flag it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: Object nouns an agent writes before an id. Plurals are matched too.
_NOUNS = (
    "case",
    "decision",
    "simulation",
    "sim",
    "finding",
    "scenario",
    "inject",
    "action",
    "change",
    "production change",
    "pir",
    "report",
    "run",
    "work item",
    "item",
    "agent",
    "validation",
    "exercise",
    "atomic test",
    "playbook",
    "task",
)

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_EDGE_BEFORE = r"(?<![\w.\-/:])"
_EDGE_AFTER = r"(?![\w\-/]|\.\w)"
#: A file hash (MD5, SHA-1, SHA-256): a public observable, kept even after a noun.
_FILE_HASH = rf"(?:[0-9a-f]{{64}}|[0-9a-f]{{40}}|[0-9a-f]{{32}}){_EDGE_AFTER}"
#: An id token after a noun: a UUID, or 6+ hexadecimal characters with a digit, never a file hash.
_NOUN_TOKEN = rf"(?:{_UUID}|(?!{_FILE_HASH})(?=[0-9a-f]*\d)[0-9a-f]{{6,}})"

_NOUN_RE = "|".join(re.escape(n).replace(r"\ ", r"\s+") for n in sorted(_NOUNS, key=len, reverse=True))
#: A noun followed by one or more ids ("finding 3ddd0ec / ee65d7ff and 016d9dbf").
_NOUN_WITH_IDS = re.compile(
    rf"\b(?P<noun>(?:{_NOUN_RE})(?:e?s)?)\s+(?:#\s*)?"
    rf"{_EDGE_BEFORE}{_NOUN_TOKEN}{_EDGE_AFTER}"
    rf"(?:\s*(?:,|/|\band\b|&)\s*{_EDGE_BEFORE}{_NOUN_TOKEN}{_EDGE_AFTER})*",
    re.IGNORECASE,
)
#: A UUID anywhere.
_BARE_UUID = re.compile(rf"{_EDGE_BEFORE}{_UUID}{_EDGE_AFTER}", re.IGNORECASE)
#: A short hexadecimal id with no noun: 7 to 12 characters, a digit and a letter a-f.
_BARE_SHORT_ID = re.compile(
    rf"{_EDGE_BEFORE}(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{{7,12}}{_EDGE_AFTER}",
    re.IGNORECASE,
)
#: Host nouns: the name written after one is a hostname, single-label ones included ("host cafe1234").
_HOST_NOUNS = r"(?:host(?:name)?|endpoint|server|machine|workstation|device)s?"
#: A name after a host noun: never a UUID, never an object noun ("hosts web01 and case a1b2c3" leaves the case id
#: to the noun scrub).
_ADDRESS_NAME = rf"(?!{_UUID})(?!(?:{_NOUN_RE})(?:e?s)?\b)[a-z0-9][a-z0-9-]*\b"
#: Addresses kept verbatim: a URL, a markdown link target, a dotted hostname, the hosts named after a host noun
#: ("hosts cafe1234, deadbeef2 and web01": every name of the list).
_ADDRESS = re.compile(
    r"\]\([^)\s]*\)|\bhttps?://\S+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b"
    rf"|\b{_HOST_NOUNS}\s+{_ADDRESS_NAME}"
    rf"(?:\s*(?:,|/|\band\b|&)\s*{_ADDRESS_NAME})*",
    re.IGNORECASE,
)

#: Words after which an object noun reads on its own ("the case", "this decision").
_DETERMINERS = frozenset(
    {"the", "a", "an", "this", "that", "these", "those", "its", "their", "each", "every", "same", "one", "both"}
)
#: Words after which the noun needs "the" ("in case X" -> "in the case").
_NEEDS_ARTICLE = frozenset(
    [
        "of",
        "in",
        "on",
        "for",
        "with",
        "from",
        "to",
        "by",
        "at",
        "into",
        "under",
        "via",
        "and",
        "or",
        "close",
        "answer",
        "approve",
        "launch",
        "see",
        "read",
        "delete",
        "open",
        "reopen",
        "run",
        "check",
    ]
)
#: An id written alone: a UUID, or a short hexadecimal id of 7 to 12 characters with a digit and a letter a-f.
_BARE_ID = rf"{_EDGE_BEFORE}(?:{_UUID}|(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{{7,12}}){_EDGE_AFTER}"
#: Bare ids joined by commas, slashes, "&" or "and" ("1a2b3c4d, 5e6f7a8b9c, and 0d9e8f7a6b").
_BARE_RUN = re.compile(
    rf"{_BARE_ID}(?:\s*(?:,\s*(?:and\b\s*)?|/|&|\band\b)\s*{_BARE_ID})*",
    re.IGNORECASE,
)
_BARE_ID_RE = re.compile(_BARE_ID, re.IGNORECASE)
#: An id token a store may name: a UUID or 6 to 12 hexadecimal characters with a digit.
_NAMEABLE = re.compile(rf"{_EDGE_BEFORE}(?:{_UUID}|(?=[0-9a-f]*\d)[0-9a-f]{{6,12}}){_EDGE_AFTER}", re.IGNORECASE)
#: A list item whose whole content is ids, an object noun before them allowed ("- case 96ba1fe7").
_ID_ONLY_ITEM = re.compile(
    rf"^(?P<lead>[ \t]*(?:[-*\u2022]|\d+[.)])[ \t]+)"
    rf"(?:(?:{_NOUN_RE})(?:e?s)?\s+(?:#\s*)?{_EDGE_BEFORE}{_NOUN_TOKEN}{_EDGE_AFTER}|{_BARE_ID})"
    rf"(?:\s*(?:,\s*(?:and\b\s*)?|/|&|\band\b)\s*{_BARE_ID})*"
    r"[ \t]*[.,;]?[ \t]*$",
    re.IGNORECASE,
)
_DOUBLE_COMMA = re.compile(r",(?:\s*,)+")
#: What a scrub must never leave: an empty list item, ",,", a separator left dangling (": and."), "is,".
_DAMAGE = {
    "empty list item": re.compile(r"^[ \t]*(?:[-*\u2022]|\d+[.)])[ \t]*$", re.MULTILINE),
    "double comma": re.compile(r",\s*,"),
    "dangling separator": re.compile(r"[:;,]\s*(?:and|or)\s*[.,;:]", re.IGNORECASE),
    "verb without object": re.compile(r"\b(?:is|are|was|were)\s*,", re.IGNORECASE),
    "empty parentheses": re.compile(r"\(\s*\)"),
}
_PARENS_LEFT = re.compile(r"\(\s*(?:the\s+)?(?:(?:" + _NOUN_RE + r")(?:e?s)?)?\s*\)", re.IGNORECASE)
_SPACES = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;:)])")

#: Keys whose values are never prose: links, ids, enums.
_SKIPPED_KEYS = frozenset(
    {"url", "link", "href", "id", "vertical", "severity", "source", "priority", "posture_trend", "product", "stage"}
)


def _mask_addresses(text: str) -> tuple[str, list[str]]:
    kept: list[str] = []

    def _keep(match: re.Match[str]) -> str:
        kept.append(match.group(0))
        return f"\x00{len(kept) - 1}\x00"

    return _ADDRESS.sub(_keep, text), kept


def _unmask(text: str, kept: list[str]) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], text)


def internal_ids(text: str) -> list[str]:
    """The internal ids *text* prints, in order (empty when it reads clean)."""
    if not isinstance(text, str) or not text:
        return []
    masked, _ = _mask_addresses(text)
    found = [m.group(0) for m in _NOUN_WITH_IDS.finditer(masked)]
    rest = _NOUN_WITH_IDS.sub(" ", masked)
    found += [m.group(0) for m in _BARE_UUID.finditer(rest)]
    rest = _BARE_UUID.sub(" ", rest)
    found += [m.group(0) for m in _BARE_SHORT_ID.finditer(rest)]
    return found


def _noun_alone(match: re.Match[str]) -> str:
    noun = match.group("noun")
    before = match.string[: match.start()]
    previous = re.search(r"([A-Za-z]+)\W*$", before)
    sentence_start = not before.strip() or before.rstrip().endswith((".", "!", "?", ":", "\n"))
    if sentence_start:
        return f"The {noun.lower()}"
    if previous and previous.group(1).lower() in _DETERMINERS:
        return noun
    if previous and previous.group(1).lower() in _NEEDS_ARTICLE:
        return f"the {noun}"
    return noun


def id_tokens(text: str) -> list[str]:
    """The hexadecimal id tokens of the internal ids *text* prints, lower-cased, in order, once each."""
    seen: dict[str, None] = {}
    for found in internal_ids(text):
        for token in re.findall(rf"{_UUID}|[0-9a-f]{{6,}}", found, re.IGNORECASE):
            seen.setdefault(token.lower(), None)
    return list(seen)


def _name_of(token: str, names: Mapping[str, str]) -> str | None:
    """The title *names* holds for *token* (a full id, or the prefix of exactly one id)."""
    token = token.lower()
    if token in names:
        return names[token]
    found = [title for full, title in names.items() if full.startswith(token)]
    return found[0] if len(found) == 1 else None


def _unnamed(count: int) -> str:
    return "an unnamed item" if count == 1 else f"{count} unnamed items"


def _drop_id_only_items(text: str, stats: dict[str, int] | None) -> str:
    """*text* without its list items made only of ids; each group dropped becomes one counting line."""
    out: list[str] = []
    lead: str | None = None
    dropped = 0

    def _flush() -> None:
        nonlocal dropped, lead
        if dropped:
            out.append(f"{lead}{_unnamed(dropped)}")
            if stats is not None:
                stats["unnamed"] = stats.get("unnamed", 0) + dropped
        dropped, lead = 0, None

    for line in text.split("\n"):
        match = _ID_ONLY_ITEM.match(line)
        if match:
            ids = len(_BARE_ID_RE.findall(line)) or 1
            lead = lead if lead is not None else match.group("lead")
            dropped += ids
            continue
        _flush()
        out.append(line)
    _flush()
    return "\n".join(out)


def scrub_internal_ids(text: str, names: Mapping[str, str] | None = None, stats: dict[str, int] | None = None) -> str:
    """*text* without its internal ids, its structure kept readable (#6287).

    An id *names* resolves (full id to title) becomes its quoted title; a noun followed by ids
    keeps the noun; a list item of ids alone is dropped, counted on one line; a run of bare ids
    becomes "an unnamed item" or "N unnamed items". *stats*, when given, counts the unnamed ones.
    """
    if not isinstance(text, str) or not internal_ids(text):
        return text
    masked, kept = _mask_addresses(text)
    if names:
        printed = set(id_tokens(text))

        def _named(match: re.Match[str]) -> str:
            title = _name_of(match.group(0), names) if match.group(0).lower() in printed else None
            if not title:
                return match.group(0)
            kept.append(f'"{title}"')
            return f"\x00{len(kept) - 1}\x00"

        masked = _NAMEABLE.sub(_named, masked)
    out = _drop_id_only_items(masked, stats)
    out = _NOUN_WITH_IDS.sub(_noun_alone, out)

    def _run(match: re.Match[str]) -> str:
        count = len(_BARE_ID_RE.findall(match.group(0)))
        previous = re.search(r"([A-Za-z]+)\W*$", match.string[: match.start()])
        if previous and previous.group(1).lower() in _DETERMINERS:
            return ""
        if stats is not None:
            stats["unnamed"] = stats.get("unnamed", 0) + count
        return _unnamed(count)

    out = _BARE_RUN.sub(_run, out)
    out = _PARENS_LEFT.sub("", out)
    out = _DOUBLE_COMMA.sub(",", out)
    out = _SPACE_BEFORE_PUNCT.sub(r"\1", _SPACES.sub(" ", out))
    return _unmask(out, kept).strip()


def prose_damage(value: Any) -> list[str]:
    """What the prose strings of *value* still show of a broken scrub (empty bullet, orphan separator)."""
    found: list[str] = []
    if isinstance(value, str):
        masked, _ = _mask_addresses(value)
        found += [label for label, pattern in _DAMAGE.items() if pattern.search(masked)]
    elif isinstance(value, list):
        for item in value:
            found += prose_damage(item)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if not (isinstance(key, str) and _skipped(key)):
                found += prose_damage(item)
    return sorted(set(found))


def _skipped(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SKIPPED_KEYS or lowered.endswith(("_id", "_ids", "_url", "_link"))


def scrub_prose(value: Any, names: Mapping[str, str] | None = None, stats: dict[str, int] | None = None) -> Any:
    """*value* (a parsed agent answer) with every prose string scrubbed; links, ids and enums kept.

    *names* (full id to title) names the ids it resolves; *stats* counts the unnamed ones.
    """
    if isinstance(value, str):
        return scrub_internal_ids(value, names, stats)
    if isinstance(value, list):
        return [scrub_prose(item, names, stats) for item in value]
    if isinstance(value, Mapping):
        return {
            key: item if isinstance(key, str) and _skipped(key) else scrub_prose(item, names, stats)
            for key, item in value.items()
        }
    return value


__all__ = ["id_tokens", "internal_ids", "prose_damage", "scrub_internal_ids", "scrub_prose"]
