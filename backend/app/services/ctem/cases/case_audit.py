# SPDX-License-Identifier: Apache-2.0

"""The audit trail of a CTEM case (#1490): every history event with its CTEM phase and autonomy class.

The case page's History reads the case events as an audit trail grouped by
CTEM phase: when the case entered each phase, how long it stayed, what an
agent did alone, what a person validated and who, what a runbook or threshold
passed automatically, what changed from -> to and what still waits on whom.
Everything here is derived at read time from the events as the viewer is
served them (``cases_view._event``), so a restricted field stays
restricted and no stored row is rewritten: an event written before this
module renders with a phase and an autonomy class like a new one.

Pure: no I/O. ``annotate`` adds ``phase``, ``autonomy``, ``actor_type``,
``headline``, ``refs`` and, on a gate, the other half of its story (a waiting
gate names its answer, an answer names since when it waited) to each served
event; ``phases`` summarises the phases in their CTEM order.

A new event kind joins the trail by adding its phase to ``KIND_PHASE`` (or
``CARRY_KINDS`` when it belongs to whatever phase the case is in) and, when
it records a change, to ``CHANGE_KINDS``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
from app.models.ctem_case import CLOSED_STATES
from app.services.ctem.cases.case_status import EVIDENCE_WAIT_LEAD
from app.services.ctem.core.scoring import (
    STAGE_DISCOVERY,
    STAGE_KEYS,
    STAGE_PRIORITIZATION,
    STAGE_REMEDIATION,
    STAGE_SCOPING,
    STAGE_VALIDATION,
)

#: The CTEM phases a case moves through, in order (the five stages of the CTEM
#: lifecycle; ``remediation`` is the Mobilization phase of the case page).
PHASES: tuple[str, ...] = tuple(STAGE_KEYS)

#: Autonomy classes, in the order the UI counts them.
AUTONOMOUS = "autonomous"
VALIDATED_BY_PERSON = "validated_by_person"
VALIDATED_BY_POLICY = "validated_by_policy"
WAITING = "waiting"
CHANGED = "changed"
BY_PERSON = "by_person"
SYSTEM = "system"
AUTONOMY_CLASSES: tuple[str, ...] = (
    AUTONOMOUS,
    VALIDATED_BY_PERSON,
    VALIDATED_BY_POLICY,
    WAITING,
    CHANGED,
    BY_PERSON,
    SYSTEM,
)

#: Actor types.
ACTOR_PERSON = "person"
ACTOR_AGENT = "agent"
ACTOR_SYSTEM = "system"

SYSTEM_ACTOR = "system"

#: The phase an event kind belongs to, whatever the case's phase.
KIND_PHASE: dict[str, str] = {
    "created": STAGE_DISCOVERY,
    "announced": STAGE_DISCOVERY,
    "exploitation": STAGE_PRIORITIZATION,
    "attack_path": STAGE_PRIORITIZATION,
    # The data behind the case's asset groups and the owner's confirmation (#3879).
    "data_context": STAGE_PRIORITIZATION,
    "threat_package": STAGE_PRIORITIZATION,
    # A stored end-of-scoping record of #4954, no longer written, still phased in an old history.
    "scoping": STAGE_PRIORITIZATION,
    # A fact scoping could not read, asked on the case instead of a close (#2798).
    "evidence_request": STAGE_PRIORITIZATION,
    "validation": STAGE_VALIDATION,
    # The OpenAEV scenario of the validation and its playability (#2468).
    "scenario": STAGE_VALIDATION,
    "source_event": STAGE_VALIDATION,
    # The declared window of a validation or re-test run (#3620).
    "validation_window": STAGE_VALIDATION,
    "retest_requested": STAGE_VALIDATION,
    # The source said fixed while the code still pins the vulnerable version (#4207).
    "source_contradiction": STAGE_VALIDATION,
    "treatment_plan": STAGE_REMEDIATION,
    # The expected loss risk quantification read, before, planned and after the fix (#3068).
    "risk": STAGE_REMEDIATION,
    "ticket": STAGE_REMEDIATION,
    "applied_change": STAGE_REMEDIATION,
    # A detection gap the detection desk proposed on the case, or its answer (#2393).
    "detection_gap": STAGE_REMEDIATION,
    # A control a person accepted as unmet, and a gap seen again on it with no card (#4384).
    "accepted_control": STAGE_REMEDIATION,
    "accepted_residual": STAGE_REMEDIATION,
}

#: The phase a gate of the CTEM catalog (``builtin_fleet_docs.CTEM_GATE_KEYS``) belongs to.
GATE_PHASE: dict[str, str] = {
    "ctem.scoping.not_relevant": STAGE_PRIORITIZATION,
    "ctem.analyst_review": STAGE_PRIORITIZATION,
    "ctem.validation.non_readonly": STAGE_VALIDATION,
    "ctem.close_without_retest": STAGE_VALIDATION,
    "ctem.remediation.decision": STAGE_REMEDIATION,
    "ctem.mobilize": STAGE_REMEDIATION,
    "ctem.production_change": STAGE_REMEDIATION,
    "ctem.accept_risk": STAGE_REMEDIATION,
}

#: Kinds that happen in whatever phase the case is in (state, owner, due, SLA, a note).
CARRY_KINDS: frozenset[str] = frozenset(
    {
        "state",
        "owner",
        "due",
        # The SLA date moved with the severity (#6869, ``case_due.SLA_KIND``).
        "sla",
        "note",
        "sla_breached",
        "owner_requested",
        "stalled",
        # loop_requested: a person or a supervising run asked the loop to run again (#4353), or a check (#7377).
        "loop_requested",
        # What that check read, whatever the phase (#7377).
        "case_check",
        # Bookkeeping of the case's membership and target: a merge, a fold, a split or a new
        # target, dated when it was written, never moves a case past discovery back to it (#5917).
        "retargeted",
        "merge",
        "merged",
        "split",
        # A signal or a member joining, leaving or returning says nothing of where the work stands (#7398):
        # a new case is in discovery by its start, a reopened one by the state it goes to (REOPENED_PHASE).
        "signal",
        "issue_added",
        "issue_closed",
        "issue_reopened",
        # An accepted case's reason edited in a person's words (#6126): reason the new words, evidence the old.
        "accepted_reason",
        # The fixed version a person recorded (#7345).
        "fixed_version",
    }
)

#: The phase a closed case is in once reopened, by the state it goes to (#7398): the phase it was closed
#: in is over. A state absent here carries that phase, as any other state move does.
REOPENED_PHASE: dict[str, str] = {
    "new": STAGE_DISCOVERY,
    "analyzing": STAGE_PRIORITIZATION,
    "remediating": STAGE_REMEDIATION,
    "validating": STAGE_VALIDATION,
}

#: Kinds that record a change of the case (rendered with from -> to).
CHANGE_KINDS: frozenset[str] = frozenset(
    {
        "state",
        "owner",
        "due",
        "sla",
        "retargeted",
        "ticket",
        "validation",
        "treatment_plan",
        "merge",
        "merged",
        "split",
        "sla_breached",
        "issue_closed",
        "issue_reopened",
        # A title set through update_ctem_case (#5640).
        "title",
        # An accepted case's reason edited (#6126).
        "accepted_reason",
        # The fixed version a person recorded (#7345).
        "fixed_version",
    }
)

#: How a note's opening words name its phase, for notes written before notes carried one.
_NOTE_PHASE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\s*(validation plan|validation|re-?test)\b", re.I), STAGE_VALIDATION),
    (re.compile(r"^\s*(mobili[sz]ation|remediation|ticket|treatment plan)\b", re.I), STAGE_REMEDIATION),
    (
        re.compile(r"^\s*(relevance verdict|relevance|expected loss|threat package|prioriti[sz]ation|triage)\b", re.I),
        STAGE_PRIORITIZATION,
    ),
    (re.compile(r"^\s*(loop opened|discovery|case read)\b", re.I), STAGE_DISCOVERY),
    (re.compile(r"^\s*scoping\b", re.I), STAGE_SCOPING),
)

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
#: ``task <id>``, ``run <id>``, ``item <id>`` (an 8+ hex prefix or a UUID) in a note.
_REF = re.compile(
    r"\b(task|run|(?:decision )?item)\s+(" + _UUID + r"|[0-9a-f]{8,12})\b",
    re.I,
)
_UUID_RE = re.compile(r"^" + _UUID + r"$")
#: Headline width: one sentence on one line.
HEADLINE_MAX = 160

#: The wording of the ``announced`` reasons the loop writes (catch-up, backfill).
ANNOUNCED_HEADLINE: dict[str, str] = {
    "catch-up": "Announced to the loop by the catch-up pass (the case opened while no fleet was listening)",
    "backfill": "Announced to the loop by the backfill (the case was opened before the loop existed)",
}
ANNOUNCED_DEFAULT = "Announced to the loop"


_NO_DATE = datetime.min.replace(tzinfo=UTC)


def _parse(at: Any) -> datetime | None:
    if isinstance(at, datetime):
        return at if at.tzinfo else at.replace(tzinfo=UTC)
    if not isinstance(at, str) or not at:
        return None
    try:
        parsed = datetime.fromisoformat(at)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def actor_type(actor: str | None, people: Iterable[str] = ()) -> str:
    """``system``, ``person`` (a user id among *people*) or ``agent`` (any other id)."""
    if not actor or actor == SYSTEM_ACTOR:
        return ACTOR_SYSTEM
    if actor in set(people):
        return ACTOR_PERSON
    return ACTOR_AGENT


def note_phase(text: str | None) -> str | None:
    """The phase a note's opening words name, ``None`` when they name none."""
    for pattern, phase in _NOTE_PHASE:
        if text and pattern.search(text):
            return phase
    return None


