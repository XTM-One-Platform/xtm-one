# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: what a person's answer to a gate decision writes on its case (#4655).

A gate that waits writes a ``waited`` gate event and parks the case in
``waiting_decision`` (``ctem_case_status.after_gate``). Before #4655 nothing but
the "Gate answered" run wrote the matching ``answered`` event, and nothing moved
the case: while that run worked (a validation check takes minutes) or when it
never wrote the event, the case read "waiting on a person" for a gate nobody owed
(``ctem_case_audit.open_wait``, served as ``waiting_on``) with ``pending_decisions``
empty.

The answer bookkeeping now does both, in the transaction that closes the item:

- :func:`apply_answer` writes the ``answered`` gate event when the newest event of
  that gate is an unpaired ``waited`` (``ctem_case_loop.record_gate``), so
  ``waiting_on`` stops naming it;
- an answer that starts work (any option but a decline, a close, a park or an
  accept, see :func:`starts_work`; on ``ctem.mobilize``, :func:`approves_mobilize`)
  moves a case in ``waiting_decision`` to the gate's next status
  (``GATE_NEXT``, ``validating`` for ``ctem.validation.non_readonly``) or
  ``analyzing``, unless another decision or an evidence request of the case is
  still open. An answer that starts nothing (decline, close, accept, free text)
  moves nothing: the run decides, as #1675 wants. Accepting the risk is a
  person's state change with a reason and a review date (#5170): an accept answer
  never moves the case to the gate's next status (``remediating`` for
  ``ctem.remediation.decision``). On the dedicated ``ctem.accept_risk`` gate the
  option that carries ``accepted_until`` is the accept, whatever it is named (#6752), given
  by a person on any channel (#5445); a gate whose next step is none (``GATE_NEXT`` ``None``) never
  moves the case by code. Since #5483 the remediation decision accepts the same way, on any
  channel that records the person, and a free-text answer whose words accept the risk
  (:func:`text_accepts_risk`) is the accept on both gates; a free-text answer that applies
  nothing hands a case nothing else waits on back to ``analyzing``, for the run to decide.

:func:`repair` pairs the historical ``waited`` events whose decision was answered
before this fix; :func:`run_upgrade_repair` runs it once per
:data:`UPGRADE_REPAIR_VERSION` at boot, one replica at a time.

A closed case waits on nobody (#4677): :func:`pair_waits_on_close` ends every
unpaired ``waited`` gate of a case at its close, as the platform, option
:data:`CLOSED_WITH_CASE`, so the history tells the story the read model serves;
:func:`repair` does the same for the closed cases already in the database.

A wait that ended without an answer is never written ``answered`` (#4777): the
close writes :data:`WITHDRAWN` (``cancelled``), and so does :func:`pair_withdrawn`
when a gate's decision item is cancelled outside a close. Nobody answered, so the
gate reads as an ended wait with no answer: no person, no option, no latency.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services.ctem.core.card_leads import ACCEPT_COVERS_LEAD

if TYPE_CHECKING:
    from app.services.ctem_accepted_risks import Acceptance
    from app.services.ctem_case_loop import PendingEvents

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6279"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:gate-answer-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-gate-answer-repair"
#: Cases one repair read covers.
CASE_READ_BATCH = 500
#: The legacy launch key of a validation (``ctem_gate_order._EXTRA_GATE_PREFIXES``) names this gate.
_LAUNCH_GATE = "ctem:f1:launch"
_VALIDATION_GATE = "ctem.validation.non_readonly"
#: Option keys that start nothing: the case keeps its status and the run decides (#1675).
_STARTS_NOTHING: frozenset[str] = frozenset(
    {"decline", "do_not_run", "reject", "park", "later", "not_now", "no", "keep_waiting", "wait", "cancel"}
)
#: Option keys that accept the risk (#5170): a person's state change, never the work a gate starts.
_ACCEPTS_RISK: frozenset[str] = frozenset({"accept_risk", "accept", "accept_the_risk", "accepted_risk"})
#: The head of a key or label that accepts the risk, separators read as spaces (#5170).
_ACCEPT_HEADS: tuple[str, ...] = ("accept the risk", "accept risk")
_SEPARATORS = re.compile(r"[\s_-]+")
#: The head of a key or label that refuses on the accept gate (#5445): "do not accept", "no", "not now".
_REFUSAL_HEADS: tuple[str, ...] = ("do not ", "dont ", "don t ", "no ", "not ", "keep ", "decline", "reject")
#: The keys that accept without saying it on an accept-risk card filed before #6752, and only there.
_FILED_BEFORE_ACCEPTS: frozenset[str] = frozenset({"set_now", "approve"})
#: The gate whose accept answer records the acceptance itself, from the card's reason and review date (#5174).
REMEDIATION_GATE = "ctem.remediation.decision"
#: The dedicated accept gate (#5298): its accept answer records the acceptance the option carries.
ACCEPT_RISK_GATE = "ctem.accept_risk"
#: The gates whose cards are built to accept (#5174, #5298): an accept option there may say it in a word
#: ("accept"); on any other ``ctem.`` gate a person's accept is applied too (#6001), but only when the
#: option or the words name the risk (:func:`option_accepts`, :func:`text_accepts_on_gate`).
ACCEPT_GATES: frozenset[str] = frozenset({REMEDIATION_GATE, ACCEPT_RISK_GATE})
#: The keys and heads of an option that accepts the risk on a gate not built for it (#6001): never a bare
#: "accept", which on a close or a change card accepts the close or the change.
_RISK_ACCEPT_KEYS: frozenset[str] = frozenset({"accept_risk", "accept_the_risk", "accepted_risk"})
#: The word a free-text accept names on a gate not built for it (#6001): "accepted" alone on a review card
#: approves the package, it accepts no risk.
_RISK_WORD = re.compile(r"\brisks?\b")
#: The reason an accept recorded with no words of the person and no reason on the card carries (#6001): never
#: the option's label nor its effect (#5939).
ANSWERED_ACCEPT_REASON = "Risk accepted by the person's answer to the {gate} decision (no reason given)"
#: The history evidence of an accept (#6001) or a close (#6506, #6601) applied from a person's answered decision.
ANSWERED_ACCEPT_EVIDENCE = "set by {agent} on behalf of {person}, decision {item}"


def says_no_reason(reason: object) -> bool:
    """Whether *reason* is the platform's own sentence for an accept given with none (pure)."""
    before, after = ANSWERED_ACCEPT_REASON.split("{gate}")
    text = str(reason or "").strip()
    return text.startswith(before) and text.endswith(after)


def corrected_reason(note: object) -> str:
    """The reason :data:`REASON_CORRECTED_NOTE` gave back, ``""`` when *note* is another one (pure)."""
    text = str(note or "")
    return text.removeprefix(CORRECTED_HEAD) if text.startswith(CORRECTED_HEAD) else ""


_ANSWERED_ACCEPT = re.compile(r"set by (.+) on behalf of \S+, decision ([0-9a-f-]{36})")


def _reason_source(reason: object, own_words: bool) -> str:
    from app.models.ctem_accepted_risk import REASON_CARD, REASON_NONE, REASON_PERSON

    if own_words:
        return REASON_PERSON
    return REASON_NONE if says_no_reason(reason) else REASON_CARD


def accepted_evidence(evidence: object) -> tuple[bool, uuid.UUID] | None:
    """Whether the platform applied the accept :data:`ANSWERED_ACCEPT_EVIDENCE` records, and its decision (pure)."""
    found = _ANSWERED_ACCEPT.search(str(evidence or ""))
    item = _person_id(found.group(2)) if found else None
    return (found.group(1) == "the platform", item) if found and item else None


#: The refusal of an agent's ``accepted_risk`` with no person's answered accept to apply (#6001). It opens on
#: ``ctem_cases.ONLY_A_PERSON_ACCEPTS``: the rule is unchanged, the decision it may apply is named.
NO_ANSWERED_ACCEPT = (
    "only a person accepts risk: an agent sets accepted_risk only from a decision of this case a person "
    "answered with an accept, passed as decision_item_id ({why})"
)
#: The refusal of an agent's close (dismissed, or without its re-test) applied from a decision that is no person's
#: own answer of this case (#6279): the same provenance check as an accept, the words never re-read.
NO_ANSWERED_CLOSE = (
    "only a person decides this close: an agent applies it only from a decision of this case a person "
    "answered, passed as decision_item_id ({why})"
)
#: How far back the boot pass reads free-text answers a person gave and nothing applied (#6279).
REREAD_WINDOW = timedelta(days=30)
#: The ``loop_requested`` reason the boot pass writes on a case whose free-text answer was never applied (#6279):
#: the case's loop re-reads the person's words by meaning and applies them once.
REREAD_REASON = (
    "A person answered decision {item} ({gate}) in their own words on {day} and the answer was never applied "
    "(read before #6279 by a keyword matcher). Re-read the answer with get_work_item by meaning, whatever the "
    "spelling or the language, and apply the decision it gives once (an accept: update_ctem_case state "
    "accepted_risk with decision_item_id {item}); never ask the same person again."
)
#: A review horizon an accept option names in its key, label or effect: ``accept_90d``, "in 90 days" (#5298).
_REVIEW_DAYS = re.compile(r"\b(\d{1,3})\s*d(?:ays?)?\b")
#: A clause of a free-text answer that accepts the risk (#5483, #5514): "we accept the risk", "risk accepted",
#: "this is acceptable", "acceptable risk", "we accept it", "accepted".
_TEXT_ACCEPTS = re.compile(
    r"\baccept(?:s|ed|ing)?\s+(?:the\s+|this\s+|that\s+|our\s+|its\s+|these\s+|those\s+)?risks?\b"
    r"|\brisks?\s+(?:is\s+|are\s+)?accepted\b"
    r"|\b(?:it|this|that|risk|which)(?:'s|\s+(?:is|seems|looks|sounds|remains))\s+(?:\w+\s+)?acceptable\b"
    r"|\bacceptable\s+risks?\b"
    r"|^(?:\w+\s+)?acceptable$"
    r"|\baccept(?:s|ed)?\s+it\b"
    r"|\baccept(?:s|ed)?\s+(?:this|that)$"
    r"|\b(?:it|this|that)(?:\s+is|'s)?\s+accepted\b"
    r"|\b(?:we|i)\s+(?:have\s+)?accept(?:ed)?$"
    r"|^(?:(?:ok|okay|yes|fine)\s+)?accepted$"
)
#: A refusal anywhere in the text makes it no accept (#5483, #5514): "we do not accept the risk", "not acceptable".
_TEXT_REFUSES = re.compile(
    r"(?:\b(?:not|never|cannot|cant|dont|wont|isnt|arent|doesnt|didnt|wasnt|refuse to|decline to|unable to)|n't)\s+"
    r"(?:\w+\s+){0,3}accept|\bno\s+(?:\w+\s+){0,2}accept|\brisks?\s+(?:is|are)\s+not\s+accepted\b|\bunacceptable\b"
)
#: A close that leaves the acceptance out (#6752): "Close without accepting the risk", "Close instead of accepting it".
_WITHOUT_ACCEPTING = re.compile(r"\b(?:without|instead of|rather than)\s+(?:(?:an?|any|the)\s+)?accept")
#: The separators inside a key or a compound word (``close_accepted_risk``); a dash between two clauses stays.
_WORD_JOINTS = re.compile(r"(?<=\w)[_-]+(?=\w)|_+")
#: A question or a condition in the clause that accepts makes it no accept (#5483 review, #5514):
#: "can we accept the risk?", "accept the risk if ...". A context clause after the accept is not read.
_TEXT_UNSURE = re.compile(
    r"\?|\b(?:if|unless|whether|should|could|would|might|maybe|perhaps)\b"
    r"|\b(?:can|shall|may|do|must)\s+(?:we|i)\b"
)
#: A condition anywhere in the sentence that accepts refuses it (#5514 review): "..., but only if it stays internal",
#: "we accept the risk as long as it stays internal".
_TEXT_CONDITION = re.compile(r"\b(?:if|unless|provided|providing|as long as|assuming|on condition|subject to)\b")
#: Sentence and clause bounds of a free-text answer (#5514).
_SENTENCES = re.compile(r"(?<=[.!?;])\s+|\n+")
_CLAUSES = re.compile(r"[,:()]|\s-\s")
#: The refusals of an accept answer missing what the case page's Accept risk dialog asks (#5174).
ACCEPT_NEEDS_REASON = "accepting the risk needs a reason"
#: The note the boot repair writes when it gives an accepted case back the reason its card proposed (#5939).
REASON_CORRECTED_NOTE = (
    "Accepted reason corrected: the card's proposed reason replaces the option text recorded at the accept. {reason}"
)
#: How that note starts, before the reason itself.
CORRECTED_HEAD = REASON_CORRECTED_NOTE.partition("{reason}")[0]
ACCEPT_NEEDS_DATE = "accepting the risk needs a review date (the day the case returns to New)"
ACCEPT_NEEDS_PERSON = "only a person accepts risk"
#: The refusals of an accept-risk card at filing (#6752, :func:`accept_card_problem`).
ACCEPT_CARD_NEEDS_DATE = (
    "an accept-risk card says which option accepts the risk: set accepted_until on it, in ask.options[] (the end "
    "date YYYY-MM-DD, or none when a person asked for no end date), and on no other option; nothing was written"
)
ACCEPT_CARD_DATE_PASSED = "ask.options[{key}].accepted_until {day} has passed: give a date to come; nothing was written"
ACCEPT_CARD_NOT_AN_ACCEPT = (
    'ask.options[{key}] "{label}" carries accepted_until, so choosing it accepts the risk, but it reads as a refusal '
    "or a close: set accepted_until on the option that accepts, or reword this one; nothing was written"
)
#: On any other gate choosing the option starts work or closes the case: its date would be shown and stored nowhere (#7270).
ACCEPT_CARD_DATE_UNREAD = (
    'ask.options[{key}] "{label}" carries accepted_until, but choosing it does not accept the risk on this card: give '
    "the option that accepts the risk the key accept_risk, or leave accepted_until out; nothing was written"
)
#: The refusal of an accept whose end date, given by the card or the answer, has passed (#7270): never a default instead.
ACCEPT_DATE_PASSED = (
    "the end date on this decision, {day}, has passed: nothing was accepted. Answer on the decision card with a new "
    "end date, or ask for a new decision"
)
#: The result of a remediation decision answered with an accepted risk (#5174): the case is closed by the answer.
ACCEPTED_RESULT = "Answered: risk accepted on CTEM case {case_id} until {until} by {who}: {reason}"
#: The decision statuses that end a gate's wait.
_ANSWERED = "answered"
#: The outcome of a gate wait that ended without an answer (#4777): its decision was withdrawn or the case closed.
WITHDRAWN = "cancelled"
#: The evidence of the end a close writes on a gate still waiting (#4677): nobody answered, the case closed.
CLOSED_WITH_CASE = "closed_with_case"
#: The evidence of the end written when a gate's decision item is cancelled outside a close (#4777).
DECISION_WITHDRAWN = "decision_withdrawn"
#: Who ends a gate a close or a withdrawal ended (#4677).
_CLOSED_BY = "the platform"


def gate_key(correlation_key: object) -> tuple[str, str] | None:
    """``(catalog gate key, case id)`` of a CTEM gate decision key, else ``None``. Pure."""
    from app.services.ctem_gate_order import gate_of

    found = gate_of(correlation_key)
    if found is None:
        return None
    gate, case_id = found
    return (_VALIDATION_GATE if gate == _LAUNCH_GATE else gate), case_id


#: The decision cards outside the gate catalog the platform itself reads (#6169), by key prefix: the evidence
#: request a case files for a person (``ctem_gate_order``, ``ctem:evidence:<case>``). Never a provenance rule:
#: a person's answer is applied from any decision of the case (:func:`case_decision_key`, #6506).
ACCEPT_CARD_PREFIXES: dict[str, str] = {"ctem:evidence:": "ctem.evidence"}


def accept_card_key(correlation_key: object) -> tuple[str, str] | None:
    """``(gate, case id)`` of a decision card the platform reads by itself (#6169), else ``None``. Pure.

    A gate decision of the catalog (:func:`gate_key`), or an evidence request of :data:`ACCEPT_CARD_PREFIXES`.
    """
    found = gate_key(correlation_key)
    if found is not None:
        return found
    key = str(correlation_key or "")
    for prefix, gate in ACCEPT_CARD_PREFIXES.items():
        case_id = key[len(prefix) :].strip() if key.startswith(prefix) else ""
        if case_id and ":" not in case_id:
            return gate, case_id
    return None


def case_decision_key(correlation_key: object) -> tuple[str, str] | None:
    """``(gate, case id)`` of any decision filed on a case, ``ctem:<what it decides>:<case id>`` (#6506). Pure.

    A key of the gate catalog keeps its gate (:func:`gate_key`); any other names its own
    (``ctem:scoping-unread:<case id>`` is ``ctem.scoping-unread``). ``None`` for a key of another form.
    """
    found = gate_key(correlation_key)
    if found is not None:
        return found
    head, _, case_id = str(correlation_key or "").strip().rpartition(":")
    parts = head.split(":")
    if len(parts) < 2 or parts[0] != "ctem" or not all(part.strip() for part in parts):
        return None
    try:
        return ".".join(parts), str(uuid.UUID(case_id))
    except ValueError:
        return None


def accepts_risk(option: object, label: object = None) -> bool:
    """Whether an answer with *option* (its key, or its *label*) accepts the risk (#5170). Pure."""
    for value in (option, label):
        text = _SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip()
        if not text:
            continue
        if text.replace(" ", "_") in _ACCEPTS_RISK or text.startswith(_ACCEPT_HEADS):
            return True
    return False


def text_accepts_risk(text: object) -> bool:
    """Whether a free-text answer accepts the risk (#5483, #5514). Pure.

    A clause accepts (:data:`_TEXT_ACCEPTS`) and no refusal is anywhere in the text. The
    question and condition check is scoped to the accept (#5514): the accepting clause carries
    no uncertainty, its sentence asks no question and no clause of its sentence opens on a
    condition ("if", "unless", ...); a trailing context clause ("it would be fixed later") is not read.
    """
    raw = str(text or "").casefold().replace("\u2019", "'")
    words = " ".join(raw.split())
    if not words or _TEXT_REFUSES.search(words) is not None:
        return False
    accepted = False
    for part in _SENTENCES.split(raw):
        sentence = " ".join(part.split())
        clauses = [c.strip(" .!;") for c in _CLAUSES.split(sentence)]
        for clause in clauses:
            if not clause or _TEXT_ACCEPTS.search(clause) is None:
                continue
            if (
                "?" in sentence
                or _TEXT_UNSURE.search(clause) is not None
                or _TEXT_CONDITION.search(sentence) is not None
            ):
                return False
            accepted = True
    return accepted


def answer_accepts(
    gate: str,
    option: object,
    label: object = None,
    text: object = None,
    *,
    ask: Mapping[str, Any] | None = None,
) -> bool:
    """Whether an answer on *gate* accepts the risk (#5483, #6001). Pure.

    On every ``ctem.`` gate (#6001; before, only the :data:`ACCEPT_GATES`). With an option, the option
    decides (:func:`option_accepts`); a free-text answer (no option) accepts when its words say so
    (:func:`text_accepts_on_gate`).
    """
    if not str(gate or "").startswith("ctem."):
        return False
    if str(option or "").strip():
        return option_accepts(gate, option, label, ask=ask)
    return text_accepts_on_gate(gate, text)


def option_accepts(gate: str, option: object, label: object = None, *, ask: Mapping[str, Any] | None = None) -> bool:
    """Whether choosing *option* (its key, or its *label*) on *gate* accepts the risk (#6001). Pure.

    On an :data:`ACCEPT_GATES` gate :func:`accepts_on_gate` decides, from the card's *ask*. On any other gate the
    key or the label names the risk (``accept_risk``, "Accept the risk ..."): a bare "accept" there accepts what the
    card proposes (a close, a change), never the risk.
    """
    if gate in ACCEPT_GATES:
        return accepts_on_gate(gate, option, label, ask=ask)
    for value in (option, label):
        text = _SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip()
        if text and (text.replace(" ", "_") in _RISK_ACCEPT_KEYS or text.startswith(_ACCEPT_HEADS)):
            return True
    return False


def text_accepts_on_gate(gate: str, text: object) -> bool:
    """Whether a free-text answer on *gate* accepts the risk (#6001). Pure.

    :func:`text_accepts_risk`, and on a gate outside :data:`ACCEPT_GATES` the words name the risk.
    """
    if not text_accepts_risk(text):
        return False
    return gate in ACCEPT_GATES or _RISK_WORD.search(str(text or "").casefold()) is not None


def _names_the_acceptance(option: object, label: object = None) -> bool:
    """Whether an option that closes the case closes it by accepting the risk (#6752). Pure.

    The *label* is what the person read; the key counts when the card gave none. The words are read as a
    typed answer is (:func:`text_accepts_risk`): "Close the case and accept the risk" accepts, "Close as not
    relevant, no risk accepted" and "Close without accepting the risk" do not.
    """
    words = _WORD_JOINTS.sub(" ", str(label or "").strip() or str(option or ""))
    return _WITHOUT_ACCEPTING.search(words.casefold()) is None and text_accepts_risk(words)


def accepts_on_gate(gate: str, option: object, label: object = None, *, ask: Mapping[str, Any] | None = None) -> bool:
    """Whether an answer with *option* (its key, or its *label*) on *gate* accepts the risk (#5445, #6752). Pure.

    On the dedicated :data:`ACCEPT_RISK_GATE` the card says it as data: the option that carries
    ``accepted_until`` in *ask* is the accept, any other is not, whatever its words. A card none of whose
    options carries it was filed before #6752 (:func:`accept_card_problem` refuses one since): its words
    are read (:func:`_accepts_in_words`). On any other gate the option must say it (:func:`accepts_risk`).
    A free-text answer (no option) accepts nothing.
    """
    if gate != ACCEPT_RISK_GATE:
        return accepts_risk(option, label)
    offered = _offered(ask)
    if any(o.get("accepted_until") for o in offered):
        key = str(option or "").strip().casefold()
        return any(o.get("accepted_until") and str(o.get("key") or "").casefold() == key for o in offered)
    return _accepts_in_words(option, label)


def _offered(ask: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    return [o for o in (ask or {}).get("options") or [] if isinstance(o, Mapping)]


def _accepts_in_words(option: object, label: object = None) -> bool:
    """Whether an option of an accept-risk card filed before #6752 is its accept. Pure.

    ``set_now``, ``approve``, or a key or label that accepts; an option that refuses, or closes the case
    without accepting, is not, nor is one that says neither ("Patch now"): the run reads that answer.
    """
    if _refuses_or_closes(option, label):
        return False
    words = [_SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip() for value in (option, label)]
    return (
        words[0].replace(" ", "_") in _FILED_BEFORE_ACCEPTS
        or any(w.startswith("accept") for w in words)
        or _names_the_acceptance(option, label)
    )


def _refuses_or_closes(option: object, label: object = None) -> bool:
    """Whether an option of the accept-risk card declines, parks, refuses, or closes without accepting. Pure.

    A close is read as everywhere else (``ctem_cases.chooses_close``), unless it closes by accepting
    (:func:`_names_the_acceptance`: "Close as accepted risk").
    """
    from app.services import ctem_cases as rules
    from app.services.ctem_decision_groups import DECLINE_KEYS

    key = str(option or "").strip().casefold()
    if not key or key in _STARTS_NOTHING or key in {k.casefold() for k in DECLINE_KEYS}:
        return True
    if rules.closes_case(key) or rules.closes_on_word(key):
        return True
    if rules.chooses_close(key, label) and not _names_the_acceptance(key, label):
        return True
    for value in (key, label):
        text = _SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip() + " "
        if text.strip() in _STARTS_NOTHING or text.startswith(_REFUSAL_HEADS):
            return True
    return False


def accept_card_problem(correlation_key: object, ask: Mapping[str, Any] | None, *, now: datetime) -> str | None:
    """What is wrong with the end dates of a gate card's options, else ``None`` (#6752, #7270). Pure.

    An accept-risk card says which option accepts and until when. On every gate, a date is one to come, on an
    option that accepts the risk.
    """
    found = gate_key(correlation_key)
    if found is None:
        return None
    gate = found[0]
    accepts = [o for o in _offered(ask) if o.get("accepted_until")]
    if not accepts:
        return ACCEPT_CARD_NEEDS_DATE if gate == ACCEPT_RISK_GATE else None
    for option in accepts:
        key, label = option.get("key"), option.get("label")
        until = option_until(option)
        if until is not None and until <= now:
            return ACCEPT_CARD_DATE_PASSED.format(key=key, day=option["accepted_until"])
        if gate != ACCEPT_RISK_GATE:
            if not option_accepts(gate, key, label):
                return ACCEPT_CARD_DATE_UNREAD.format(key=key, label=label or key)
        elif _refuses_or_closes(key, label) and not _names_the_acceptance(key, label):
            return ACCEPT_CARD_NOT_AN_ACCEPT.format(key=key, label=label or key)
    return None


def starts_work(option: object, label: object = None) -> bool:
    """Whether an answer with *option* starts the gate's next step. Pure.

    A free-text answer (no option), a decline, a park, the close option or an
    accept (its key, or its *label* when given: "Accept the risk: ...", #5170)
    starts nothing: the "Gate answered" run reads it and decides (#1675).
    """
    from app.services import ctem_cases as rules
    from app.services.ctem_decision_groups import DECLINE_KEYS

    key = str(option or "").strip().casefold()
    if not key:
        return False
    if key in _STARTS_NOTHING or key in {k.casefold() for k in DECLINE_KEYS}:
        return False
    if accepts_risk(key, label):
        return False
    return not rules.closes_case(key)


#: #6637: how a key or a label may open before its words, once separators are spaces: "a) ", "b. ", "yes, ".
_OPENS_ON = r"^(?:[a-z0-9][.):] )?(?:(?:yes|ok|okay)[ ,.:;]+(?=\w))?"
#: What a "no", a "do not" or a "skip" may be about without refusing the ticket: "no pilot", "do not wait".
_KEEPS_THE_TICKET = (
    r"(?! (?:(?:a|an|the|any|for) )?(?:pilot|canary|phas|stag|test group|wait|delay|hold|postpone|defer|reboot|restart"
    r"|notify|downtime))"
)
#: An option that approves nothing at the Mobilize gate, whatever follows it (#6637).
_MOBILIZE_PUT_OFF = re.compile(
    _OPENS_ON + r"(?:declin\w*|reject\w*|refus\w*|deny|denied|hold|on hold|park\w*|postpon\w*|defer\w*|delay\w*|later"
    r"|wait\w*|snooze\w*|dismiss\w*|withdraw\w*|abort\w*|none|nothing|never|not(?! only)|stays?|revise|rework|reassess"
    r"|reconsider|revisit|re ?test|re ?validat\w*|re ?check"
    r"|(?:monitor|watch|observe)(?=$| only| it| the case)"
    r"|(?:requests?|asks?(?: for)?|needs?) (?:more|changes?|evidence|information|info|time)"
    r"|more (?:evidence|information|info|time|analysis))\b"
)
#: An option that opens on a refusal, unless a later clause opens the ticket (:data:`_OPENS_THE_TICKET`).
_MOBILIZE_REFUSED = re.compile(
    _OPENS_ON + r"(?:(?:do not|dont|don t)\b" + _KEEPS_THE_TICKET + r"|keep\b|leave\b"
    r"|no(?=$|[,.:;!]| (?:new |further |more )?(?:tickets?|actions?|changes?|remediation|mobili[sz]\w*|work|fix|need|thanks"
    r"|approval|do|dont|not|keep|it|longer|go)\b)"
    r"|without (?:an? |any )?(?:new )?ticket\b"
    r"|(?:stop|pause|skip|cancel|close)(?=$|[,.:;]| (?:it|here|now|as|for now|(?:the |this |that )?"
    r"(?:case|work|ticket|change|remediation|mobili[sz]\w*))\b))"
)
#: A clause that opens the ticket after a refusal of something else: "Do not reimage: open the ticket".
_OPENS_THE_TICKET = re.compile(
    r"(?:[,:;.(]|\band\b|\bbut\b) ?(?:then )?(?:just )?(?:open|create|file)\b[^,;.]*\b(?:tickets?|change request)\b"
)
#: An approving verb put off or emptied at once: "open later", "create no ticket", "approve nothing".
_MOBILIZE_EMPTIED = re.compile(
    _OPENS_ON
    + r"\w+ (?:(?:it|the|an?|this|that|ticket|case|change) )*(?:nothing|none|later|no ticket|not now|not yet)\b"
)
#: The ticket or the decision itself refused, wherever the option says it: "Handled by the owner, no ticket".
_TICKET_REFUSED = re.compile(
    r"\b(?:no|without(?: an?| any)?)(?: new)? tickets?\b|\b(?:do not|dont|don t|never) (?:open|create|file|mobili[sz]e)\b"
    r"|^(?:the |a )?(?:ticket|change|fix|remediation|mobili[sz]ation|approval) (?:is )?(?:not\b|later$|unnecessary\b)"
    r"|\bon hold$"
)
#: The case left as it is: a refusal, unless the option opens on the ticket itself (:data:`_LEADS_WITH_THE_TICKET`).
_CASE_STAYS_OPEN = re.compile(r"\bstays? open\b|\bkeep (?:it |the case )?open\b")
#: An option that opens on the ticket: "Open the ticket; the case stays open until the re-test". Not "open no other
#: ticket", not "open ticket stays open" (the ticket the case has), not "open the ticket if the case stays open".
_LEADS_WITH_THE_TICKET = re.compile(
    _OPENS_ON + r"(?!.*\b(?:if|unless)\b)(?:open|create|file|approve)\b(?:(?!\b(?:no|not|without|never)\b)[^,;.])*?"
    r"\b(?:tickets?|change request)\b(?! stays?\b)"
)


def _option_words(value: object) -> str:
    """A key or a label as :func:`approves_mobilize` reads it: lower case, separators as spaces, no apostrophe."""
    text = str(value or "").casefold().replace("\u2019", "'").replace("n't", "nt")
    return _SEPARATORS.sub(" ", text).strip()


def _refuses_mobilize(text: str) -> bool:
    """Whether the words *text* of an option refuse, hold or put off what the Mobilize gate asks (#6637). Pure."""
    from app.services.ctem_decision_groups import DECLINE_KEYS

    if text.replace(" ", "_") in _STARTS_NOTHING | {k.casefold() for k in DECLINE_KEYS}:
        return True
    if _MOBILIZE_PUT_OFF.search(text) or _MOBILIZE_EMPTIED.search(text):
        return True
    opened = _OPENS_THE_TICKET.search(text)
    if _MOBILIZE_REFUSED.search(text):
        return opened is None
    if opened is not None:
        return False
    if _TICKET_REFUSED.search(text):
        return True
    return _CASE_STAYS_OPEN.search(text) is not None and _LEADS_WITH_THE_TICKET.search(text) is None


def approves_mobilize(option: object, label: object = None) -> bool:
    """Whether an answer with *option* approves what the ``ctem.mobilize`` decision asks (#6637). Pure.

    The one rule of the ticket (``ctem_ticketing``) and of the case's move (:func:`apply_answer`). The keys and
    the labels are the asking agent's own words, so both are read, separators as spaces: one that declines,
    holds, waits, asks for more or closes the case approves nothing, and so does an accepted risk. Any other
    option approves, as before. An answer in the person's own words (no option) approves nothing by code: the
    agent that read them applies them by naming the decision (``ctem_ticketing.apply_written_approval``).
    """
    from app.services import ctem_cases as rules
    from app.services.ctem_gate_order import MOBILIZE

    key = str(option or "").strip()
    if not key or option_accepts(MOBILIZE, option, label) or rules.closes_case(key):
        return False
    if rules.chooses_close(option, label):
        return False
    return not any(text and _refuses_mobilize(text) for text in (_option_words(option), _option_words(label)))


def unpaired_waited(events: Iterable[Any], gate: str, work_item_id: str | None = None) -> Any | None:
    """The newest ``gate`` event of *gate* when it is ``waited`` (no later event of that gate), else ``None``. Pure.

    *events* carry ``kind``, ``from_value``, ``to_value`` and ``at``, any order. With *work_item_id*
    (#6055), several gates of one key on one case (re-tests, a refiled gate) each pair their own wait:
    once an event names that decision item, its own events alone decide (an answer already written for it
    is never written again); before, an answer naming another item of the key is left out, so the answer
    of one gate never hides the wait of the next (a wait asked once for several items of the key still
    counts, #4839). Events with no item id (written before #6055, or by a run) are read as before.
    """
    of_gate = [e for e in events if getattr(e, "kind", None) == "gate" and getattr(e, "from_value", None) == gate]
    if work_item_id:
        own = [e for e in of_gate if getattr(e, "work_item_id", None) == work_item_id]
        if own and getattr(max(own, key=lambda e: _utc(getattr(e, "at", None))), "to_value", None) != "waited":
            return None
        of_gate = [e for e in of_gate if not _of_another_item(e, work_item_id)]
    if not of_gate:
        return None
    newest = max(of_gate, key=lambda e: _utc(getattr(e, "at", None)))
    return newest if getattr(newest, "to_value", None) == "waited" else None


def _of_another_item(event: Any, work_item_id: str) -> bool:
    """Whether *event* ended the wait of another decision item than *work_item_id* (#6055). Pure."""
    other = getattr(event, "work_item_id", None)
    return bool(other) and other != work_item_id and getattr(event, "to_value", None) != "waited"


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def unpaired_gates(events: Iterable[Any]) -> list[Any]:
    """The ``waited`` event of every gate whose newest event is that wait, oldest first. Pure."""
    rows = list(events)
    gates = {getattr(e, "from_value", None) for e in rows if getattr(e, "kind", None) == "gate"}
    found = [w for g in gates if g and (w := unpaired_waited(rows, g)) is not None]
    return sorted(found, key=lambda e: _utc(getattr(e, "at", None)))


def _closing_answer(case: Any, waited: Any, at: datetime, *, evidence: str = CLOSED_WITH_CASE) -> Any:
    """The :data:`WITHDRAWN` gate event that ends *waited* with no answer (#4677, #4777).

    *evidence* says why: :data:`CLOSED_WITH_CASE` at a close, :data:`DECISION_WITHDRAWN`
    when the decision item was cancelled. Never ``answered``: nobody answered (#4777).
    Written as an event, never through ``ctem_case_loop.record_gate``: the gate key of an old
    wait may have left the catalog, and an ended wait moves no status anyway.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    return CtemCaseEvent(
        case_id=case.id,
        actor=SYSTEM_ACTOR,
        kind="gate",
        from_value=waited.from_value,
        to_value=WITHDRAWN,
        reason=_CLOSED_BY,
        evidence=evidence,
        at=max(at, _utc(getattr(waited, "at", None))),
    )


async def pair_waits_on_close(db: AsyncSession, case: Any, *, now: datetime) -> int:
    """End every gate of *case* still waiting, as its close does (#4677); answers how many.

    A closed case waits on nobody: each unpaired ``waited`` gate event gets a
    :data:`WITHDRAWN` event at *now*, by the platform, evidence :data:`CLOSED_WITH_CASE`
    (never ``answered``: nobody answered, #4777); a gate already ended stays untouched,
    so ``ctem_case_audit.open_wait`` and the History tell the same story. The
    caller commits; a demo case is left as it is.
    """
    from app.models.ctem_case import CtemCaseEvent

    if getattr(case, "demo", False):
        return 0
    result = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "gate")
    )
    waits = unpaired_gates(list(result.scalars()))
    for waited in waits:
        db.add(_closing_answer(case, waited, now))
    return len(waits)


async def pair_withdrawn(db: AsyncSession, item: Any, *, now: datetime | None = None) -> bool:
    """End the wait of the gate whose decision *item* was just cancelled (#4777); ``True`` when written.

    *item* is a CTEM gate decision (its ``correlation_key`` names the gate and the
    case). When the newest event of that gate is an unpaired ``waited``, a
    :data:`WITHDRAWN` event is written at *now*, evidence :data:`DECISION_WITHDRAWN`,
    so the close never answers it later. Nothing is written when another item of the
    same gate is still open (a gate asked again keeps waiting on it) or on a demo
    case. The case status is left as it is. The caller commits.
    """
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem_gate_order import open_gate_item_keys, waited_item_keys

    found = gate_key(getattr(item, "correlation_key", None))
    if found is None:
        return False
    gate, case_ref = found
    try:
        case_id = uuid.UUID(case_ref)
    except (ValueError, TypeError):
        return False
    case = (await db.execute(select(CtemCase).where(CtemCase.id == case_id))).scalar_one_or_none()
    if case is None or getattr(case, "demo", False):
        return False
    own_key = getattr(item, "correlation_key", None)
    still_open = {k for k in await open_gate_item_keys(db, str(case.id)) if k != own_key}
    # No key list: the wait may rest on any ``ctem:`` key of the case (``waited_item_keys``).
    rests_on = set(waited_item_keys(gate, str(case.id)) or ())
    if still_open & rests_on if rests_on else still_open:
        return False
    events = (
        (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "gate")))
        .scalars()
        .all()
    )
    waited = unpaired_waited(events, gate, str(getattr(item, "id", "") or "") or None)
    if waited is None:
        return False
    db.add(_closing_answer(case, waited, now or datetime.now(UTC), evidence=DECISION_WITHDRAWN))
    return True


def _person_id(by: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(by))
    except (ValueError, TypeError):
        return None


def proposed_reason(gate: str, ask: dict[str, Any] | None, option: dict[str, Any] | None) -> str | None:
    """The justification an accept card proposes on *gate*, else ``None`` (#5939). Pure.

    The chosen option's own ``reason`` when it carries one; on the dedicated :data:`ACCEPT_RISK_GATE`,
    else the card's context (``ask.context``): the text the option's effect calls "the reason above".
    Never the option's effect nor its label: they say what the click does, not why the risk is accepted.
    """
    own = " ".join(str((option or {}).get("reason") or "").split())
    if own:
        return own
    if gate != ACCEPT_RISK_GATE:
        return None
    # What accepting covers is a fact of the entry, never why the risk is accepted (#7282).
    lines = str((ask or {}).get("context") or "").splitlines()
    return " ".join(" ".join(x for x in lines if not x.strip().startswith(ACCEPT_COVERS_LEAD)).split()) or None


#: The ``accepted_until`` of an accept option that ends on no date: chosen by a person, as any option.
NO_END_DATE = "none"


def option_until(option: Mapping[str, Any] | None) -> datetime | None:
    """The end date an accept *option* carries as data (``accepted_until``), the end of its UTC day (#6744). Pure."""
    raw = str((option or {}).get("accepted_until") or "")
    if not raw or raw == NO_END_DATE:
        return None
    try:
        day = date.fromisoformat(raw[:10])
    except ValueError:
        return None
    return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=UTC)


def option_has_no_end(option: Mapping[str, Any] | None) -> bool:
    """Whether an accept *option* says the risk is accepted with no end date (#6744). Pure."""
    return (option or {}).get("accepted_until") == NO_END_DATE


def default_accept_day(option: Mapping[str, Any], now: datetime) -> date:
    """The end day of an accept *option* that carries none: the days it names, else the acceptance horizon. Pure."""
    from app.services import ctem_cases as rules

    named = (_SEPARATORS.sub(" ", str(option.get(f) or "")).casefold() for f in ("key", "label", "effect"))
    found = next((m for v in named if (m := _REVIEW_DAYS.search(v))), None)
    days = int(found.group(1)) if found else rules.DEFAULT_MAX_ACCEPTANCE.days
    return (_utc(now) + timedelta(days=days)).date()


def accept_date_words(until: str) -> str:
    """How a card says the end date an accept option carries (#7270). Pure."""
    return "accepted with no end date" if until == NO_END_DATE else f"accepted until {until}"


def with_accept_dates(correlation_key: object, ask: Any, *, now: datetime, before: Any = None) -> Any:
    """*ask* whose accept options carry their end date and show it, so the date read is the date stored (#7270). Pure.

    Written when the card of a case is filed or rewritten. An accept option with no date takes the one it had on
    the card *before* while it is to come, else the default (:func:`default_accept_day`), and its effect opens on
    the date unless its text says it: every channel shows the effect. The accept-risk card is left as written:
    its agent gives the date (:func:`accept_card_problem`).
    """
    found = case_decision_key(correlation_key)
    if found is None or found[0] == ACCEPT_RISK_GATE or not isinstance(ask, Mapping) or not ask.get("options"):
        return ask
    earlier = {str(o.get("key") or "").casefold(): o for o in _offered(before if isinstance(before, Mapping) else None)}
    options = [
        _with_accept_date(option, earlier.get(str(option.get("key") or "").casefold()), now)
        if isinstance(option, Mapping) and option_accepts(found[0], option.get("key"), option.get("label"))
        else option
        for option in ask["options"]
    ]
    return {**ask, "options": options}


def _with_accept_date(option: Mapping[str, Any], earlier: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    until = str(option.get("accepted_until") or "")
    if not until:
        kept = option_until(earlier)
        if option_has_no_end(earlier) or (kept is not None and kept > now):
            until = str((earlier or {})["accepted_until"])
        else:
            until = default_accept_day(option, now).isoformat()
    effect = str(option.get("effect") or "")
    shown = f"{option.get('label') or ''} {effect}".casefold()
    if ("no end date" if until == NO_END_DATE else until) not in shown:
        effect = fit(f"Risk {accept_date_words(until)}. {effect}".strip(), MAX_EFFECT_CHARS)
    return {**option, "effect": effect, "accepted_until": until}


def option_acceptance(
    gate: str,
    option: dict[str, Any],
    *,
    text: str | None,
    accepted_until: datetime | None,
    now: datetime,
    carried: bool = False,
    proposed: str | None = None,
) -> tuple[str | None, datetime | None]:
    """The reason and review date of a card's accept answer on *gate* (#5298). Pure.

    The remediation card asks both in its panel (#5174): what the person sent is kept as is, a date not sent
    being the one its option carries (#7270).
    The dedicated :data:`ACCEPT_RISK_GATE` card shows the options alone, so what the person
    did not type is what the card carries: the reason is the typed *text*, else the reason the card
    *proposed* (:func:`proposed_reason`, #5939), else the option's label as a last resort, never its
    effect; the review date is the date sent, else the one the option carries as data (:func:`option_until`,
    #6744), none when it says it has none (:func:`option_has_no_end`), else, for an option that carries no
    date, the end of the UTC day N days ahead, N read from the option (``accept_90d``, "in 90 days"), else the
    acceptance horizon. A date the option carries that has passed raises :class:`CaseRuleError` (#7270): it is
    never replaced by a default.
    *carried*: the remediation answer came from a channel that asks no reason nor date (inbox, chat,
    free text, #5483): what the person did not send is carried the same way.
    """
    from app.services import ctem_cases as rules

    if accepted_until is None and (stated := option_until(option)) is not None:
        if stated <= _utc(now):
            raise rules.CaseRuleError(ACCEPT_DATE_PASSED.format(day=stated.date()))
        accepted_until = stated
    words = " ".join((text or "").split())
    if gate != ACCEPT_RISK_GATE and not carried:
        return words or None, accepted_until
    # On a gate not built to accept (#6001) the option's label says what the card proposed, never why the
    # risk is accepted: with no words and no proposed reason the reason says the person gave none.
    fallback = (
        " ".join(str(option.get("label") or "").split())
        if gate in ACCEPT_GATES
        else ANSWERED_ACCEPT_REASON.format(gate=gate)
    )
    reason = words or " ".join((proposed or "").split()) or fallback or None
    if accepted_until is None and not option_has_no_end(option):
        day = default_accept_day(option, now)
        accepted_until = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=UTC)
    return reason, accepted_until


def _applied_acceptance(
    gate: str,
    option: dict[str, Any],
    said: Mapping[str, Any],
    *,
    text: str | None,
    answered_at: datetime,
    now: datetime,
    proposed: str | None,
) -> tuple[str | None, datetime | None, bool]:
    """The reason, the end date and "no end date" of an answered accept applied at *now*, after the answer. Pure.

    The date is the one the stored answer *said*, else the one the option carries: passed, it raises
    :class:`CaseRuleError` (#7270). An answer and an option with no date take the default, counted from the
    answer, else from *now* when that day passed.
    """
    from app.services import ctem_cases as rules

    given: datetime | None = None
    try:
        given = rules.as_utc(datetime.fromisoformat(str(said.get("accepted_until") or "")))
    except ValueError:
        given = None
    if given is None and said.get("no_end_date") is True:
        option = {**option, "accepted_until": NO_END_DATE}

    def at(when: datetime) -> tuple[str | None, datetime | None]:
        return option_acceptance(
            gate, option, text=text, accepted_until=given, now=when, carried=True, proposed=proposed
        )

    reason, until = at(answered_at)
    if until is None:
        return reason, None, True
    if until <= now:
        if given is not None or option_until(option) is not None:
            raise rules.CaseRuleError(ACCEPT_DATE_PASSED.format(day=until.date()))
        reason, until = at(now)
    return reason, until, False


def check_acceptance(
    *, by: object, reason: str | None, accepted_until: datetime | None, no_end_date: bool = False
) -> str:
    """The reason of an accept answer given on the card, or :class:`CaseRuleError` (#5174). Pure.

    The card's accept option asks what the case page's Accept risk dialog asks: a reason
    and a review date, and only a person (*by* a user id) accepts. The horizon and the
    future date are checked by ``ctem_cases.check_transition`` on the move itself.
    """
    from app.services import ctem_cases as rules

    words = " ".join((reason or "").split())
    if _person_id(by) is None:
        raise rules.CaseRuleError(ACCEPT_NEEDS_PERSON)
    if not words:
        raise rules.CaseRuleError(ACCEPT_NEEDS_REASON)
    if accepted_until is None and not no_end_date:
        raise rules.CaseRuleError(ACCEPT_NEEDS_DATE)
    return words[:2000]


async def _accept_risk(
    db: AsyncSession,
    case: Any,
    item: Any,
    *,
    by: str,
    reason: str,
    accepted_until: datetime | None,
    now: datetime,
    events: PendingEvents | None = None,
    own_words: bool = False,
    offer: Mapping[str, Any] | None = None,
) -> None:
    """Move *case* to ``accepted_risk`` as the person who answered *item* (#5174); *item* ends done.

    *item* is ``None`` when the boot repair applies an accept answered before #5445: the case
    moves, the decision item is left as it is.

    The same write as the case page's Accept risk: ``ctem_cases_store.update_case`` as a
    person, the case's owner kept (the answering person when it has none), the reason and
    the review date stored, one state event on the history, the case's other work cancelled
    by the close. Raises :class:`CaseRuleError` when the rules refuse it (a date past the
    horizon or not in the future); the caller then writes nothing. The case events the write
    queues (an owner set, the side findings' outcomes) go on *events*, which the caller publishes
    after its commit, as the case PATCH route does. No *accepted_until*: the person said there is no end date.
    *own_words*: *reason* is what the person typed, not the text the card proposed. *offer*: what the card of an answer
    applied with no *item* said accepting covers; with one, its own payload says it (#7282).
    """
    from app.models.ctem_accepted_risk import VIA_CARD
    from app.services.ctem_accepted_risks import Acceptance, offered_in
    from app.services.ctem_cases_store import update_case

    person = _person_id(by)
    await update_case(
        db,
        case,
        actor=str(person),
        actor_kind="user",
        state="accepted_risk",
        # The case's owner kept (a team or a person, #5271); the answering person when it has none.
        owner_user_id=None if (case.owner_user_id or case.owner_group_id) else person,
        reason=reason,
        # The decision applied is named on the history (#6001): an agent never applies it a second time.
        evidence=(
            ANSWERED_ACCEPT_EVIDENCE.format(agent="the platform", person=person, item=item.id)
            if item is not None and getattr(item, "id", None)
            else None
        ),
        accepted_until=accepted_until,
        now=now,
        events=events,
        # The person's own answered accept: on a case already accepted it edits the reason and the date (#6001).
        acceptance_answered=True,
        accepted=Acceptance(
            by=person,
            at=now,
            via=VIA_CARD,
            item=getattr(item, "id", None),
            reason_source=_reason_source(reason, own_words),
            no_end_date=accepted_until is None,
            offer=offered_in(getattr(item, "payload", None)) if item is not None else offer,
        ),
    )
    if item is None:
        return
    # The answer is the decision: the item ends done, never cancelled with the case's other work.
    item.status = "done"
    item.completed_at = now
    item.needs_human = None
    item.result = ACCEPTED_RESULT.format(
        case_id=case.id,
        until=f"{accepted_until:%Y-%m-%d}" if accepted_until else "no end date",
        who=person,
        reason=reason[:300],
    )


async def answered_acceptance(
    db: AsyncSession, case: Any, decision_item_id: object, *, now: datetime, once: bool = True
) -> tuple[str, datetime | None, Acceptance]:
    """The reason and end date of a person's answered accept on *case*, and who accepted how (#6001, #6744).

    *decision_item_id* names a decision of this case (its key names what it decides and the case,
    :func:`case_decision_key`, #6506) that a person answered (its ``decisions`` row: answered,
    ``answered_by`` a user id, no component acting for them) with
    an accept (:func:`answer_accepts`: an accept option, or words that accept the risk), and that no state
    event of the case applied already. The reason is the person's own words, else the reason the card
    proposed (:func:`proposed_reason`), else :data:`ANSWERED_ACCEPT_REASON`, never the option's label nor its
    effect (#5939); the review date is the date the answer carries, else the option's, refused once it has passed
    (#7270); with neither, the default (:func:`_applied_acceptance`).
    Since #6279 a free-text answer is checked for provenance only: the agent that applies it read the person's
    words by meaning (a typo, a paraphrase, another language), the guard never re-reads their vocabulary. An
    answer by option keeps the option rule (:func:`option_accepts`).
    *once* false leaves the last check, applied already, to the caller: the accepted-risk ledger (#6744) corrects an
    entry from the decision that made it. Raises :class:`CaseRuleError` (:data:`NO_ANSWERED_ACCEPT`) naming what is
    missing. Reads only.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_cases as rules

    def refused(why: str) -> rules.CaseRuleError:
        return rules.CaseRuleError(NO_ANSWERED_ACCEPT.format(why=why))

    person, item, decision, gate, option, label, words = await person_answered_decision(
        db, case, decision_item_id, template=NO_ANSWERED_ACCEPT
    )
    item_id = item.id
    # #6279: a person's free-text answer is read by the agent that applies it, by meaning (typos, paraphrases,
    # other languages); the guard checks provenance only, never the vocabulary of the person's words.
    said: dict[str, Any] = dict((item.payload or {}).get("answer") or {})
    marker = f"decision {item_id}"
    applied = (
        (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id == case.id,
                    CtemCaseEvent.kind == "state",
                    CtemCaseEvent.to_value == "accepted_risk",
                )
            )
        )
        .scalars()
        .all()
    )
    if once and any(marker in str(getattr(e, "evidence", None) or "") for e in applied):
        raise refused(f"decision {item_id} is already applied on the case")
    ask, card_option = _card_option(await _decision_asks(db, [str(item.correlation_key)]), option, label)
    # An answer by option keeps the option rule: an option that is not an accept refuses.
    if option.strip() and not option_accepts(gate, option, label, ask=ask if card_option else None):
        raise refused(f"decision {item_id} was not answered with an accept")
    chosen = card_option or {"key": option, "label": label}
    proposed = proposed_reason(gate, ask, chosen)
    answered_at = rules.as_utc(decision.answered_at) or now
    try:
        reason, until, no_end_date = _applied_acceptance(
            gate, chosen, said, text=words, answered_at=answered_at, now=now, proposed=proposed
        )
    except rules.CaseRuleError as exc:
        raise refused(str(exc)) from exc
    text_ = " ".join((reason or "").split()) or ANSWERED_ACCEPT_REASON.format(gate=gate)
    from app.models.ctem_accepted_risk import VIA_AGENT
    from app.services.ctem_accepted_risks import Acceptance, offered_in

    accepted = Acceptance(
        by=person,
        at=answered_at,
        via=VIA_AGENT,
        item=item_id,
        reason_source=_reason_source(text_, bool((words or "").strip())),
        no_end_date=no_end_date,
        offer=offered_in(item.payload),
    )
    return text_[:2000], until, accepted


async def person_answered_decision(
    db: AsyncSession, case: Any, decision_item_id: object, *, template: str
) -> tuple[uuid.UUID, Any, Any, str, str, Any, str | None]:
    """``(person, item, decision, gate, option, label, words)`` of a decision of *case* a person answered (#6279).

    The provenance check every agent write that applies a person's answer shares: *decision_item_id* names any
    decision of this case (:func:`case_decision_key`, #6506), its ``decisions`` row is
    answered, ``answered_by`` a user id, no component answered on the person's behalf, and the answer carries an
    option or words. What the words mean is the reading agent's, never checked here. Raises
    :class:`CaseRuleError` with *template* (a ``{why}`` slot) naming what is missing. Reads only.
    """
    from app.models.decision import Decision
    from app.models.work_item import WorkItem
    from app.services import ctem_cases as rules

    def refused(why: str) -> rules.CaseRuleError:
        return rules.CaseRuleError(template.format(why=why))

    try:
        item_id = uuid.UUID(str(decision_item_id or "").strip())
    except (ValueError, TypeError):
        raise refused(
            "no decision_item_id given" if not decision_item_id else "decision_item_id is not an id"
        ) from None
    item = (await db.execute(select(WorkItem).where(WorkItem.id == item_id))).scalar_one_or_none()
    found = case_decision_key(getattr(item, "correlation_key", None)) if item is not None else None
    if item is None or found is None:
        raise refused(f"decision {item_id} is not a CTEM gate decision")
    gate, case_ref = found
    if case_ref != str(case.id):
        raise refused(f"decision {item_id} belongs to another case")
    decision = (
        (
            await db.execute(
                select(Decision)
                .where(Decision.source_type == "work_item", Decision.source_id == item_id)
                .order_by(Decision.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    said: dict[str, Any] = dict((item.payload or {}).get("answer") or {})
    person = _person_id(getattr(decision, "answered_by", None)) if decision is not None else None
    if decision is None or decision.status != _ANSWERED or person is None:
        raise refused(f"decision {item_id} was not answered by a person")
    if said.get("actor") or (decision.answer or {}).get("actor"):
        raise refused(f"decision {item_id} was answered by a component on a person's behalf")
    option = str(said.get("option") or (decision.answer or {}).get("option") or "")
    label = said.get("label") or (decision.answer or {}).get("label")
    words = str(said.get("text") or (decision.answer or {}).get("text") or "") or None
    if not option.strip() and not " ".join((words or "").split()):
        raise refused(f"decision {item_id} was answered with no option and no words")
    return person, item, decision, gate, option, label, words


async def answered_close(
    db: AsyncSession, case: Any, decision_item_id: object, *, not_relevant: bool = False
) -> tuple[str | None, bool, Any]:
    """``(person, in_words, item)`` of the decision of *case* an agent applies a close from (#6279, #6506).

    *person* is the id of the person who decided the close: in their own words (the agent read them by meaning),
    *in_words*, or by choosing the close option of the card (``ctem_cases.chooses_close``; on the
    ``ctem.close_without_retest`` card an approval is the close, ``approves_close``, #6601; for a *not_relevant*
    close, so is one on the ``ctem.scoping.not_relevant`` card, ``approves_not_relevant``, #6646). ``None`` when they
    chose another option on a card the platform reads by itself (:func:`accept_card_key`): the decision then
    supports nothing and the close stands on its own evidence, as before. On any other card, an option that is
    not the close refuses it, naming the option. Raises :class:`CaseRuleError` (:data:`NO_ANSWERED_CLOSE`). Reads only.
    """
    from app.services import ctem_cases as rules

    person, item, _decision, gate, option, label, _words = await person_answered_decision(
        db, case, decision_item_id, template=NO_ANSWERED_CLOSE
    )
    in_words = not option.strip()
    if not_relevant:
        from app.services.ctem_close_decision import reads_not_relevant

        chosen_close = reads_not_relevant(gate, option, label)
    else:
        approved = gate == rules.CLOSE_WITHOUT_RETEST_GATE and rules.approves_close(option, label)
        chosen_close = approved or rules.chooses_close(option, label)
    if in_words or chosen_close:
        return str(person), in_words, item
    if accept_card_key(item.correlation_key) is None:
        chosen = str(label or option).strip()
        raise rules.CaseRuleError(
            NO_ANSWERED_CLOSE.format(why=f'decision {item.id} was answered "{chosen}", which is not the close')
        )
    return None, False, item


async def apply_answer(
    db: AsyncSession,
    item: Any,
    *,
    option: str | None,
    by: str | None,
    now: datetime | None = None,
    label: str | None = None,
    reason: str | None = None,
    accepted_until: datetime | None = None,
    no_end_date: bool = False,
    from_card: bool = False,
    pending: PendingEvents | None = None,
    text: str | None = None,
    ask: Mapping[str, Any] | None = None,
) -> bool:
    """Write what an answer to *item* means on its case; ``True`` when anything was written.

    *item* is the gate decision being answered (its ``correlation_key`` names the
    gate and the case); *option* the option key chosen, *label* its label as the
    card showed it, *ask* that card, *by* who answered (a user id when known). An accept answer
    (:func:`accepts_on_gate`) pairs the wait and moves nothing (#5170), except a person's
    accept of an :data:`ACCEPT_GATES` decision (*from_card*: the web card, #5174, #5298, or, on
    :data:`ACCEPT_RISK_GATE`, any channel that records the answer as that person, #5445; on both gates
    since #5483, a free-text *text* that says it accepts included, :func:`answer_accepts`): with
    *reason* and *accepted_until* the case moves to ``accepted_risk`` and *item* ends
    done; without them :class:`CaseRuleError` is raised and the caller writes nothing.
    A free-text answer that applies nothing on a case in ``waiting_decision`` with no other open
    decision and no open evidence request a person answers moves it to ``analyzing`` (#5483): the "Gate
    answered" run reads the answer and sets the next step, and the case never waits on a decision nobody owes.
    An agent read or a fact no source reads is no decision owed (#5892, ``person_evidence_requests``), and an
    accept option on a gate outside :data:`ACCEPT_GATES` is handled as a free-text answer: it never sets
    ``accepted_risk`` and, with nothing else pending, hands the case back the same way (#5892).
    The caller commits; nothing is published here (the item's own
    transition carries the answer to the "Gate answered" run). The case events an accept
    queues go on *pending*; the caller publishes them after its commit (``publish_pending``).
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_case_status as case_status
    from app.services import ctem_cases as rules
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_gate_order import MOBILIZE, open_gate_item_keys, person_evidence_requests

    found = gate_key(getattr(item, "correlation_key", None))
    if found is None:
        return False
    gate, case_ref = found
    try:
        case_id = uuid.UUID(case_ref)
    except (ValueError, TypeError):
        return False
    # #6001: a person's accept is applied on any ctem. gate (mobilize included), never an agent's.
    accepting = from_card and answer_accepts(gate, option, label, text, ask=ask)
    # Refused before anything is read or written: the answer and the case stay as they are (#5174).
    dated = accepted_until is not None or no_end_date
    acceptance = (
        check_acceptance(by=by, reason=reason, accepted_until=accepted_until, no_end_date=no_end_date)
        if accepting
        else ""
    )
    case = (await db.execute(select(CtemCase).where(CtemCase.id == case_id).with_for_update())).scalar_one_or_none()
    if case is None or getattr(case, "demo", False):
        return False
    # #6001: a person's accept on a case already accepted edits its reason and review date (#5966).
    if case.state not in OPEN_STATES and not (accepting and case.state == "accepted_risk"):
        return False
    now = now or datetime.now(UTC)
    events = (
        (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind.in_(("gate", "evidence_request"))
                )
            )
        )
        .scalars()
        .all()
    )
    wrote = False
    item_id = str(getattr(item, "id", "") or "") or None
    # #5966: an accept a person applies is always on the gate's history, a card filed without a waited event
    # included, so the case's trace (and the #5939 reason repair) names who accepted and with which option.
    # #6055: each gate item of a key writes its own answer, named by its work item id.
    if unpaired_waited(events, gate, item_id) is not None or (accepting and dated):
        # The answer pairs the wait (#4655): waiting_on stops naming a gate nobody owes.
        try:
            case_loop.record_gate(
                db,
                case,
                key=gate,
                outcome="answered",
                by=by or "",
                option=option or "",
                actor=by or SYSTEM_ACTOR,
                now=now,
                work_item_id=item_id,
            )
            wrote = True
        except rules.CaseRuleError:
            logger.warning("CTEM gate answer: gate %s of case %s not recorded", gate, case.id)
    if accepting and dated:
        await _accept_risk(
            db,
            case,
            item,
            by=str(by),
            reason=acceptance,
            accepted_until=accepted_until,
            now=now,
            events=pending,
            own_words=bool(str(text or "").strip()),
        )
        return True
    free_text = not str(option or "").strip() and bool(str(text or "").strip())
    # #5892: an accept option on a gate that applies no accept (``ctem.mobilize``) starts nothing and is read
    # as the person's words: the run decides, the case never keeps waiting on the answered gate.
    accept_elsewhere = gate not in ACCEPT_GATES and accepts_risk(option, label)
    # #6637: a Mobilize card answered with a refusal, a hold or a wait starts no remediation, whatever its key.
    starts = approves_mobilize(option, label) if gate == MOBILIZE else starts_work(option, label)
    if case.state != "waiting_decision" or not (starts or free_text or accept_elsewhere):
        return wrote
    own_key = getattr(item, "correlation_key", None)
    others = {k for k in await open_gate_item_keys(db, str(case.id)) if k != own_key}
    if others:
        # Another decision of the case still waits on a person: the case keeps waiting on it.
        return wrote
    ordered = sorted(events, key=lambda e: _utc(getattr(e, "at", None)))
    if person_evidence_requests(ordered):
        # #5892: only a request a person answers holds the hand-back; an agent read or an unreadable fact does not.
        return wrote
    if free_text or accept_elsewhere:
        # #5483: the answer starts no work by code (#1675), but nothing is pending any more: the run decides.
        how = (
            "in free text"
            if free_text
            else f"with the accept option {option} (not recorded as a person's own accept, nothing accepted)"
        )
        moved_back = case_status.move(
            case,
            "analyzing",
            now,
            actor=by or SYSTEM_ACTOR,
            # #6279: the words are the agent's to read, by meaning: no keyword miss is a refusal. The case waits on
            # no person any more (#5483), so it is handed to the run, which applies the decision it reads.
            reason=(
                f"gate {gate} answered {how}: the Gate answered run reads the words by meaning and applies the "
                "decision they give"
            ),
        )
        if moved_back is not None:
            db.add(moved_back)
            wrote = True
        return wrote
    if gate in case_status.GATE_NEXT and case_status.GATE_NEXT[gate] is None:
        # A gate whose next step is none starts no work (#5445): the wait is paired, the run decides.
        return wrote
    target = case_status.GATE_NEXT.get(gate) or "analyzing"
    moved = case_status.move(
        case,
        target,
        now,
        actor=by or SYSTEM_ACTOR,
        reason=f"gate {gate} answered {option}: the work it starts runs",
    )
    if moved is not None:
        db.add(moved)
        wrote = True
    return wrote


async def repair(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """Pair the ``waited`` gate events whose decision was answered (#4655), and every wait of a closed case (#4677).

    For each case, each gate whose newest event is ``waited``: when no item of
    that gate's keys is still open and the newest decision of those keys was
    answered, an ``answered`` gate event is written at the answer's time, with who
    answered and the option. A closed case waits on nobody (#4677): a wait the
    above leaves unpaired gets the answer its close would write today
    (:func:`pair_waits_on_close`), at the close (``state_since``). The case status
    is left as it is (``answered`` moves nothing, ``ctem_case_status.after_gate``).
    The ``answered`` events a close wrote before #4777 (by the platform, option
    :data:`CLOSED_WITH_CASE`) are rewritten :data:`WITHDRAWN`: nobody answered them.
    On an open case (#4879), a wait whose decision items are all ended, the newest
    one ``cancelled``, gets the :data:`WITHDRAWN` end :func:`pair_withdrawn` writes
    today (evidence :data:`DECISION_WITHDRAWN`), at the cancel: a decision cancelled
    before #4777 shipped no longer leaves ``waiting_on`` naming it.
    On an open case (#5445), a :data:`ACCEPT_RISK_GATE` answered by a person with an accept option
    (:func:`accepts_on_gate`) and no close after it is applied as that person: the case moves to
    ``accepted_risk`` (:func:`_apply_missed_accept`), as the answer does today.
    On an open case in ``waiting_decision`` whose gates are all answered, with no open decision and no
    open evidence request a person answers (#5892: an agent read or an unreadable fact holds nothing), the
    case moves to ``analyzing`` (#5514, :func:`_hand_back_answered`), the rule :func:`apply_answer` applies
    to a new free-text answer: the page never waits on nothing.
    The caller commits. Idempotent.
    """
    from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    paired = 0
    closed_paired = 0
    relabelled = 0
    withdrawn = 0
    accepted = 0
    handed_back = 0
    reasons_corrected = 0
    cases_seen = 0
    # #5966: an accepted case is read even when no gate of it ever waited (an accept card filed with no waited
    # event), so its reason can be corrected (:func:`_correct_accepted_reason`). One read, ids deduplicated.
    case_ids = list(
        dict.fromkeys(
            row
            for row in (
                await db.execute(
                    select(CtemCaseEvent.case_id)
                    .where(CtemCaseEvent.kind == "gate", CtemCaseEvent.to_value == "waited")
                    .union(select(CtemCase.id).where(CtemCase.state == "accepted_risk"))
                )
            )
            .scalars()
            .all()
        )
    )
    for start in range(0, len(case_ids), CASE_READ_BATCH):
        chunk = case_ids[start : start + CASE_READ_BATCH]
        cases = {c.id: c for c in (await db.execute(select(CtemCase).where(CtemCase.id.in_(chunk)))).scalars()}
        rows = (
            (
                await db.execute(
                    select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(chunk), CtemCaseEvent.kind == "gate")
                )
            )
            .scalars()
            .all()
        )
        by_case: dict[uuid.UUID, list[Any]] = {}
        for row in rows:
            by_case.setdefault(row.case_id, []).append(row)
        for cid in chunk:
            case = cases.get(cid)
            events = by_case.get(cid, [])
            if case is None or getattr(case, "demo", False):
                continue
            if not events and case.state != "accepted_risk":
                # #5966: only an accepted case is read without gate events, for its reason alone.
                continue
            cases_seen += 1
            for event in events:
                if _closed_as_answered(event):
                    # Written answered by a close before #4777: nobody answered, the wait ended.
                    event.to_value = WITHDRAWN
                    relabelled += 1
            closed = case.state in CLOSED_STATES
            answered_now: set[str] = set()
            for waited in unpaired_gates(events):
                if await _pair_with_answer(db, case, waited, now=now):
                    paired += 1
                    answered_now.add(str(waited.from_value))
                elif closed:
                    # A closed case waits on nobody (#4677): the answer its close writes today, at the close.
                    db.add(_closing_answer(case, waited, rules.as_utc(case.state_since) or now))
                    closed_paired += 1
                elif await _end_withdrawn(db, case, waited, now=now):
                    # #4879: a decision cancelled before #4777 shipped left its wait open on an open case.
                    withdrawn += 1
            if closed:
                if await _correct_accepted_reason(db, case, events, now=now):
                    # #5939: an accept recorded the option's effect or label as the reason.
                    reasons_corrected += 1
                continue
            if await _apply_missed_accept(db, case, events, now=now):
                accepted += 1
            elif await _hand_back_answered(db, case, events, answered_now, now=now):
                handed_back += 1
    return {
        "cases_read": cases_seen,
        "waits_paired": paired,
        "closed_waits_paired": closed_paired,
        "closing_answers_relabelled": relabelled,
        "withdrawn_waits_ended": withdrawn,
        "missed_accepts_applied": accepted,
        "answered_cases_handed_back": handed_back,
        "accepted_reasons_corrected": reasons_corrected,
    }


async def _hand_back_answered(
    db: AsyncSession, case: Any, gate_events: list[Any], answered_now: set[str], *, now: datetime
) -> bool:
    """#5514: move a case in ``waiting_decision`` that waits on nothing to ``analyzing``; ``True`` when written.

    Only when the newest event of every gate of the case is ``answered`` (or was paired with its
    answer in this pass, *answered_now*), no decision of the case is open and no evidence request a
    person answers is open (#5892: an agent read or a fact no source reads is no decision owed): the
    rule :func:`apply_answer` applies to a new free-text answer (#5483). A wait withdrawn or still open,
    an open decision or an open person evidence request leaves the case as it is.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_case_status as case_status
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_gate_order import open_gate_item_keys, person_evidence_requests

    if case.state != "waiting_decision":
        return False
    by_gate: dict[str, list[Any]] = {}
    for event in gate_events:
        gate = getattr(event, "from_value", None)
        if getattr(event, "kind", None) == "gate" and gate:
            by_gate.setdefault(str(gate), []).append(event)
    if not by_gate:
        return False
    for gate, rows in by_gate.items():
        newest = max(rows, key=lambda e: _utc(getattr(e, "at", None)))
        if gate not in answered_now and getattr(newest, "to_value", None) != _ANSWERED:
            return False
    if await open_gate_item_keys(db, str(case.id)):
        return False
    requests = (
        (
            await db.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "evidence_request")
            )
        )
        .scalars()
        .all()
    )
    if person_evidence_requests(sorted(requests, key=lambda e: _utc(getattr(e, "at", None)))):
        return False
    moved = case_status.move(
        case,
        "analyzing",
        now,
        actor=SYSTEM_ACTOR,
        reason="every gate answered and nothing pending: the Gate answered run reads the answers and sets the next step",
    )
    if moved is None:
        return False
    db.add(moved)
    return True


async def hand_back_after_evidence(db: AsyncSession, case: Any, events: list[Any], *, now: datetime) -> bool:
    """#5892: re-evaluate a case in ``waiting_decision`` once an evidence request of it is answered; ``True`` when moved.

    *events* are the case's whole history, the answer just recorded included. A case parked by a gate whose
    answer is already recorded is not "parked on evidence" (``ctem_case_status.parked_on_evidence``), so the
    evidence move leaves it: here, every gate answered, no open decision and no open person evidence request
    hand it back to ``analyzing`` (:func:`_hand_back_answered`), whatever the reason of the park. The caller
    commits; any other state, a wait still open or a pending person request moves nothing.
    """
    if case.state != "waiting_decision" or getattr(case, "demo", False):
        return False
    gate_events = [e for e in events if getattr(e, "kind", None) == "gate"]
    return await _hand_back_answered(db, case, gate_events, set(), now=now)


def _closed_as_answered(event: Any) -> bool:
    """Whether *event* is the ``answered`` gate event a close wrote before #4777. Pure."""
    return (
        getattr(event, "kind", None) == "gate"
        and getattr(event, "to_value", None) == _ANSWERED
        and getattr(event, "evidence", None) == CLOSED_WITH_CASE
        and getattr(event, "reason", None) == _CLOSED_BY
    )


async def _pair_with_answer(db: AsyncSession, case: Any, waited: Any, *, now: datetime) -> bool:
    """Write the ``answered`` event of *waited* from its answered decision (#4655); ``True`` when written."""
    from app.models.decision import Decision
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_cases as rules
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_gate_order import waited_item_keys

    gate = waited.from_value
    keys = waited_item_keys(gate, str(case.id))
    if not keys:
        return False
    items = (await db.execute(select(WorkItem.id, WorkItem.status).where(WorkItem.correlation_key.in_(keys)))).all()
    if not items or any(status not in WORK_ITEM_TERMINAL_STATUSES for _, status in items):
        return False
    decision = (
        (
            await db.execute(
                select(Decision)
                .where(Decision.source_type == "work_item", Decision.source_id.in_([i for i, _ in items]))
                .order_by(Decision.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if decision is None or decision.status != _ANSWERED:
        return False
    answered_at = rules.as_utc(decision.answered_at) or now
    if answered_at < _utc(waited.at):
        return False
    by = str(decision.answered_by) if decision.answered_by else ""
    try:
        case_loop.record_gate(
            db,
            case,
            key=gate,
            outcome="answered",
            by=by,
            option=str((decision.answer or {}).get("option") or ""),
            actor=by or SYSTEM_ACTOR,
            now=answered_at,
            work_item_id=str(decision.source_id) if decision.source_id else None,
        )
    except rules.CaseRuleError:
        return False
    return True


async def _apply_missed_accept(db: AsyncSession, case: Any, gate_events: list[Any], *, now: datetime) -> bool:
    """#5445, #5483, #6001: accept the risk a person's answer on a ``ctem.`` gate asked for; ``True`` when written.

    Any gate since #6001 (``ctem.mobilize`` included; before, only the :data:`ACCEPT_GATES`): the accept is
    read with :func:`option_accepts` (the option's key and the label the person read, #6752) /
    :func:`text_accepts_on_gate`. The close the accept makes cancels the
    case's open work, a ``ctem:accept-risk:`` card asking the same person again included, with its result.

    Only on an open case (whatever status the old code left it in: an accept answered on the
    remediation decision before #5170 moved it to ``remediating``) whose newest ``answered`` event of
    those gates names a person (a user id) and accepts (:func:`answer_accepts`: an accept option, or on
    no option the free text the person typed, read on the decision item), not given by a component on
    the person's behalf (the stored answer's ``actor``, a delegated agent), with no move to a closed
    status since. The reason and the review date are what the answer gives today
    (:func:`_applied_acceptance`). Refused by the case rules, or on a date that has passed (#7270):
    nothing written.
    """
    from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCaseEvent
    from app.models.work_item import WorkItem
    from app.services import ctem_cases as rules
    from app.services.ctem_accepted_risks import offered_in
    from app.services.ctem_gate_order import waited_item_keys

    if case.state not in OPEN_STATES:
        return False
    answers = [
        e
        for e in gate_events
        if str(getattr(e, "from_value", None) or "").startswith("ctem.") and getattr(e, "to_value", None) == _ANSWERED
    ]
    if not answers:
        return False
    newest = max(answers, key=lambda e: _utc(getattr(e, "at", None)))
    gate = str(newest.from_value)
    person = _person_id(getattr(newest, "reason", None))
    option = str(getattr(newest, "evidence", None) or "")
    if person is None:
        return False
    answered_at = _utc(newest.at)
    states = (
        (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "state")))
        .scalars()
        .all()
    )
    if any(
        getattr(s, "to_value", None) in CLOSED_STATES and _utc(getattr(s, "at", None)) >= answered_at for s in states
    ):
        return False
    given: dict[str, Any] = {}
    offer: Mapping[str, Any] | None = None
    keys = waited_item_keys(gate, str(case.id))
    if keys:
        payloads = (
            (await db.execute(select(WorkItem.payload).where(WorkItem.correlation_key.in_(keys)))).scalars().all()
        )
        for payload in payloads:
            said = (payload or {}).get("answer") or {}
            if str(said.get("option") or "") == option and str(said.get("answered_at") or "") >= str(
                given.get("answered_at") or ""
            ):
                given, offer = said, offered_in(payload)
    text = str(given.get("text") or "") or None
    # The card's own option and proposed reason (#5939): never the option's effect nor its label as the reason.
    ask, card_option = _card_option(await _decision_asks(db, keys), option, given.get("label"))
    # #6752: the option is read with the label the person saw, on every gate, as at the answer: the key alone
    # ("B") does not say that they closed the case.
    label = given.get("label") or (card_option or {}).get("label")
    if option and not option_accepts(gate, option, label, ask=ask if card_option else None):
        return False
    if not option and not text_accepts_on_gate(gate, text):
        # A free-text answer accepts only when the person's words say so (#5483, #6001).
        return False
    if given.get("actor"):
        # Answered by a component on the person's behalf (a delegated agent): never an acceptance.
        return False
    chosen = card_option or {"key": option, "label": label}
    proposed = proposed_reason(gate, ask, chosen)
    try:
        reason, until, _ = _applied_acceptance(
            gate, chosen, given, text=text, answered_at=answered_at, now=now, proposed=proposed
        )
        words = " ".join((reason or "").split()) or f"accepted at the {gate} gate ({option or 'free text'})"
        await _accept_risk(
            db,
            case,
            None,
            by=str(person),
            reason=words[:2000],
            accepted_until=until,
            now=now,
            own_words=bool(text),
            offer=offer,
        )
    except rules.CaseRuleError as exc:
        logger.warning("CTEM #5483 repair: accept of case %s not applied (%s)", case.id, exc)
        return False
    return True


async def _decision_asks(db: AsyncSession, keys: Iterable[str] | None) -> list[dict[str, Any]]:
    """The asks of the decision items keyed *keys* (#5939, #5966): what each card showed the person.

    Read from the item's ``decisions`` row (``Decision.ask``, written when the gate opens and never
    cleared), newest first: ``answer_work_item`` clears ``WorkItem.ask`` at the answer, so the item's own
    ask is only the fallback of an item with no decision row (or an empty one).
    """
    from app.models.decision import Decision
    from app.models.work_item import WorkItem

    wanted = list(keys or ())
    if not wanted:
        return []
    rows = (
        await db.execute(
            select(Decision.ask, WorkItem.ask)
            .select_from(WorkItem)
            .outerjoin(Decision, and_(Decision.source_type == "work_item", Decision.source_id == WorkItem.id))
            .where(WorkItem.correlation_key.in_(wanted))
            .order_by(Decision.created_at.desc().nulls_last())
        )
    ).all()
    asks: list[dict[str, Any]] = []
    for decision_ask, item_ask in rows:
        ask = decision_ask if isinstance(decision_ask, dict) and decision_ask else item_ask
        if isinstance(ask, dict) and ask:
            asks.append(ask)
    return asks


def _card_option(
    asks: list[dict[str, Any]], option: str, label: object = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The ask that offered *option* and that option, else the first ask and ``None`` (#5939). Pure.

    With the *label* the person read, an option of the same key under another label is another card's (#6752).
    """
    wanted = (option or "").casefold()
    if wanted:
        for ask in asks:
            for offered in ask.get("options") or []:
                if not isinstance(offered, dict) or str(offered.get("key") or "").casefold() != wanted:
                    continue
                if not label or str(offered.get("label") or offered.get("key")) == str(label):
                    return ask, offered
    return (asks[0] if asks else None), None


async def _correct_accepted_reason(db: AsyncSession, case: Any, gate_events: list[Any], *, now: datetime) -> bool:
    """#5939: give back an accepted case the reason its accept card proposed; ``True`` when written.

    Before #5939 an accept answered on the :data:`ACCEPT_RISK_GATE` card with no typed text recorded the
    chosen option's effect (or label) as ``accepted_reason``: what the click does, not why the risk is
    accepted. Only on a case in ``accepted_risk`` whose newest answer of that gate names a person and an
    option, whose ``accepted_reason`` still equals that option's effect or label, and whose decision card
    proposes a reason (:func:`proposed_reason`): the reason is rewritten and a ``note`` event says so.
    Idempotent: once rewritten the reason no longer equals the effect or the label. The entry of the case in the
    accepted-risk ledger follows (#6840), unless its reason is another one by now.
    """
    from app.models.ctem_accepted_risk import REASON_CARD
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_accepted_risks as ledger
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_gate_order import waited_item_keys

    current = " ".join(str(getattr(case, "accepted_reason", None) or "").split())
    if case.state != "accepted_risk" or not current:
        return False
    answers = [
        e
        for e in gate_events
        if getattr(e, "from_value", None) == ACCEPT_RISK_GATE and getattr(e, "to_value", None) == _ANSWERED
    ]
    if answers:
        newest = max(answers, key=lambda e: _utc(getattr(e, "at", None)))
        option = str(getattr(newest, "evidence", None) or "")
        person = getattr(newest, "reason", None)
    else:
        # #5966: an accept card answered with no waited event left no answered gate event: the answered
        # decision of the accept gate names the option and the person instead.
        option, person = await _answered_accept_decision(db, str(case.id))
    if not option or _person_id(person) is None:
        return False
    ask, chosen = _card_option(await _decision_asks(db, waited_item_keys(ACCEPT_RISK_GATE, str(case.id))), option)
    if chosen is None:
        return False
    boilerplate = {" ".join(str(chosen.get(f) or "").split()) for f in ("effect", "label")} - {""}
    proposed = proposed_reason(ACCEPT_RISK_GATE, ask, chosen)
    if current not in boilerplate or not proposed or proposed == current:
        return False
    case.accepted_reason = proposed[:2000]
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=SYSTEM_ACTOR,
            kind="note",
            reason=REASON_CORRECTED_NOTE.format(reason=proposed[:1500]),
            at=now,
        )
    )
    entry = await ledger.entry_of_case(db, case.id)
    if entry is not None and " ".join(entry.reason.split()) == current:
        ledger.amend(db, entry, actor=SYSTEM_ACTOR, at=now, reason=case.accepted_reason, reason_source=REASON_CARD)
    return True


async def _answered_accept_decision(db: AsyncSession, case_id: str) -> tuple[str, str]:
    """#5966: the option and the person of the newest answered :data:`ACCEPT_RISK_GATE` decision of the case.

    Read from the ``decisions`` row of the gate's items (``Decision.answer`` option, ``Decision.answered_by``);
    ``("", "")`` when no decision of the gate was answered.
    """
    from app.models.decision import Decision
    from app.models.work_item import WorkItem
    from app.services.ctem_gate_order import waited_item_keys

    keys = list(waited_item_keys(ACCEPT_RISK_GATE, case_id) or ())
    if not keys:
        return "", ""
    rows = (
        await db.execute(
            select(Decision.answer, Decision.answered_by)
            .select_from(Decision)
            .join(WorkItem, and_(Decision.source_type == "work_item", Decision.source_id == WorkItem.id))
            .where(WorkItem.correlation_key.in_(keys), Decision.status == _ANSWERED)
            .order_by(Decision.answered_at.desc().nulls_last(), Decision.created_at.desc())
            .limit(1)
        )
    ).all()
    if not rows:
        return "", ""
    answer, by = rows[0]
    option = str((answer or {}).get("option") or "") if isinstance(answer, dict) else ""
    return option, str(by) if by else ""


async def _end_withdrawn(db: AsyncSession, case: Any, waited: Any, *, now: datetime) -> bool:
    """#4879: end *waited* :data:`WITHDRAWN` when its decision was cancelled; ``True`` when written.

    Only when the gate has keys of its own (``waited_item_keys``), at least one item
    carries them, none is still open, and the newest of them (by its end) is
    ``cancelled``: an answered decision is :func:`_pair_with_answer`'s, a gate
    asked again keeps waiting on its open item. Written at the cancel, never
    before the wait.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services import ctem_cases as rules
    from app.services.ctem_gate_order import waited_item_keys

    keys = waited_item_keys(waited.from_value, str(case.id))
    if not keys:
        return False
    items = (
        await db.execute(
            select(WorkItem.status, WorkItem.completed_at, WorkItem.updated_at).where(
                WorkItem.correlation_key.in_(keys)
            )
        )
    ).all()
    if not items or any(status not in WORK_ITEM_TERMINAL_STATUSES for status, _done, _upd in items):
        return False
    newest = max(items, key=lambda row: _utc(row[1] or row[2]))
    if newest[0] != "cancelled":
        return False
    ended_at = rules.as_utc(newest[1] or newest[2]) or now
    db.add(_closing_answer(case, waited, ended_at, evidence=DECISION_WITHDRAWN))
    return True


async def reread_unapplied_answers(
    db: AsyncSession, *, now: datetime | None = None, events: PendingEvents | None = None
) -> int:
    """#6279: ask the loop once to re-read each person's free-text answer nothing applied; how many asked.

    Before #6279 a person's free-text answer was read by a keyword matcher: a misspelt accept ("we acept the
    risk"), a paraphrase ("keep it as is, it is just a library") or another language was read as no accept and
    the agent's ``accepted_risk`` was refused. Each decision of a CTEM case (a gate of the catalog or an evidence
    request, :func:`accept_card_key`) answered within :data:`REREAD_WINDOW` by a person (a user id, no component on
    their behalf) in words with no option, the newest answer a person gave on that case, on a case still open and
    not closed since the answer, gets one ``loop_requested`` row naming the decision
    (:data:`REREAD_REASON`) and ``ctem_case.rescope_requested`` on *events*: the case's loop reads the words by
    meaning and applies them. Idempotent: a decision a ``loop_requested`` row already names is never asked again.
    The caller commits, then publishes *events*.
    """
    from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent
    from app.models.decision import Decision
    from app.models.work_item import WorkItem
    from app.services import ctem_case_loop as case_loop
    from app.services import ctem_cases as rules
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    now = now or datetime.now(UTC)
    rows = (
        await db.execute(
            select(Decision, WorkItem.correlation_key, WorkItem.payload)
            .join(WorkItem, and_(Decision.source_type == "work_item", Decision.source_id == WorkItem.id))
            .where(
                Decision.status == _ANSWERED,
                Decision.answered_at >= now - REREAD_WINDOW,
                WorkItem.correlation_key.like("ctem:%"),
            )
        )
    ).all()
    newest: dict[str, tuple[Any, str, str, datetime]] = {}
    for decision, key, payload in rows:
        found = accept_card_key(key)
        said = dict((payload or {}).get("answer") or {})
        stored = decision.answer if isinstance(decision.answer, dict) else {}
        option = str(said.get("option") or stored.get("option") or "").strip()
        words = " ".join(str(said.get("text") or stored.get("text") or "").split())
        if found is None or (not option and not words) or said.get("actor") or stored.get("actor"):
            continue
        if _person_id(getattr(decision, "answered_by", None)) is None:
            continue
        gate, case_ref = found
        at = rules.as_utc(decision.answered_at) or now
        if case_ref not in newest or at > newest[case_ref][3]:
            # The newest answer a person gave on the case decides: a later option answer supersedes the words.
            newest[case_ref] = (decision, gate if not option else "", str(decision.source_id), at)
    asked = 0
    for case_ref, (_decision, gate, item_id, at) in newest.items():
        if not gate:
            continue
        try:
            case = await db.get(CtemCase, uuid.UUID(case_ref))
        except ValueError:
            continue
        if case is None or getattr(case, "demo", False) or case.state not in OPEN_STATES:
            continue
        history = (
            (
                await db.execute(
                    select(CtemCaseEvent).where(
                        CtemCaseEvent.case_id == case.id,
                        CtemCaseEvent.kind.in_(("state", case_loop.LOOP_REQUESTED)),
                    )
                )
            )
            .scalars()
            .all()
        )
        marker = f"decision {item_id}"
        if any(
            getattr(e, "kind", None) == case_loop.LOOP_REQUESTED and marker in str(getattr(e, "reason", None) or "")
            for e in history
        ):
            continue
        if any(
            getattr(e, "kind", None) == "state"
            and getattr(e, "to_value", None) in CLOSED_STATES
            and _utc(getattr(e, "at", None)) >= at
            for e in history
        ):
            # Closed after the answer and reopened since: the answer was applied, a new fact reopened it.
            continue
        reason = REREAD_REASON.format(item=item_id, gate=gate, day=f"{at:%Y-%m-%d}")
        # Our own marker is the idempotency key: a recent loop request of another cause does not hold this one.
        if case_loop.request_loop(db, events, case, actor=SYSTEM_ACTOR, reason=reason, history=[], now=now):
            asked += 1
    return asked


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM gate answer repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM gate answer repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4655: run :func:`repair` once per repair version, at boot, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"cases_read": 0, "waits_paired": 0}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                from app.services import ctem_case_loop as case_loop

                pending = case_loop.PendingEvents()
                async with async_session() as db:
                    totals = await repair(db)
                    # #6279: a free-text answer read before by the keyword matcher and never applied is re-read once.
                    totals["free_text_answers_reread"] = await reread_unapplied_answers(db, events=pending)
                    await db.commit()
                await case_loop.publish_pending(pending)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4655 gate answer repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM gate answer repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "ACCEPT_GATES",
    "ACCEPT_RISK_GATE",
    "NO_ANSWERED_CLOSE",
    "REMEDIATION_GATE",
    "UPGRADE_REPAIR_VERSION",
    "accept_card_problem",
    "accept_date_words",
    "accepts_on_gate",
    "answer_accepts",
    "answered_acceptance",
    "answered_close",
    "apply_answer",
    "approves_mobilize",
    "case_decision_key",
    "check_acceptance",
    "gate_key",
    "hand_back_after_evidence",
    "option_acceptance",
    "option_accepts",
    "pair_withdrawn",
    "person_answered_decision",
    "proposed_reason",
    "repair",
    "reread_unapplied_answers",
    "run_upgrade_repair",
    "starts_work",
    "text_accepts_on_gate",
    "text_accepts_risk",
    "unpaired_waited",
]
