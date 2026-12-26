# SPDX-License-Identifier: Apache-2.0
"""Who wrote a CTEM ticket, and whether the sync may replace its description (#6448).

The ticketing sync writes the title, the fields and the description only of a ticket it created. The
sync record says which one it is (``origin``: :data:`CREATED` or :data:`LINKED`). A record without it
proves nothing: the ticket itself is read (:func:`proves_created`), and without proof it is a person's.

A description the sync did create is replaced only when nobody's words would be lost
(:func:`keep_reason`): it is still what the sync last wrote (``body_digest``), or, on a record older
than the digest, every line of it is the sync's own or stands in the new text. #6608: a case renamed or
given other assets since fails that comparison on the sync's own lines, so they are left out of it
(:func:`without_case_facts`) once the tracker's history proves that nobody changed the description.

Pure rules only: the reads, the writes and the comments are in ``ctem_ticketing``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.models.ctem_case import REMEDIATION_KINDS

#: ``sync.origin`` of a ticket the sync opened itself.
CREATED = "created"
#: ``sync.origin`` of a ticket written elsewhere and linked to the case (relink, adopt, recorded by hand).
LINKED = "linked"

#: What every correlation label starts with, whatever the case or the target.
CORRELATION_LABEL_PREFIX = "xtm-ctem-"

#: Why a description was left as it is, in the words the ticket comment and the answer carry.
KEPT_LINKED = "the ticket was written outside the sync"
KEPT_EDITED = "it was edited by hand since XTM One wrote it"
KEPT_DROPS = "it holds lines or steps the new text would drop"
KEPT_UNREAD = "this ticketing system's description cannot be read"

#: The line every body the sync wrote ends with, in the current format and in the one before #5688.
_SIGNATURE = re.compile(r"^\W*(?:XTM One reference|Correlation):\s*`?" + CORRELATION_LABEL_PREFIX + r"\w", re.I | re.M)


@dataclass(frozen=True)
class RemoteBody:
    """A ticket's description as its system holds it now."""

    text: str
    #: The system's own field carries a correlation of the sync (a label, ServiceNow's ``correlation_id``).
    stamped: bool = False


def origin_of(ticket: Mapping[str, Any] | None) -> str:
    """The origin recorded on *ticket*: :data:`LINKED`, :data:`CREATED`, or ``""`` when the record does not say."""
    sync = (ticket or {}).get("sync") or {}
    origin = sync.get("origin")
    # #6692: a case that adopted a ticket the sync opened for another case is told so when that case leaves it.
    if origin != CREATED and (sync.get("adopted") or sync.get("adopted_from")):
        return LINKED
    return str(origin) if origin in (CREATED, LINKED) else ""


def shared_origin(tickets: Iterable[Mapping[str, Any]]) -> str:
    """The origin of one ticket followed by several cases, from their records: created when one of them says so,
    linked when they all do, else ``""``."""
    found = {origin_of(ticket) for ticket in tickets}
    if CREATED in found:
        return CREATED
    return LINKED if found == {LINKED} else ""


def proves_created(body: RemoteBody) -> bool:
    """Whether the ticket itself proves the sync opened it: its signature line and its stamp, both.

    The signature alone is not enough: a rewrite before #6448 may have put it on a person's ticket. The
    stamp alone is not either: an adoption labels a person's ticket.
    """
    return body.stamped and bool(_SIGNATURE.search(body.text or ""))


def body_digest(text: str) -> str:
    """The digest of a description, white space aside, so a tracker that re-wraps the text changes nothing."""
    return hashlib.sha256(" ".join((text or "").split()).encode()).hexdigest()[:24]


# --- What a new text would drop ------------------------------------------------------------

#: How a remediation kind reads on a ticket (#5688); any other kind is humanised by :func:`humanize`.
REMEDIATION_WORDS = {
    "upgrade": "Upgrade",
    "patch": "Apply the patch",
    "config": "Change the configuration",
    "course_of_action": "Apply the course of action",
    "manual": "Manual fix",
    "restore_control": "Restore the control",
    "restore_coverage": "Restore the coverage",
}


def humanize(value: object) -> str:
    """A machine value in words (#5688): ``control_decay`` reads ``Control decay`` (pure)."""
    text = " ".join(str(value or "").replace("_", " ").split())
    return text[:1].upper() + text[1:]


def fix_words(kind: object) -> str:
    """The words of a remediation *kind* on the Fix line of a ticket (pure)."""
    return REMEDIATION_WORDS.get(str(kind or ""), humanize(kind))


_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])+)\]\(\S+?\)")
_ESCAPED = re.compile(r"\\([\[\]\\])")
_MARKER = re.compile(r"^(?:#{1,6}|[-*\u2022]|\d{1,4}[.)])\s+")
_ASSETS_LABEL = "affected assets: "
_MORE = re.compile(r"\s*\(\+\d+ more\)$")
_SEVERITY = r"severity: (?:p\d|not set)(?: \([^)]*\))?"
_DUE = r"due \(sla\): \d{4}-\d\d-\d\d(?: \(breached\))?"
#: Every kind the model knows, as a Fix line named it before #5688 (the raw kind) and names it since (#6608).
_KINDS = "|".join(re.escape(words.casefold()) for kind in REMEDIATION_KINDS for words in (kind, fix_words(kind)))
#: The lines the sync itself writes, in the current format and in the one before #5688, whatever their values.
_OWN_LINES = tuple(
    re.compile(pattern)
    for pattern in (
        r"-{3,}",
        r"(?:why|evidence|steps|affected assets(?:, by owner)?|done when|links"
        r"|remediation steps(?: \(approved at mobilize\))?):?",
        _SEVERITY,
        _DUE,
        r"trigger: [a-z_]+",
        _SEVERITY + r"(?: \| " + _DUE + r")? \| trigger: [a-z ]+",
        r"fix: (?:" + _KINDS + r")(?: to \S+)?",
        r"target version: \S+",
        r"the fix is applied on every affected asset; xtm one re-tests it and closes the case\.",
        r"the (?:approved )?steps are done; xtm one then checks the case again\.",
        r"the (?:approved )?steps are on the case\.",
        r"(?:case and loop trace|open the case in xtm one)(?:: \S+)?",
        r"\(?the remaining steps are on the case\.\)?",
        r"and \d+ more \(listed on the case\)|\d+ more assets in the attached csv \(\d+ in all\)\.",
        r"correlation: xtm-ctem-\S+(?: \(keep it: xtm one finds this ticket by it\))?",
        r"xtm one reference: xtm-ctem-\S+",
        r"this ticket covers \d+ xtm one ctem cases, one section each\. each case closes on its own re-test; "
        r"closing this ticket reaches every case below\.",
    )
)