def _reopened_phase(kind: str | None, from_state: str | None, to_state: str | None) -> str | None:
    """The phase a state move that reopens a closed case puts it in, ``None`` for any other event (#7398)."""
    if kind != "state" or from_state not in CLOSED_STATES:
        return None
    return REOPENED_PHASE.get(to_state or "")


def _reading_key(at: datetime | None, *, reopens: bool) -> tuple[datetime, bool]:
    """Where an event is read in its history: by date, an undated event first, a reopening last of its instant.

    A failed re-test writes its ``validation`` event and the reopening at the same instant, and a
    history is read oldest first or newest first (#7398): the reopening is read after its cause in
    both, so the case page and the Cases list agree. Any other tie keeps the order given.
    """
    return at or _NO_DATE, reopens


def _served_key(event: Mapping[str, Any]) -> tuple[datetime, bool]:
    """:func:`_reading_key` of a served event."""
    reopens = _reopened_phase(event.get("kind"), event.get("from"), event.get("to")) is not None
    return _reading_key(_parse(event.get("at")), reopens=reopens)


def own_phase(event: Mapping[str, Any]) -> str | None:
    """The phase an event belongs to by itself, ``None`` for a kind that carries the case's phase.

    A state move carries it too, but for two: a case going to ``mitigated_watching`` is in
    validation, and a closed case that reopens is in the phase of the state it goes to (#7398).
    """
    kind = event.get("kind") or ""
    if kind == "gate":
        return GATE_PHASE.get(event.get("from") or "")
    if kind == "note":
        return note_phase(event.get("reason"))
    if kind == "state" and event.get("to") == "mitigated_watching":
        return STAGE_VALIDATION
    if kind == "state":
        return _reopened_phase(kind, event.get("from"), event.get("to"))
    return KIND_PHASE.get(kind)


