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


def scrub_internal_ids(text: str) -> str:
    """*text* without its internal ids: a noun followed by ids keeps the noun, a bare id goes."""
    if not isinstance(text, str) or not internal_ids(text):
        return text
    masked, kept = _mask_addresses(text)
    out = _NOUN_WITH_IDS.sub(_noun_alone, masked)
    out = _BARE_UUID.sub("", out)
    out = _BARE_SHORT_ID.sub("", out)
    out = _PARENS_LEFT.sub("", out)
    out = _SPACE_BEFORE_PUNCT.sub(r"\1", _SPACES.sub(" ", out))
    return _unmask(out, kept).strip()


def _skipped(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SKIPPED_KEYS or lowered.endswith(("_id", "_ids", "_url", "_link"))


def scrub_prose(value: Any) -> Any:
    """*value* (a parsed agent answer) with every prose string scrubbed; links, ids and enums kept."""
    if isinstance(value, str):
        return scrub_internal_ids(value)
    if isinstance(value, list):
        return [scrub_prose(item) for item in value]
    if isinstance(value, Mapping):
        return {
            key: item if isinstance(key, str) and _skipped(key) else scrub_prose(item) for key, item in value.items()
        }
    return value


__all__ = ["internal_ids", "scrub_internal_ids", "scrub_prose"]
