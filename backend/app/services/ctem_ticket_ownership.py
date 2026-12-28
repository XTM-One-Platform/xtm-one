# SPDX-License-Identifier: Apache-2.0
"""Who wrote a CTEM ticket, and whether the sync may replace its description (#6448).

The ticketing sync writes the title, the fields and the description only of a ticket it created. The
sync record says which one it is (``origin``: :data:`CREATED` or :data:`LINKED`). A record without it
proves nothing: the ticket itself is read (:func:`proves_created`), and without proof it is a person's. Since #6871
every new record says it, from what the sync did and never from a mark on the ticket: a person can type both marks.

A description the sync did create is replaced only when nobody's words would be lost
(:func:`keep_reason`): it is still what the sync last wrote (``body_digest``), or, on a record older
than the digest, every line of it is the sync's own or stands in the new text. #6608: a case renamed or
given other assets since fails that comparison on the sync's own lines, so they are left out of it
(:func:`without_case_facts`) once the tracker's history proves that nobody changed the description, or once the
text itself does (:func:`own_text`, #6865: that history also counts the sync's own rewrites).

#6865: the description of an open ticket follows its case. :func:`case_facts` are the lines that say what the
case says, :func:`stale_facts` whether a description still says them. In a description a person edited, the parts
still as the sync wrote them (:func:`part_digests`) follow it alone (:func:`refresh_parts`).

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

#: The one label of every ticket the sync follows (#6871), on a system that takes labels.
TICKET_LABEL = "xtm-ctem"
#: What every reference starts with, whatever the case or the target. Before #6871 it was also a label of the ticket.
CORRELATION_LABEL_PREFIX = "xtm-ctem-"

#: Why a description was left as it is, in the words the ticket comment and the answer carry.
KEPT_LINKED = "the ticket was written outside the sync"
KEPT_EDITED = "it was edited by hand since XTM One wrote it"
KEPT_DROPS = "it holds lines or steps the new text would drop"
KEPT_UNREAD = "this ticketing system's description cannot be read"
#: #6865: no digest says whose they are, and they are not the ones of the case. Neither side is known to be right.
KEPT_DIFFERS = "its fix, its version or its steps are not the ones of the case"
KEPT_UNAPPROVED = "it lists steps nobody approved"

#: #6865: ``sync.description_outdated``, why a description no longer says what the case says. Stable codes: the case
#: page has its own words for each.
OUTDATED_KEPT = "kept"
OUTDATED_WAITING = "waiting"
OUTDATED_REFUSED = "refused"
OUTDATED_NO_ASSETS = "no_assets"

#: The line every body the sync wrote ends with, in the current format and in the one before #5688.
_SIGNATURE = re.compile(r"^\W*(?:XTM One reference|Correlation):\s*`?" + CORRELATION_LABEL_PREFIX + r"\w", re.I | re.M)

#: #6871: a whole reference, on the line the sync writes it. One is the start of another (a team's ends with its key).
_REFERENCE = re.compile(
    r"^[^\w\n]*(?:XTM One reference|Correlation):[ \t`*_]*(" + CORRELATION_LABEL_PREFIX + r"[\w-]*\w)", re.I | re.M
)
#: The part of a reference that names the case.
_CASE_REFERENCE = re.compile(CORRELATION_LABEL_PREFIX + r"[0-9a-f]{16}(?![0-9a-f])")
#: The heading of the section of one case in a shared description, and the case its link names.
_SECTION = re.compile(r"^[^\w\n]*Case: .*$", re.M)
_CASE_LINK = re.compile(r"/ctem/cases/([0-9a-f]{8})-([0-9a-f]{4})-([0-9a-f]{4})-", re.I)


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


def references_in(text: str) -> set[str]:
    """The references a description names (#6871, pure).

    A shared description has one section per case and ends with the reference of the ticket. Every case is found from
    it, under the reference of the ticket's own behaviour: a section names its case without the team, and one left out
    for want of room keeps its heading alone, whose link names the case.
    """
    found = [reference.lower() for reference in _REFERENCE.findall(text or "")]
    if not found:
        return set()
    sections = _SECTION.findall(text)
    own = _CASE_REFERENCE.match(found[-1])
    if not sections or own is None:
        return set(found)
    team = found[-1][own.end() :]
    cases = [m.group(0) for m in map(_CASE_REFERENCE.match, found) if m]
    cases += [
        CORRELATION_LABEL_PREFIX + "".join(m.groups()).lower()
        for m in map(_CASE_LINK.search, sections)
        if m is not None
    ]
    return {case + team for case in cases}


def case_of_reference(text: str) -> str:
    """The reference of the case a reference or a label starts with, ``""`` when it starts with none (#6871, pure)."""
    found = _CASE_REFERENCE.match(text or "")
    return found.group(0) if found else ""


def proves_created(body: RemoteBody) -> bool:
    """Whether the ticket itself proves the sync opened it: its signature line and its stamp, both.

    #6871: asked only of a record written before the origin was, and of a system whose stamp people do not write.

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
#: What a shared description said before #6870 where it was cut, at any character.
SHARED_CUT = "(cut: every case is listed in XTM One)"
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
        r"and \d+ more \(listed on the case\)|\d+ more assets in the attached csv \(\d+ in all\)\."
        r"|\d+ more assets, listed on the case \(\d+ in all\)\.",
        r"correlation: xtm-ctem-\S+(?: \(keep it: xtm one finds this ticket by it\))?",
        r"xtm one reference: xtm-ctem-\S+",
        r"this ticket covers \d+ xtm one ctem cases, one section each\. each case closes on its own re-test; "
        r"closing this ticket reaches every case below\.",
        r"the sections left out are on the page of each case\.|\(cut: every case is listed in xtm one\)",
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


# --- What a description says of its case (#6865) ---------------------------------------------

_SUMMARY = re.compile(r"(" + _SEVERITY + r")(?: \| (" + _DUE + r"))?(?: \| trigger: [a-z ]+)?")
_DUE_LINE = re.compile(_DUE)
_FIX = re.compile(r"fix: (" + _KINDS + r")(?: to (\S+))?")
_TARGET = re.compile(r"target version: (\S+)")
_COUNT = re.compile(r"(\d+) more assets(?: in the attached csv|, listed on the case) \((\d+) in all\)\.")
_BEFORE = "before applying"
_CUT = re.compile(r"\(?the remaining steps are on the case\.\)?|the (?:approved )?steps are on the case\.")
_BULLET = re.compile(r"^\s*[-*\u2022]\s+")
_TEAM = re.compile(r"(?:\*\*)?.+?(?:\*\*)? \((\d+)\): (.+)")
#: An asset as a ticket links it: Markdown, or the plain text of a tracker with no links.
_ASSET_LINK = re.compile(
    r"(?:\[(?:\\.|[^\]\\])+\]\(\S*/ctem/inventory/assets/[\w-]+\)|.+: \S*/ctem/inventory/assets/[\w-]+)"
)
_WORDS_OF = {kind.casefold(): fix_words(kind).casefold() for kind in REMEDIATION_KINDS}


def _parts(text: str) -> Iterable[tuple[str, str, str]]:
    """Each line of *text* that is not blank: the part it stands in (``why``, ``assets`` or ``""``), as written, plain.

    A heading opens its part and is given as ``heading``.
    """
    part = ""
    for line in (text or "").split("\n"):
        plain = _plain(line)
        if not plain:
            continue
        if _CASE_HEADING.fullmatch(line.strip()):
            part = ""
            yield "case", line, plain
        elif _CASE_PART.fullmatch(plain):
            part = "why" if plain.startswith("why") else "assets"
            yield "heading", line, plain
        elif _OTHER_PART.fullmatch(plain):
            part = ""
            yield "heading", line, plain
        else:
            yield part, line, plain


def case_facts(text: str, *, by_team: bool = True) -> list[str]:
    """The lines of a description that follow the case, in order, without their Markdown (pure, #6865).

    The severity, the SLA date, the title, the fix and its version, the owner checks and the affected assets. The
    trigger never changes, the steps are the plan's, and the count of the assets left out reads the same whatever
    the sentence of the release that wrote it. Without *by_team* the assets are their names alone, whichever team
    they are listed under.
    """
    found: list[str] = []
    for part, _line, plain in _parts(text):
        summary = _SUMMARY.fullmatch(plain)
        count = _COUNT.fullmatch(plain)
        if part == "heading":
            continue
        if summary:
            found += [fact for fact in summary.groups() if fact]
        elif count:
            found.append(f"{count.group(1)} more of {count.group(2)}")
        elif (
            part
            or plain.startswith((*_CASE_FACTS, _BEFORE))
            or _DUE_LINE.fullmatch(plain)
            or _FIX.fullmatch(plain)
            or _TARGET.fullmatch(plain)
        ):
            team = None if by_team or part != "assets" else _TEAM.fullmatch(plain)
            found += team.group(2).removesuffix(" ...").split(", ") if team else [plain]
    return found


def lists_assets(text: str) -> bool:
    """Whether a description lists at least one affected asset (pure, #6865)."""
    return any(part == "assets" for part, _line, _said in _parts(text))


def same_facts(current: str, renderings: Sequence[str], *, by_team: bool = True) -> bool:
    """Whether *current* says exactly what the case says, in one of the forms a tracker may hold it in (pure, #6865)."""
    held = case_facts(current, by_team=by_team)
    return any(held == case_facts(text, by_team=by_team) for text in renderings)


def stale_facts(current: str, renderings: Sequence[str]) -> bool:
    """Whether *current*, a text that is not the sync's alone, no longer says what the case says (pure, #6865).

    A line a person added is not a fact of the case and makes nothing stale: only a fact of the case that is
    missing does, or an asset the case no longer has.
    """
    held = case_facts(current)
    for text in renderings:
        wanted = case_facts(text)
        if all(fact in held for fact in wanted) and not any(
            part == "assets" and plain not in wanted and _is_asset_line(line, ())
            for part, line, plain in _parts(current)
            if not _COUNT.fullmatch(plain)
        ):
            return False
    return True


# --- The parts of an edited description that still follow the case (#6865) ---------------------

#: The parts a ticket takes from its case that a refresh may replace alone: the line of the severity and the SLA
#: date, the title under "Why", the affected assets. The fix, the version and the steps are instructions: never.
FACT_PARTS = ("summary", "why", "assets")


def _part_spans(units: Sequence[str]) -> dict[str, tuple[int, int, str]]:
    """Where each of :data:`FACT_PARTS` stands in *units*: its first and last unit, and its heading (pure).

    A unit is what a tracker replaces whole: a line of text, a node of a Jira document. A part found twice, as on a
    ticket several cases share, or in a unit that holds anything else is left out.
    """
    found: dict[str, list[int]] = {}
    headings: dict[str, str] = {}
    spoiled: set[str] = set()
    part = ""
    for at, unit in enumerate(units):
        held: set[str] = set()
        for line in unit.split("\n"):
            plain = _plain(line)
            if not plain:
                continue
            if _CASE_PART.fullmatch(plain):
                part = "why" if plain.startswith("why") else "assets"
                if part in headings:
                    spoiled.add(part)
                headings[part] = plain
                held.add("heading")
            elif _OTHER_PART.fullmatch(plain) or _CASE_HEADING.fullmatch(line.strip()):
                part = ""
                held.add("heading")
            elif not part and _SUMMARY.fullmatch(plain):
                if "summary" in found:
                    spoiled.add("summary")
                held.add("summary")
            else:
                held.add(part or "other")
        for name in held.intersection(FACT_PARTS):
            found.setdefault(name, []).append(at)
            if len(held) > 1:
                spoiled.add(name)
    return {name: (ats[0], ats[-1], headings.get(name, "")) for name, ats in found.items() if name not in spoiled}


def part_digests(text: str) -> dict[str, str]:
    """The digest of each of :data:`FACT_PARTS` in *text*, ``""`` for one that cannot be told apart (pure)."""
    lines = (text or "").split("\n")
    spans = _part_spans(lines)
    return {
        name: body_digest("\n".join(lines[spans[name][0] : spans[name][1] + 1])) if name in spans else ""
        for name in FACT_PARTS
    }


def stale_parts(units: Sequence[str], new: Sequence[str], digests: Mapping[str, str]) -> list[tuple[str, slice, slice]]:
    """The parts of *units* a refresh replaces by those of *new*, last one first: name, where, by what (pure).

    Only a part whose digest is still the one in *digests*, that stands under the same heading in both and says
    something else in *new*. The case alone decides what it says, whatever the marks a tracker adds.
    """
    spans, wanted = _part_spans(units), _part_spans(new)
    found: list[tuple[str, slice, slice]] = []
    for name in FACT_PARTS:
        if name not in spans or name not in wanted or spans[name][2] != wanted[name][2]:
            continue
        here, there = (slice(span[0], span[1] + 1) for span in (spans[name], wanted[name]))
        held, says = "\n".join(units[here]), "\n".join(new[there])
        if body_digest(held) == digests.get(name) and _said(held) != _said(says):
            found.append((name, here, there))
    return sorted(found, key=lambda change: change[1].start, reverse=True)


def _said(text: str) -> list[str]:
    return [plain for line in text.split("\n") if (plain := _plain(line))]


def refresh_parts(text: str, new: str, digests: Mapping[str, str]) -> tuple[str, list[str]]:
    """*text* with its :func:`stale_parts` as *new* says them, every other character kept, and their names (pure)."""
    lines, wanted = (text or "").split("\n"), new.split("\n")
    end = "\r" if "\r\n" in (text or "") else ""
    changes = stale_parts(lines, wanted, digests)
    for _name, here, there in changes:
        lines[here] = [line + end for line in wanted[there]]
    return "\n".join(lines), [name for name, _here, _there in changes]


def _instructions(text: str) -> tuple[list[str], list[str]]:
    """The kinds of fix and the versions a description asks for, in order (pure)."""
    kinds: list[str] = []
    versions: list[str] = []
    for _part, _line, plain in _parts(text):
        fix, target = _FIX.fullmatch(plain), _TARGET.fullmatch(plain)
        if fix:
            kinds.append(_WORDS_OF.get(fix.group(1), fix.group(1)))
        version = fix.group(2) if fix else target.group(1) if target else None
        if version:
            versions.append(version)
    return kinds, versions


def same_instructions(current: str, new: str, *, replaced: Sequence[str] = ()) -> bool:
    """Whether *current* asks for the fix and the version *new* asks for (pure, #6865).

    A version corrected on a line the sync writes looks like the sync's own line: only its value tells. On a ticket
    whose cases changed, each value must be one of *new* or of the text of one case alone in *replaced*. A Fix line
    that *new* no longer writes (#6608) says nothing.
    """
    kinds, versions = _instructions(current)
    new_kinds, new_versions = _instructions(new)
    if sum(_plain(line).startswith("done when") for line in current.split("\n")) == sum(
        _plain(line).startswith("done when") for line in new.split("\n")
    ):
        return versions == new_versions and (not new_kinds or not kinds or kinds == new_kinds)
    old_kinds, old_versions = _instructions("\n".join(replaced))
    return set(versions) <= {*new_versions, *old_versions} and (not new_kinds or set(kinds) <= {*new_kinds, *old_kinds})


def holds_steps(current: str, plan: Sequence[str]) -> bool:
    """Whether *current* still lists every step of the recorded *plan*, in its order (pure, #6865).

    A step taken out or moved by hand leaves only lines the sync wrote. A plan the description had no room for says so.
    """
    return listed_steps(current, plan) == len(plan) or says_cut(current)


def listed_steps(current: str, plan: Sequence[str]) -> int:
    """How many steps of *plan*, from the first one and in order, *current* lists whole (pure, #6870)."""
    left = [_plain(step) for step in plan]
    for line in current.split("\n"):
        if left and _plain(line) == left[0]:
            left.pop(0)
    return len(plan) - len(left)


def says_cut(text: str) -> bool:
    """Whether a description says that steps it has no room for are on the case (pure, #6870)."""
    return any(_CUT.fullmatch(_plain(line)) for line in text.split("\n"))


def _is_asset(item: str, names: Collection[str]) -> bool:
    """Whether *item* is an asset name as the sync writes one: linked to its page, one of *names*, or one word.

    A link to anything else, the case included, is a person's.
    """
    if _ASSET_LINK.fullmatch(item) or item.casefold() in names:
        return True
    return not re.search(r"\s|://|\]\(", item)


def _is_asset_line(line: str, names: Collection[str]) -> bool:
    """Whether *line* has the shape of an asset line of the sync: one asset, or a team's with their number."""
    if not _BULLET.match(line):
        return False
    item = _BULLET.sub("", line).strip()
    team = _TEAM.fullmatch(item)
    if team is None or _ASSET_LINK.fullmatch(item):
        return _is_asset(item, names)
    listed = team.group(2)
    cut = listed.endswith(" ...")
    items = listed.removesuffix(" ...").split(", ")
    total = int(team.group(1))
    return all(_is_asset(i, names) for i in items) and (len(items) <= total if cut else len(items) == total)


def own_text(current: str, new: str) -> bool:
    """Whether the case's parts of *current* hold only what the sync writes there (pure, #6865).

    :func:`without_case_facts` leaves them out of the comparison, so a note a person added under "Why" or "Affected
    assets" would go unseen: one title line under each "Why", and asset lines in the shape of the sync.
    """
    names = {_plain(line) for part, line, _said in _parts(new) if part == "assets"}
    if any(plain.startswith("affected assets") for _part, _line, plain in _parts(current)) and not (
        lists_assets(current) or any(plain.startswith(_ASSETS_LABEL) for _part, _line, plain in _parts(current))
    ):
        # The heading with no asset under it: the sync never writes that, somebody emptied the list.
        return False
    titles = 0
    for part, line, plain in _parts(current):
        if part == "heading":
            titles = 0
        elif plain.startswith(_ASSETS_LABEL):
            listed = _MORE.sub("", plain.removeprefix(_ASSETS_LABEL)).split(", ")
            if not all(_is_asset(name, names) for name in listed):
                return False
        elif any(pattern.fullmatch(plain) for pattern in _OWN_LINES):
            continue
        elif part == "why":
            titles += 1
            if titles > 1:
                return False
        elif part == "assets" and not _is_asset_line(line, names):
            return False
    return True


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