def autonomy(event: Mapping[str, Any], kind_of_actor: str) -> str:
    """The autonomy class of one event (see ``AUTONOMY_CLASSES``)."""
    kind = event.get("kind") or ""
    if kind == "gate":
        outcome = event.get("to")
        if outcome == "passed_automatically":
            return VALIDATED_BY_POLICY
        if outcome == "answered":
            return VALIDATED_BY_PERSON
        if outcome == "cancelled":
            # A wait that ended with no answer (#4777): nobody validated it, the platform ended it.
            return SYSTEM
        return WAITING
    if kind in CHANGE_KINDS:
        return CHANGED
    if kind_of_actor == ACTOR_PERSON:
        return BY_PERSON
    if kind_of_actor == ACTOR_AGENT:
        return AUTONOMOUS
    return SYSTEM


def headline(event: Mapping[str, Any]) -> str | None:
    """One sentence that says what the event did; a note's first sentence, never its whole body.

    ``None`` when the event's own label says it all (the UI words it from kind, from and to).
    A note is markdown (#4361): its headline is plain text, the markup stripped.
    """
    kind = event.get("kind") or ""
    reason = (event.get("reason") or "").strip()
    if kind == "announced":
        return ANNOUNCED_HEADLINE.get(reason.lower(), ANNOUNCED_DEFAULT)
    if kind != "note" or not reason:
        return None
    line = next((plain_text(raw) for raw in reason.splitlines() if plain_text(raw)), "")
    first = re.split(r"(?<=[.!?])\s+", line, maxsplit=1)[0].strip()
    if len(first) > HEADLINE_MAX:
        first = first[: HEADLINE_MAX - 1].rstrip() + "\u2026"
    return first or None


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_LEAD = re.compile(r"^\s*(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)+")
_MD_MARK = re.compile(r"(\*\*|__|`|~~|(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w))")


def plain_text(line: str) -> str:
    """One markdown line as plain text: a link by its words, no emphasis, code ticks or list mark (#4361)."""
    text = _MD_LINK.sub(r"\1", line or "")
    text = _MD_LEAD.sub("", text)
    return _MD_MARK.sub("", text).strip()


# --- Readable case notes (#4361) --------------------------------------------
# A case note is read by a person on the case page: what in the prose is an id,
# a key or a tool name moves to a trailing References line (never dropped), and
# the first line is a headline of at most NOTE_HEADLINE_MAX characters. The same
# things a decision card keeps out (``decision_ask.unreadable_reasons``).

#: The first line of a note: one headline a person reads in the History row.
NOTE_HEADLINE_MAX = 120
#: The line the moved ids are listed on.
REFERENCES_HEAD = "References:"