def _plain(line: str) -> str:
    """One line without its Markdown (marker, links, bold, code), lower-cased; a struck text keeps its marks."""
    text = _LINK.sub(lambda m: _ESCAPED.sub(r"\1", m.group(1)), line.strip())
    text = _MARKER.sub("", text).replace("**", "").replace("`", "")
    return " ".join(text.split()).casefold()


def _is_known(line: str, known: Collection[str]) -> bool:
    """Whether *line* is one of *known*, or the head of one the description limit cut."""
    return line in known or (line.endswith("...") and any(k.startswith(line[:-3]) for k in known))


def _kept_in(line: str, known: Collection[str], pieces: Collection[str]) -> bool:
    if line in pieces or _is_known(line, known) or any(pattern.fullmatch(line) for pattern in _OWN_LINES):
        return True
    if line.startswith("ctem case: "):
        return line.removeprefix("ctem case: ") in known
    if line.startswith(_ASSETS_LABEL):
        names = _MORE.sub("", line.removeprefix(_ASSETS_LABEL)).split(", ")
        return all(name in pieces for name in names)
    return False


def dropped_lines(current: str, new: str, *, replaced: Sequence[str] = ()) -> list[str]:
    """The lines of *current* that are neither the sync's own nor in *new*, in order.

    *replaced* are lines the sync is known to have written (the steps of the plan a new one replaces, the text
    of one case alone on a ticket now shared): they are dropped on purpose.
    """
    known = {_plain(line) for line in [*new.split("\n"), *replaced]}
    known.discard("")
    pieces = known | {name for line in known for name in line.partition(": ")[2].split(", ") if name}
    return [
        line.strip()
        for line in (current or "").split("\n")
        if _plain(line) and not _kept_in(_plain(line), known, pieces)
    ]


#: The headings of the parts a ticket takes from the case itself, and the ones that end them.
_CASE_PART = re.compile(r"(?:why|affected assets(?:, by owner)?):?")
_OTHER_PART = re.compile(r"(?:evidence|steps|done when|links|remediation steps(?: \(approved at mobilize\))?):?|-{3,}")
#: The same facts on one line each, in the format before #5688.
_CASE_FACTS = ("ctem case: ", _ASSETS_LABEL)
#: The heading of one case on a ticket several cases share: its linked title, without the marker in a Jira text.
_CASE_HEADING = re.compile(r"(?:#{1,6}\s+)?Case: " + _LINK.pattern)
#: The same heading as any tracker holds it: a plain-text one is in capitals.
_ANY_CASE_HEADING = re.compile(_CASE_HEADING.pattern, re.I)


def without_case_facts(text: str) -> str:
    """*text* without the case's title and its assets, which follow the case and not the ticket (pure, #6608).

    The steps, and every line of another part, stay: a rewrite must still not drop one the case does not hold.
    """
    kept: list[str] = []
    inside = False
    for line in (text or "").split("\n"):
        plain = _plain(line)
        if _CASE_HEADING.fullmatch(line.strip()):
            inside = False
        elif _CASE_PART.fullmatch(plain) or _OTHER_PART.fullmatch(plain):
            inside = bool(_CASE_PART.fullmatch(plain))
        elif not inside and not plain.startswith(_CASE_FACTS):
            kept.append(line)
    return "\n".join(kept)


def without_case_headings(text: str, case_ids: Collection[str]) -> str:
    """*text* without the section headings that link to one of the cases *case_ids* (pure, #6692).

    Only the heading goes: each line under it is still compared, so a person's note inside the section counts.
    """
    ends = tuple(f"/ctem/cases/{case_id})".casefold() for case_id in case_ids)
    return "\n".join(
        line
        for line in (text or "").split("\n")
        if not (_ANY_CASE_HEADING.fullmatch(line.strip()) and line.strip().casefold().endswith(ends))
    )


def keep_reason(
    body: RemoteBody,
    new: str,
    *,
    digests: Collection[str],
    replaced: Sequence[str] = (),
    case_ids: Collection[str] = (),
) -> str:
    """Why the description *body* of a ticket the sync created must stay, ``""`` when *new* may replace it.

    *digests* are the digests of the description as the sync last wrote it, one per case following the
    ticket. None recorded: the text itself is compared line by line (:func:`dropped_lines`), the section headings
    of the cases *case_ids*, those that follow or followed the ticket, aside (:func:`without_case_headings`).
    """
    wrote = {digest for digest in digests if digest}
    if wrote:
        return "" if body_digest(body.text) in wrote else KEPT_EDITED
    return KEPT_DROPS if dropped_lines(without_case_headings(body.text, case_ids), new, replaced=replaced) else ""