_ADDRESS = re.compile(r"\bhttps?://\S+|[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.IGNORECASE)
#: The word that names a reference (``run``, ``work item``): kept in the prose before the marker
#: and repeated on the References line, so ``refs`` still reads ``run <id>`` there.
_QUALIFIER = r"(?P<qualifier>(?:the\s+)?(?:decision\s+item|work\s+item|item|task|run|gate|key|tool|via)\s+)?"
_REFERENCE_TOKENS = (
    # A UUID, then a hexadecimal id of 8 characters or more (one digit and one letter at least).
    _UUID,
    r"(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}(?:\.{2,3}|\u2026)?",
    # A work item or correlation key (``office:x``, ``ctem:remediation:<id>``), never a time (``10:30``).
    r"[a-z][a-z0-9_-]*:[a-z0-9](?:[a-z0-9_.:-]*[a-z0-9_])?",
    # A gate key of the CTEM catalog (``ctem.remediation.decision``): possessive, so it never backtracks
    # to a prefix of a longer dotted word (``ctem.octi.filigran`` out of a hostname, #4632); moved only
    # when it is a gate of the catalog or named as one (see :func:`_is_key`).
    r"ctem(?:\.[a-z0-9_]+){1,4}+",
    # A tool or option key (``find_assets_running``, ``act_now``): moved only when the note names it as
    # one (see :func:`_is_key`), so a plain snake_case word (``tls_findings``) stays in the prose (#4581).
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+",
)
_SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", re.IGNORECASE)
#: The verbs a tool name opens with (``find_assets_running``): a bare snake_case word led by one is a
#: tool; any other bare snake_case word is prose (#4581).
_TOOL_VERB = re.compile(
    r"(?:get|list|search|lookup|query|check|create|add|update|delete|manage|run|submit|scan|count|find|"
    r"enrich|download|export|import|promote|merge|upload|remove|resolve|publish|validate|request|apply|"
    r"dispatch|generate|render|fetch|load|store|complete|claim|schedule|cancel|reschedule|spawn|consult|"
    r"inspect|record|dispose|send|reply|forward|read|write|edit|attach|detach|archive|approve|start|stop)_",
    re.IGNORECASE,
)
#: A token of the CTEM gate key shape (``ctem.<a>.<b>``), never a correlation key (``ctem:x``).
_CTEM_DOTTED = re.compile(r"ctem(?:\.[a-z0-9_]+)+", re.IGNORECASE)
#: One entry of an existing References line: ``[2] run <id>``.
_REFERENCE_ENTRY = re.compile(r"^\[(\d+)\]\s*(.+?)\s*$")
_REFERENCE = re.compile(
    r"(?<![\w./:\[-])" + _QUALIFIER + r"`?(?P<token>" + "|".join(_REFERENCE_TOKENS) + r")`?(?![\w/:\]-]|\.\w)",
    re.IGNORECASE,
)
_RUNNING_VERSION = re.compile(r"\brunning\b[^\n]{0,80}?\b\d+\.\d+(?:\.\d+)+\b", re.IGNORECASE)
_AS_OF = re.compile(r"\bas of\b", re.IGNORECASE)


def _tidy(line: str) -> str:
    line = re.sub(r"\(\s*[,;]?\s*\)", "", line)
    line = re.sub(r"[ \t]{2,}", " ", line)
    line = re.sub(r"\s+([,.;:!?)])", r"\1", line)
    line = re.sub(r"([,;:])(?=[,;:.])", "", line)
    return line.rstrip(" ,;:").rstrip() if line.strip() else ""


def _headline_split(line: str) -> list[str]:
    """A first line longer than the headline width, split after its first sentence or a word."""
    if len(line) <= NOTE_HEADLINE_MAX:
        return [line]
    end = re.search(r"[.!?](?=\s)", line[: NOTE_HEADLINE_MAX + 1])
    cut = end.end() if end else line.rfind(" ", 0, NOTE_HEADLINE_MAX)
    if cut <= 0:
        cut = NOTE_HEADLINE_MAX
    return [line[:cut].rstrip(), line[cut:].strip()]


def readable_note(text: str, *, now: datetime | None = None) -> str:
    """*text* as a person reads it on the case page (#4361). Pure.

    Ids, work item keys, gate keys and tool names in the prose move to a trailing
    ``References:`` line (each once, numbered, with the word that named it, so ``refs``
    still reads ``run <id>``); the prose keeps a numbered marker in its place
    (``run [1]``), so no sentence is left with a dangling word (UX round 1 on #4375,
    B1). A URL or an email address stays. The first line is a
    headline of at most :data:`NOTE_HEADLINE_MAX` characters (a longer one is split
    after its first sentence). A note quoting running versions without a read
    time gets ``as of`` *now*. Code blocks are left as written.

    A note that already carries a References line keeps one (#4581): its entries
    keep their numbers, an id it lists is cited by its number, and a new entry is
    numbered after its highest ``[n]`` and added to that same line. A bare
    snake_case word is moved only when it reads as a tool or option key (named
    ``tool``, ``via`` or ``key``, backticked, or led by a tool verb).
    """
    lines = (text or "").strip().splitlines()
    found = _References(lines)
    out: list[str] = []
    fenced = False
    references_at: int | None = None
    for raw in lines:
        if raw.lstrip().startswith("```"):
            fenced = not fenced
            out.append(raw)
            continue
        if fenced or raw.strip().startswith(REFERENCES_HEAD):
            if not fenced and references_at is None:
                references_at = len(out)
            out.append(raw)
            continue
        kept: list[str] = []
        last = 0
        for address in _ADDRESS.finditer(raw):
            kept.append(_move(raw[last : address.start()], found))
            kept.append(address.group(0))
            last = address.end()
        kept.append(_move(raw[last:], found))
        line = "".join(kept)
        out.append(_tidy(line) if line != raw else raw)
    while out and not out[0].strip():
        out.pop(0)
        if references_at is not None:
            references_at -= 1
    if found.added and references_at is not None:
        # One References line, never two (#4581): the new entries join the note's own line.
        out[references_at] = out[references_at].rstrip().rstrip(";") + "; " + found.line()
    if out and references_at != 0:
        out[:1] = _headline_split(out[0])
    body = "\n".join(out).rstrip()
    if now is not None and _RUNNING_VERSION.search(body) and not _AS_OF.search(body):
        body += f"\n\nRunning versions as of {now.astimezone(UTC):%Y-%m-%d %H:%M} UTC."
    if found.added and references_at is None:
        body += f"\n\n{REFERENCES_HEAD} " + found.line()
    return body.strip()


class _References:
    """The references of one note: those its own References line lists, then the ones moved out of its prose."""

    def __init__(self, lines: list[str]) -> None:
        #: A reference or a listed id (lower case) -> its number.
        self.numbers: dict[str, int] = {}
        #: The entries moved out of the prose, in order, with their numbers.
        self.added: list[tuple[int, str]] = []
        last = 0
        fenced = False
        for raw in lines:
            if raw.lstrip().startswith("```"):
                fenced = not fenced
            if fenced or not raw.strip().startswith(REFERENCES_HEAD):
                continue
            for entry in raw.strip()[len(REFERENCES_HEAD) :].split(";"):
                marked = _REFERENCE_ENTRY.match(entry.strip())
                if not marked:
                    continue
                n, ref = int(marked.group(1)), marked.group(2).rstrip(".").strip()
                last = max(last, n)
                self.numbers.setdefault(ref.lower(), n)
                # The id itself (the last word of ``run <id>``) is cited by the same number.
                self.numbers.setdefault(ref.split()[-1].lower(), n)
        self.next = last + 1

    def number(self, ref: str, token: str) -> int:
        for key in (ref.lower(), token.lower()):
            if key in self.numbers:
                return self.numbers[key]
        n = self.next
        self.next += 1
        self.added.append((n, ref))
        self.numbers[ref.lower()] = n
        return n

    def line(self) -> str:
        return "; ".join(f"[{n}] {ref}" for n, ref in self.added)


def _is_key(match: re.Match[str]) -> bool:
    """Whether a matched token is a reference: a bare snake_case word is one only when it reads as a key."""
    token = match.group("token")
    qualifier = (match.group("qualifier") or "").strip().lower()
    if _CTEM_DOTTED.fullmatch(token):
        # A gate key of the catalog, or a dotted word named as a gate or key; a hostname
        # (``ctem.octi.filigran.io``) or its short form (``ctem.ocrq``) stays in the prose (#4632).
        if token.lower() in CTEM_GATE_KEYS:
            return True
        return bool(re.search(r"\b(?:gate|key)$", qualifier)) or "`" in match.group(0)
    if not _SNAKE.fullmatch(token):
        return True
    if re.search(r"\b(?:tool|via|key)$", qualifier) or "`" in match.group(0):
        return True
    return _TOOL_VERB.match(token) is not None


def _move(prose: str, found: _References) -> str:
    """*prose* with each reference token replaced by its marker ``[n]``, each numbered once in *found*.

    The word that named the token stays in the prose (``run [1]``, ``via [2]``); the
    References line repeats it without ``the`` or ``via`` (``[1] run <id>``). A plain
    snake_case word is left in the prose (#4581).
    """

    def _out(match: re.Match[str]) -> str:
        if not _is_key(match):
            return match.group(0)
        qualifier = match.group("qualifier") or ""
        named = re.sub(r"^(?:the\s+)?(?:via\b\s*)?", "", qualifier.strip(), flags=re.IGNORECASE)
        ref = re.sub(r"\s+", " ", f"{named} {match.group('token')}").strip()
        return f"{qualifier}[{found.number(ref, match.group('token'))}]"

    return _REFERENCE.sub(_out, prose)


def refs(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The task, run and decision item ids a note names, in order, each once."""
    if event.get("kind") != "note":
        return []
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for match in _REF.finditer(event.get("reason") or ""):
        word = match.group(1).lower()
        kind = "task" if word == "task" else "run" if word == "run" else "item"
        ref = match.group(2).lower()
        if (kind, ref) in seen:
            continue
        seen.add((kind, ref))
        out.append({"kind": kind, "id": ref, "full": bool(_UUID_RE.match(ref))})
    return out


def pair_gates(gates: Iterable[tuple[int, str, str | None]]) -> tuple[dict[int, list[int]], list[int]]:
    """Pair each gate answer with every ask of its gate it answers (#4839), read in history order.

    *gates* are ``(index, key, outcome)`` of the gate events, in the order the history is read.
    An ``answered`` (or ``passed_automatically``) event answers EVERY earlier unanswered
    ``waited`` of its key, not only the latest: a gate asked twice before its answer (the loop,
    then the SLA breach path) is answered once. Returns ``({answer index: its asks, oldest
    first}, the asks left unanswered, in index order)``. The one derivation ``annotate`` and
    ``position`` share, so the served history and the Cases list never disagree.
    """
    open_asks: dict[str, list[int]] = {}
    answers: dict[int, list[int]] = {}
    for index, key, outcome in gates:
        if outcome == "waited":
            open_asks.setdefault(key, []).append(index)
        elif key in open_asks:
            answers[index] = open_asks.pop(key)
    return answers, sorted(index for asks in open_asks.values() for index in asks)


def annotate(
    events: list[dict[str, Any]],
    *,
    people: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """The served events, each with its phase, autonomy class, actor type, headline and refs.

    *events* are the viewer's events in any order (``hydrate`` serves them
    newest first); the result keeps that order. A carry kind (state, owner,
    due, note, SLA, a signal or a member joining or leaving) takes the phase the
    case was in when it happened: the phase of the latest phased event before it,
    ``discovery`` before any. A waiting gate names its later answer (``answered_at``, ``answered_by``,
    ``outcome``) and the answer names since when it waited (``waited_since``, its first
    ask): one answer pairs every earlier ask of its gate (:func:`pair_gates`, #4839).
    """
    people = set(people)
    order = sorted(range(len(events)), key=lambda i: _served_key(events[i]))
    out: list[dict[str, Any]] = [dict(e) for e in events]
    current = STAGE_DISCOVERY
    gates: list[tuple[int, str, str | None]] = []
    for i in order:
        event = out[i]
        phase = own_phase(event)
        if phase is None:
            phase = current
        else:
            current = phase
        kind_of_actor = actor_type(event.get("actor"), people)
        event["phase"] = phase
        event["actor_type"] = kind_of_actor
        event["autonomy"] = autonomy(event, kind_of_actor)
        event["headline"] = headline(event)
        event["refs"] = refs(event)
        if event.get("kind") == "gate":
            gates.append((i, event.get("from") or "", event.get("to")))
            if event.get("to") == "waited":
                event["answer"] = None
    answers, _ = pair_gates(gates)
    for i, asks in answers.items():
        event = out[i]
        answer = {
            "at": event.get("at"),
            "outcome": event.get("to"),
            "by": event.get("reason"),
            "option": event.get("evidence"),
        }
        for asked in asks:
            out[asked]["answer"] = dict(answer)
        event["waited_since"] = out[asks[0]].get("at")
    return out


def phases(
    annotated: list[dict[str, Any]],
    *,
    runs: Iterable[Mapping[str, Any]] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    """The case's phases in CTEM order: entered, exited, duration and counts, and the current phase.

    A phase is entered at its first event and exited when the case's next
    phased event belongs to another phase (a phase re-entered keeps its first
    entry and its last exit). The current phase is the phase of the newest
    event; it has no exit and its duration runs to *now*. *runs* (fleet runs
    on the case, ``{created_at, phase?}``) count in the phase they ran in.
    """
    now = now or datetime.now(UTC)
    timed = [(t, e) for e in sorted(annotated, key=_served_key) if (t := _parse(e.get("at"))) is not None]
    rows: dict[str, dict[str, Any]] = {
        p: {
            "phase": p,
            "entered_at": None,
            "exited_at": None,
            "seconds": 0.0,
            "events": 0,
            "runs": 0,
            "autonomy": {c: 0 for c in AUTONOMY_CLASSES},
            "waiting": 0,
        }
        for p in PHASES
    }
    spans: list[tuple[str, datetime]] = []
    for at, event in timed:
        phase = event.get("phase")
        if phase not in rows:
            continue
        row = rows[phase]
        row["events"] += 1
        row["autonomy"][event.get("autonomy") or SYSTEM] += 1
        if event.get("autonomy") == WAITING and not event.get("answer"):
            row["waiting"] += 1
        if row["entered_at"] is None:
            row["entered_at"] = at
        if not spans or spans[-1][0] != phase:
            spans.append((phase, at))
    for index, (phase, start) in enumerate(spans):
        end = spans[index + 1][1] if index + 1 < len(spans) else None
        row = rows[phase]
        row["seconds"] += max(0.0, ((end or now) - start).total_seconds())
        if end is not None:
            row["exited_at"] = end
        else:
            row["exited_at"] = None
    for run in runs:
        phase = run.get("phase")
        if phase in rows:
            rows[phase]["runs"] += 1
    current = spans[-1][0] if spans else None
    for row in rows.values():
        row["entered_at"] = row["entered_at"].isoformat() if row["entered_at"] else None
        row["exited_at"] = row["exited_at"].isoformat() if row["exited_at"] else None
        row["seconds"] = round(row["seconds"], 1)
        row["current"] = row["phase"] == current
    return {"current": current, "phases": [rows[p] for p in PHASES]}


def current_phase(events: list[dict[str, Any]]) -> str | None:
    """The CTEM phase a case is in now: the phase of its newest event (``phases``' current), ``None`` with no event.

    The Cases list groups and lays out its Kanban by it (#1503); *events* are the
    viewer's served events, so a restricted field never decides a phase.
    """
    if not events:
        return None
    current = phases(annotate(events))["current"]
    return str(current) if current else None


def _user_id(value: object) -> str | None:
    try:
        return str(uuid.UUID(str(value))) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def open_wait(events: list[dict[str, Any]], owner: object = None) -> dict[str, Any] | None:
    """What a case waits on now: its newest gate that waited and was not answered, ``None`` when none.

    ``{gate, by, since}``: the gate key, who it waits on (the gate's ``reason``:
    a user id, a role or a policy name, as the loop wrote it) and since when. The
    Cases list shows it on a case Waiting for decision (#1503).

    With no open gate, the latest move into ``waiting_decision`` answers (a
    person set the status by hand, with its required reason; UX r1 B2 on #1515):
    ``gate`` ``None``, ``by`` the actor who moved it, ``since`` that move. An evidence
    park (``waits on evidence: ...``) also answers when it is newer than the newest open
    gate (#4839): the case was parked again since, and waits on that, not on the older ask.

    One derivation of who (#2452): ``by`` is a person's id whenever the case has
    one to name. A gate whose reason names a person keeps that person; any other
    reason (a role, a policy, the loop's text, none) or a move by the system
    answers the case *owner*, the person accountable for the case; the gate's
    decision item itself goes to the CTEM deciders (``access.gate_recipient``),
    who the owner may not be. ``None`` only on a case with no owner, which the
    case sweep no longer leaves open.
    """
    wait = _open_wait(events)
    if wait is None or _user_id(wait.get("by")):
        return wait
    return {**wait, "by": _user_id(owner)}


def _evidence_park(reason: object) -> bool:
    """Whether a move to ``waiting_decision`` parks the case on an open evidence request (#4839).

    Such a park newer than the newest open gate is what the case waits on instead: the case
    was moved on and parked again since. Any other later move (a gate's own park, a hand
    move) leaves the open gate named.
    """
    return str(reason or "").startswith(EVIDENCE_WAIT_LEAD)


def _left_after(since: datetime, leaves: Iterable[datetime]) -> bool:
    """Whether a state move out of ``waiting_decision`` is dated after *since* (#5873).

    A wait (an open gate, a park) ends when a later state move takes the case elsewhere:
    the case no longer waits on that decision, so it reads as waiting on nobody until the
    loop files a new gate. A move into ``waiting_decision`` (a gate's own park, an evidence
    park, #4839) never ends it.
    """
    return any(at > since for at in leaves)


def _open_wait(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    annotated = annotate(events)

    def _at(e: dict[str, Any]) -> datetime:
        return _parse(e.get("at")) or datetime.min.replace(tzinfo=UTC)

    waiting = [e for e in annotated if e.get("kind") == "gate" and e.get("to") == "waited" and not e.get("answer")]
    moves = [e for e in annotated if e.get("kind") == "state" and e.get("to") == "waiting_decision"]
    # A later move out of the wait ends it (#5873): a failed re-test moving the case to remediating.
    leaves = [_at(e) for e in annotated if e.get("kind") == "state" and e.get("to") != "waiting_decision"]
    if waiting:
        newest = max(waiting, key=_at)
        later = [m for m in moves if _at(m) > _at(newest) and _evidence_park(m.get("reason"))]
        if not later:
            if _left_after(_at(newest), leaves):
                return None
            return {"gate": newest.get("from"), "by": newest.get("reason"), "since": newest.get("at")}
        moves = later
    if not moves:
        return None
    moved = max(moves, key=_at)
    if _left_after(_at(moved), leaves):
        return None
    actor = moved.get("actor")
    return {"gate": None, "by": None if actor in (None, "", SYSTEM_ACTOR) else actor, "since": moved.get("at")}


def stalled_since(events: list[dict[str, Any]]) -> str | None:
    """When the case sweep found the case waiting on nobody, while that ``stalled`` event is its newest event (#1736).

    Any later event (a gate, an answer, a state move, a note) means something moved the case: ``None``.
    """
    dated = [e for e in events if _parse(e.get("at")) is not None]
    if not dated:
        return None
    newest = max(dated, key=lambda e: _parse(e.get("at")) or datetime.min.replace(tzinfo=UTC))
    return newest.get("at") if newest.get("kind") == "stalled" else None


_PHASE_SET: frozenset[str] = frozenset(PHASES)


def _first_newest(indexes: list[int], dates: list[datetime | None]) -> int:
    """Among *indexes* (in history order), the one with the newest date; the first of equals."""
    best = indexes[0]
    for index in indexes[1:]:
        if (dates[index] or _NO_DATE) > (dates[best] or _NO_DATE):
            best = index
    return best


def position(events: Iterable[Any], owner: object = None) -> dict[str, Any]:
    """Where a case stands, read from its events' columns in one pass (#4152).

    ``phase``, ``waiting_on`` and ``stalled_since``: what :func:`current_phase`, :func:`open_wait`
    and :func:`stalled_since` answer for the same history, without building the served events.
    Each of *events* carries ``kind``, ``from_value``, ``to_value``, ``reason``, ``actor`` and
    ``at`` (an event row, or those columns alone), in the order the history is read. The three
    functions annotate every event twice per case (a copy, its headline, its references): on the
    Cases list and the overview that was 0.1 s of the web event loop a page, and seconds for the
    overview of every visible case.

    Only the fields of a gate, a note and a status move are read. The kinds whose fields a viewer
    may be refused (a treatment plan, a risk, a threat package, a scenario) take their phase from
    their kind alone, so the answer is the same for every viewer and no restricted field decides it.
    """
    rows = list(events)
    dates = [_parse(row.at) for row in rows]
    reopens = [_reopened_phase(row.kind, row.from_value, row.to_value) is not None for row in rows]
    # The order ``annotate`` reads a history in.
    order = sorted(range(len(rows)), key=lambda index: _reading_key(dates[index], reopens=reopens[index]))
    current = STAGE_DISCOVERY
    phase: str | None = None
    newest: int | None = None
    gates: list[tuple[int, str, str | None]] = []
    moves: list[int] = []
    leaves: list[datetime] = []
    for index in order:
        row = rows[index]
        kind = row.kind or ""
        own = own_phase({"kind": kind, "from": row.from_value, "to": row.to_value, "reason": row.reason})
        if own is not None:
            current = own
        at = dates[index]
        if at is not None:
            # The case's phase is the phase of its newest dated event (``phases``' current).
            if current in _PHASE_SET:
                phase = current
            # The first given of its instant, as ``stalled_since`` reads it.
            newest_at = dates[newest] if newest is not None else None
            if newest is None or newest_at is None or at > newest_at or (at == newest_at and index < newest):
                newest = index
        if kind == "gate":
            # One answer pairs every earlier ask of its gate (#4839), the derivation ``annotate`` shares.
            gates.append((index, row.from_value or "", row.to_value))
        elif kind == "state" and row.to_value == "waiting_decision":
            moves.append(index)
        elif kind == "state":
            leaves.append(at or _NO_DATE)

    def since(index: int) -> str | None:
        at = rows[index].at
        return at.isoformat() if at else None

    _, unanswered = pair_gates(gates)
    asked_at = _first_newest(unanswered, dates) if unanswered else None
    if asked_at is not None:
        # Only an evidence park newer than the newest open gate outranks it (#4839).
        newest_ask = dates[asked_at] or _NO_DATE
        moves = [
            index for index in moves if (dates[index] or _NO_DATE) > newest_ask and _evidence_park(rows[index].reason)
        ]
    moved = _first_newest(sorted(moves), dates) if moves else None
    wait: dict[str, Any] | None = None
    if moved is not None and _left_after(dates[moved] or _NO_DATE, leaves):
        pass  # Moved out of the park since (#5873): nothing is waited on.
    elif moved is None and asked_at is not None and _left_after(dates[asked_at] or _NO_DATE, leaves):
        pass  # Moved out of the gate's wait since (#5873).
    elif moved is not None:
        # Parked again after the newest open gate (an evidence request, #4839): the case waits on that.
        actor = rows[moved].actor
        wait = {"gate": None, "by": None if actor in (None, "", SYSTEM_ACTOR) else actor, "since": since(moved)}
    elif asked_at is not None:
        gate = rows[asked_at]
        wait = {"gate": gate.from_value, "by": gate.reason, "since": since(asked_at)}
    if wait is not None and not _user_id(wait["by"]):
        # One derivation of who (#2452): a wait that names no person answers the case owner.
        wait = {**wait, "by": _user_id(owner)}
    stalled = since(newest) if newest is not None and rows[newest].kind == "stalled" else None
    return {"phase": phase, "waiting_on": wait, "stalled_since": stalled}


def run_phase(created_at: Any, annotated: list[dict[str, Any]]) -> str:
    """The phase the case was in when a fleet run started: the phase of the latest event at or before it."""
    at = _parse(created_at)
    best: tuple[tuple[datetime, bool], str] | None = None
    for event in annotated:
        t = _parse(event.get("at"))
        if t is None or at is None or t > at:
            continue
        key = _served_key(event)
        if best is None or key >= best[0]:
            best = (key, event.get("phase") or STAGE_DISCOVERY)
    return best[1] if best else STAGE_DISCOVERY
