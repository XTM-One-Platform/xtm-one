# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: what a person's answer to a gate decision writes on its case (#4655).

A gate that waits writes a ``waited`` gate event and parks the case in
``waiting_decision`` (``case_status.after_gate``). Before #4655 nothing but
the "Gate answered" run wrote the matching ``answered`` event, and nothing moved
the case: while that run worked (a validation check takes minutes) or when it
never wrote the event, the case read "waiting on a person" for a gate nobody owed
(``case_audit.open_wait``, served as ``waiting_on``) with ``pending_decisions``
empty.

The answer bookkeeping now does both, in the transaction that closes the item:

- :func:`apply_answer` writes the ``answered`` gate event when the newest event of
  that gate is an unpaired ``waited`` (``threat_package.record_gate``), so
  ``waiting_on`` stops naming it;
- an answer that starts work (any option but a decline, a close, a park or an
  accept, see :func:`~app.services.ctem.cases.gate_answers.starts_work`; on ``ctem.mobilize``, :func:`approves_mobilize`)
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
  (:func:`~app.services.ctem.scoping.accept_answers.text_accepts_risk`) is the accept on both gates; a free-text answer that applies
  nothing hands a case nothing else waits on back to ``analyzing``, for the run to decide.

A closed case waits on nobody (#4677): :func:`~app.services.ctem.cases.gate_answers.pair_waits_on_close` ends every
unpaired ``waited`` gate of a case at its close, as the platform, option
:data:`~app.services.ctem.cases.gate_answers.CLOSED_WITH_CASE`, so the history tells the story the read model serves.

A wait that ended without an answer is never written ``answered`` (#4777): the
close writes :data:`~app.services.ctem.cases.gate_answers.WITHDRAWN` (``cancelled``), and so does :func:`pair_withdrawn`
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

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import (
    case_status,
    cases_store,
    close_answers,
    decision_group_cards,
    evidence_requests,
    gate_answers,
    gate_pairs,
    merged_gates,
    open_gates,
    threat_package,
)
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import clock, system_actor
from app.services.ctem.core.card_leads import ACCEPT_COVERS_LEAD
from app.services.ctem.decisions import gate_order
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import accept_answers, case_history

if TYPE_CHECKING:
    from app.services.ctem.risks.accepted_risks import Acceptance
    from app.services.ctem.scoping.pending_events import PendingEvents

logger = logging.getLogger(__name__)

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
#: The history evidence of an accept (#6001) or a close (#6506, #6601) applied from a person's answered decision.
ANSWERED_ACCEPT_EVIDENCE = "set by {agent} on behalf of {person}, decision {item}"


def _reason_source(reason: object, own_words: bool) -> str:
    from app.models.ctem_accepted_risk import REASON_CARD, REASON_NONE, REASON_PERSON

    if own_words:
        return REASON_PERSON
    return REASON_NONE if accept_answers.says_no_reason(reason) else REASON_CARD


#: The refusal of an agent's ``accepted_risk`` with no person's answered accept to apply (#6001). It opens on
#: ``cases.ONLY_A_PERSON_ACCEPTS``: the rule is unchanged, the decision it may apply is named.
NO_ANSWERED_ACCEPT = (
    "only a person accepts risk: an agent sets accepted_risk only from a decision of this case a person "
    "answered with an accept, passed as decision_item_id ({why})"
)
#: A review horizon an accept option names in its key, label or effect: ``accept_90d``, "in 90 days" (#5298).
_REVIEW_DAYS = re.compile(r"\b(\d{1,3})\s*d(?:ays?)?\b")
#: A close that leaves the acceptance out (#6752): "Close without accepting the risk", "Close instead of accepting it".
_WITHOUT_ACCEPTING = re.compile(r"\b(?:without|instead of|rather than)\s+(?:(?:an?|any|the)\s+)?accept")
#: The separators inside a key or a compound word (``close_accepted_risk``); a dash between two clauses stays.
_WORD_JOINTS = re.compile(r"(?<=\w)[_-]+(?=\w)|_+")
#: The refusals of an accept answer missing what the case page's Accept risk dialog asks (#5174).
ACCEPT_NEEDS_REASON = "accepting the risk needs a reason"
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
#: The evidence of the end written when a gate's decision item is cancelled outside a close (#4777).
DECISION_WITHDRAWN = gate_answers.DECISION_WITHDRAWN


#: The decision cards outside the gate catalog the platform itself reads (#6169), by key prefix: the evidence
#: request a case files for a person (``ctem_gate_order``, ``ctem:evidence:<case>``). Never a provenance rule:
#: a person's answer is applied from any decision of the case (:func:`~app.services.ctem.cases.gate_answers.case_decision_key`, #6506).
ACCEPT_CARD_PREFIXES: dict[str, str] = {"ctem:evidence:": "ctem.evidence"}


def accept_card_key(correlation_key: object) -> tuple[str, str] | None:
    """``(gate, case id)`` of a decision card the platform reads by itself (#6169), else ``None``. Pure.

    A gate decision of the catalog (:func:`~app.services.ctem.cases.gate_answers.gate_key`), or an evidence request of :data:`ACCEPT_CARD_PREFIXES`.
    """
    found = gate_answers.gate_key(correlation_key)
    if found is not None:
        return found
    key = str(correlation_key or "")
    for prefix, gate in ACCEPT_CARD_PREFIXES.items():
        case_id = key[len(prefix) :].strip() if key.startswith(prefix) else ""
        if case_id and ":" not in case_id:
            return gate, case_id
    return None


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
        text = gate_answers.SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip()
        if text and (text.replace(" ", "_") in _RISK_ACCEPT_KEYS or text.startswith(gate_answers.ACCEPT_HEADS)):
            return True
    return False


def text_accepts_on_gate(gate: str, text: object) -> bool:
    """Whether a free-text answer on *gate* accepts the risk (#6001). Pure.

    :func:`~app.services.ctem.scoping.accept_answers.text_accepts_risk`, and on a gate outside :data:`ACCEPT_GATES` the words name the risk.
    """
    if not accept_answers.text_accepts_risk(text):
        return False
    return gate in ACCEPT_GATES or _RISK_WORD.search(str(text or "").casefold()) is not None


def _names_the_acceptance(option: object, label: object = None) -> bool:
    """Whether an option that closes the case closes it by accepting the risk (#6752). Pure.

    The *label* is what the person read; the key counts when the card gave none. The words are read as a
    typed answer is (:func:`~app.services.ctem.scoping.accept_answers.text_accepts_risk`): "Close the case and accept the risk" accepts, "Close as not
    relevant, no risk accepted" and "Close without accepting the risk" do not.
    """
    words = _WORD_JOINTS.sub(" ", str(label or "").strip() or str(option or ""))
    return _WITHOUT_ACCEPTING.search(words.casefold()) is None and accept_answers.text_accepts_risk(words)


def accepts_on_gate(gate: str, option: object, label: object = None, *, ask: Mapping[str, Any] | None = None) -> bool:
    """Whether an answer with *option* (its key, or its *label*) on *gate* accepts the risk (#5445, #6752). Pure.

    On the dedicated :data:`ACCEPT_RISK_GATE` the card says it as data: the option that carries
    ``accepted_until`` in *ask* is the accept, any other is not, whatever its words. A card none of whose
    options carries it was filed before #6752 (:func:`accept_card_problem` refuses one since): its words
    are read (:func:`_accepts_in_words`). On any other gate the option must say it (:func:`~app.services.ctem.cases.gate_answers.accepts_risk`).
    A free-text answer (no option) accepts nothing.
    """
    if gate != ACCEPT_RISK_GATE:
        return gate_answers.accepts_risk(option, label)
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
    words = [gate_answers.SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip() for value in (option, label)]
    return (
        words[0].replace(" ", "_") in _FILED_BEFORE_ACCEPTS
        or any(w.startswith("accept") for w in words)
        or _names_the_acceptance(option, label)
    )


def _refuses_or_closes(option: object, label: object = None) -> bool:
    """Whether an option of the accept-risk card declines, parks, refuses, or closes without accepting. Pure.

    A close is read as everywhere else (``cases.chooses_close``), unless it closes by accepting
    (:func:`_names_the_acceptance`: "Close as accepted risk").
    """
    key = str(option or "").strip().casefold()
    if (
        not key
        or key in gate_answers.STARTS_NOTHING
        or key in {k.casefold() for k in decision_group_cards.DECLINE_KEYS}
    ):
        return True
    if rules.closes_case(key) or rules.closes_on_word(key):
        return True
    if rules.chooses_close(key, label) and not _names_the_acceptance(key, label):
        return True
    for value in (key, label):
        text = gate_answers.SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip() + " "
        if text.strip() in gate_answers.STARTS_NOTHING or text.startswith(_REFUSAL_HEADS):
            return True
    return False


def accept_card_problem(correlation_key: object, ask: Mapping[str, Any] | None, *, now: datetime) -> str | None:
    """What is wrong with the end dates of a gate card's options, else ``None`` (#6752, #7270). Pure.

    An accept-risk card says which option accepts and until when. On every gate, a date is one to come, on an
    option that accepts the risk.
    """
    found = gate_answers.gate_key(correlation_key)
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
    return gate_answers.SEPARATORS.sub(" ", text).strip()


def _refuses_mobilize(text: str) -> bool:
    """Whether the words *text* of an option refuse, hold or put off what the Mobilize gate asks (#6637). Pure."""
    if text.replace(" ", "_") in gate_answers.STARTS_NOTHING | {
        k.casefold() for k in decision_group_cards.DECLINE_KEYS
    }:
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
    agent that read them applies them by naming the decision (``ticketing.apply_written_approval``).
    """
    key = str(option or "").strip()
    if not key or option_accepts(gate_order.MOBILIZE, option, label) or rules.closes_case(key):
        return False
    if rules.chooses_close(option, label):
        return False
    return not any(text and _refuses_mobilize(text) for text in (_option_words(option), _option_words(label)))


async def pair_withdrawn(db: AsyncSession, item: Any, *, now: datetime | None = None) -> bool:
    """End the wait of the gate whose decision *item* was just cancelled (#4777); ``True`` when written.

    *item* is a CTEM gate decision (its ``correlation_key`` names the gate and the
    case). When the newest event of that gate is an unpaired ``waited``, a
    :data:`~app.services.ctem.cases.gate_answers.WITHDRAWN` event is written at *now*, evidence :data:`DECISION_WITHDRAWN`,
    so the close never answers it later. Nothing is written when another item of the
    same gate is still open (a gate asked again keeps waiting on it) or on a demo
    case. The case status is left as it is. The caller commits.

    #7441: the card of a case merged away since ends its wait on the survivor (:func:`end_merged_wait`).
    """
    from app.models.ctem_case import CtemCase, CtemCaseEvent

    found = gate_answers.gate_key(getattr(item, "correlation_key", None))
    if found is None:
        return False
    gate, case_ref = found
    try:
        case_id = uuid.UUID(case_ref)
    except (ValueError, TypeError):
        return False
    case = (await db.execute(select(CtemCase).where(CtemCase.id == case_id))).scalar_one_or_none()
    if case is None:
        return await end_merged_wait(db, item, now=now)
    if getattr(case, "demo", False):
        return False
    own_key = getattr(item, "correlation_key", None)
    still_open = {k for k in await open_gates.open_gate_item_keys(db, str(case.id)) if k != own_key}
    # No key list: the wait may rest on any ``ctem:`` key of the case (``waited_item_keys``).
    rests_on = set(open_gates.waited_item_keys(gate, str(case.id)) or ())
    if still_open & rests_on if rests_on else still_open:
        return False
    events = (
        (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "gate")))
        .scalars()
        .all()
    )
    waited = gate_answers.unpaired_waited(events, gate, str(getattr(item, "id", "") or "") or None)
    if waited is None:
        return False
    at = now or datetime.now(UTC)
    if await _another_card_waits(db, events, gate, item):
        # #7441: the card of a merged case a run still holds waits on this gate too: only this item's wait ends.
        return merged_gates.end_card_waits(db, case, item, list(events), now=at, evidence=DECISION_WITHDRAWN)
    db.add(gate_answers.closing_answer(case, waited, at, evidence=DECISION_WITHDRAWN))
    return True


async def _another_card_waits(db: AsyncSession, events: Iterable[Any], gate: str, item: Any) -> bool:
    """Whether an open wait of *gate* names an open decision item other than *item*."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    named = {str(w.work_item_id) for w in gate_pairs.open_waits(events) if w.from_value == gate and w.work_item_id}
    ids = [found for value in named - {str(item.id)} if (found := _as_uuid(value)) is not None]
    if not ids:
        return False
    rows = await db.execute(
        select(WorkItem.id).where(WorkItem.id.in_(ids), WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES)).limit(1)
    )
    return rows.first() is not None


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def _survivor(db: AsyncSession, item: Any) -> tuple[Any, list[Any]] | None:
    """The open case that took the merged case *item* is keyed on, locked, and its history (#7441)."""
    from app.models.ctem_case import OPEN_STATES, CtemCase

    found = gate_answers.gate_key(getattr(item, "correlation_key", None))
    case_id = _as_uuid(found[1]) if found is not None else None
    merged = await cases_store.merged_into(db, case_id, organization_id=None) if case_id is not None else None
    if merged is None:
        return None
    query = select(CtemCase).where(CtemCase.id == merged.survivor_id).with_for_update()
    case = (await db.execute(query)).scalar_one_or_none()
    if case is None or case.demo or case.state not in OPEN_STATES:
        return None
    return case, (await case_history.events_of(db, [case.id])).get(case.id, [])


async def end_merged_wait(db: AsyncSession, item: Any, *, now: datetime | None = None) -> bool:
    """End, on the survivor, the wait of a merged case's card that ended without an answer (#7441); whether written.

    An agent's merge leaves a card a run holds to that run, and its wait open with it. The card just ended (*item*):
    the wait ends too, and a survivor left waiting on nothing is handed back to its loop. The caller commits.
    """
    found = await _survivor(db, item)
    if found is None:
        return False
    case, history = found
    at = now or datetime.now(UTC)
    if not merged_gates.end_card_waits(
        db, case, item, history, now=at, evidence=gate_answers.CASE_MERGED, named_only=True
    ):
        return False
    if await merged_gates.hand_back(db, case, history, now=at):
        merged_gates.ask_loop(db, case, history, now=at)
    return True


async def _answer_merged(db: AsyncSession, item: Any, *, option: str, by: str | None, now: datetime) -> bool:
    """Record on the survivor the answer to a merged case's card (#7441); whether written.

    It ends the wait of its own card alone: the survivor's own decision on the same gate stays open (``gate_pairs``).
    The answer is kept in the history, under the person's name, and the survivor's loop is asked to read it. It moves
    no state and accepts no risk by itself: the card was about the merged case, not all the survivor now holds.
    """
    found = await _survivor(db, item)
    if found is None:
        return False
    case, history = found
    gate, _case_ref = gate_answers.gate_key(item.correlation_key) or ("", "")
    item_id = str(item.id)
    if not any(w.from_value == gate and w.work_item_id == item_id for w in gate_pairs.open_waits(history)):
        return False
    row = gate_answers.answer_event(case, gate, by=by, option=option, at=now, work_item_id=item_id)
    db.add(row)
    history.append(row)
    await merged_gates.hand_back(db, case, history, now=now)
    merged_gates.ask_loop(db, case, history, now=now)
    return True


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
    named = (gate_answers.SEPARATORS.sub(" ", str(option.get(f) or "")).casefold() for f in ("key", "label", "effect"))
    found = next((m for v in named if (m := _REVIEW_DAYS.search(v))), None)
    days = int(found.group(1)) if found else rules.DEFAULT_MAX_ACCEPTANCE.days
    return (gate_answers.utc(now) + timedelta(days=days)).date()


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
    found = gate_answers.case_decision_key(correlation_key)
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
    if accepted_until is None and (stated := option_until(option)) is not None:
        if stated <= gate_answers.utc(now):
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
        else accept_answers.ANSWERED_ACCEPT_REASON.format(gate=gate)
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
    given: datetime | None = None
    try:
        given = clock.as_utc(datetime.fromisoformat(str(said.get("accepted_until") or "")))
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
    future date are checked by ``cases.check_transition`` on the move itself.
    """
    words = " ".join((reason or "").split())
    if accept_answers.person_id(by) is None:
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
) -> None:
    """Move *case* to ``accepted_risk`` as the person who answered *item* (#5174); *item* ends done.

    The same write as the case page's Accept risk: ``cases_store.update_case`` as a
    person, the case's owner kept (the answering person when it has none), the reason and
    the review date stored, one state event on the history, the case's other work cancelled
    by the close. Raises :class:`CaseRuleError` when the rules refuse it (a date past the
    horizon or not in the future); the caller then writes nothing. The case events the write
    queues (an owner set, the side findings' outcomes) go on *events*, which the caller publishes
    after its commit, as the case PATCH route does. No *accepted_until*: the person said there is no end date.
    *own_words*: *reason* is what the person typed, not the text the card proposed. What the card said
    accepting covers is in the payload of *item* (#7282).
    """
    from app.models.ctem_accepted_risk import VIA_CARD

    person = accept_answers.person_id(by)
    await cases_store.update_case(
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
        accepted=ledger.Acceptance(
            by=person,
            at=now,
            via=VIA_CARD,
            item=getattr(item, "id", None),
            reason_source=_reason_source(reason, own_words),
            no_end_date=accepted_until is None,
            offer=ledger.offered_in(getattr(item, "payload", None)),
        ),
    )
    if item is None or case.state != "accepted_risk":
        # #7465: accepted in part, the case is open on the rest: its owner's run reads the answer and decides that.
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
    :func:`~app.services.ctem.cases.gate_answers.case_decision_key`, #6506) that a person answered (its ``decisions`` row: answered,
    ``answered_by`` a user id, no component acting for them) with
    an accept (:func:`answer_accepts`: an accept option, or words that accept the risk), and that no state
    event of the case applied already. The reason is the person's own words, else the reason the card
    proposed (:func:`proposed_reason`), else :data:`~app.services.ctem.scoping.accept_answers.ANSWERED_ACCEPT_REASON`, never the option's label nor its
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

    def refused(why: str) -> rules.CaseRuleError:
        return rules.CaseRuleError(NO_ANSWERED_ACCEPT.format(why=why))

    person, item, decision, gate, option, label, words = await gate_answers.person_answered_decision(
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
    if once and await ledger.part_accepted_by(db, case.id, item_id):
        # #7465: what the card covered is accepted already; what it left out needs a decision of its own.
        raise refused(
            f"decision {item_id} is already applied: it accepted a part of the case, which stays open on the devices "
            "its history names. File the decision again: the new card covers them"
        )
    # An answer by option keeps the option rule: an option that is not an accept refuses.
    if option.strip() and not option_accepts(gate, option, label, ask=ask if card_option else None):
        raise refused(f"decision {item_id} was not answered with an accept")
    chosen = card_option or {"key": option, "label": label}
    proposed = proposed_reason(gate, ask, chosen)
    answered_at = clock.as_utc(decision.answered_at) or now
    try:
        reason, until, no_end_date = _applied_acceptance(
            gate, chosen, said, text=words, answered_at=answered_at, now=now, proposed=proposed
        )
    except rules.CaseRuleError as exc:
        raise refused(str(exc)) from exc
    text_ = " ".join((reason or "").split()) or accept_answers.ANSWERED_ACCEPT_REASON.format(gate=gate)
    from app.models.ctem_accepted_risk import VIA_AGENT

    accepted = ledger.Acceptance(
        by=person,
        at=answered_at,
        via=VIA_AGENT,
        item=item_id,
        reason_source=_reason_source(text_, bool((words or "").strip())),
        no_end_date=no_end_date,
        offer=ledger.offered_in(item.payload),
    )
    return text_[:2000], until, accepted


async def answered_close(
    db: AsyncSession, case: Any, decision_item_id: object, *, not_relevant: bool = False
) -> tuple[str | None, bool, Any]:
    """``(person, in_words, item)`` of the decision of *case* an agent applies a close from (#6279, #6506).

    *person* is the id of the person who decided the close: in their own words (the agent read them by meaning),
    *in_words*, or by choosing the close option of the card (``cases.chooses_close``; on the
    ``ctem.close_without_retest`` card an approval is the close, ``approves_close``, #6601; for a *not_relevant*
    close, so is one on the ``ctem.scoping.not_relevant`` card, ``approves_not_relevant``, #6646). ``None`` when they
    chose another option on a card the platform reads by itself (:func:`accept_card_key`): the decision then
    supports nothing and the close stands on its own evidence, as before. On any other card, an option that is
    not the close refuses it, naming the option. Raises :class:`CaseRuleError` (:data:`~app.services.ctem.cases.gate_answers.NO_ANSWERED_CLOSE`). Reads only.
    """
    person, item, _decision, gate, option, label, _words = await gate_answers.person_answered_decision(
        db, case, decision_item_id, template=gate_answers.NO_ANSWERED_CLOSE
    )
    in_words = not option.strip()
    if not_relevant:
        chosen_close = close_answers.reads_not_relevant(gate, option, label)
    else:
        approved = gate == rules.CLOSE_WITHOUT_RETEST_GATE and rules.approves_close(option, label)
        chosen_close = approved or rules.chooses_close(option, label)
    if in_words or chosen_close:
        return str(person), in_words, item
    if accept_card_key(item.correlation_key) is None:
        chosen = str(label or option).strip()
        raise rules.CaseRuleError(
            gate_answers.NO_ANSWERED_CLOSE.format(
                why=f'decision {item.id} was answered "{chosen}", which is not the close'
            )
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

    found = gate_answers.gate_key(getattr(item, "correlation_key", None))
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
    if case is None:
        return await _answer_merged(db, item, option=option or "", by=by, now=now or datetime.now(UTC))
    if getattr(case, "demo", False):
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
    wrote = in_part = False
    item_id = str(getattr(item, "id", "") or "") or None
    # #5966: an accept a person applies is always on the gate's history, a card filed without a waited event
    # included, so the case's trace (and the #5939 reason repair) names who accepted and with which option.
    # #6055: each gate item of a key writes its own answer, named by its work item id.
    if gate_answers.unpaired_waited(events, gate, item_id) is not None or (accepting and dated):
        # The answer pairs the wait (#4655): waiting_on stops naming a gate nobody owes.
        try:
            threat_package.record_gate(
                db,
                case,
                key=gate,
                outcome="answered",
                by=by or "",
                option=option or "",
                actor=by or system_actor.SYSTEM_ACTOR,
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
        if case.state == "accepted_risk":
            return True
        wrote = in_part = True
    free_text = not str(option or "").strip() and bool(str(text or "").strip())
    # #5892: an accept option on a gate that applies no accept (``ctem.mobilize``) starts nothing and is read
    # as the person's words: the run decides, the case never keeps waiting on the answered gate.
    accept_elsewhere = gate not in ACCEPT_GATES and gate_answers.accepts_risk(option, label)
    # #6637: a Mobilize card answered with a refusal, a hold or a wait starts no remediation, whatever its key.
    starts = (
        approves_mobilize(option, label) if gate == gate_order.MOBILIZE else gate_answers.starts_work(option, label)
    )
    if case.state != "waiting_decision" or not (starts or free_text or accept_elsewhere or in_part):
        return wrote
    own_key = getattr(item, "correlation_key", None)
    others = {k for k in await open_gates.open_gate_item_keys(db, str(case.id)) if k != own_key}
    if others:
        # Another decision of the case still waits on a person: the case keeps waiting on it.
        return wrote
    ordered = sorted(events, key=lambda e: gate_answers.utc(getattr(e, "at", None)))
    if evidence_requests.person_evidence_requests(ordered):
        # #5892: only a request a person answers holds the hand-back; an agent read or an unreadable fact does not.
        return wrote
    if in_part:
        # #7465: what the card covered is accepted; the devices it left out wait for a decision nobody filed yet.
        handed = case_status.move(
            case,
            "analyzing",
            now,
            actor=by or system_actor.SYSTEM_ACTOR,
            reason=f"gate {gate} answered with an accept that leaves proven devices out: they need a decision",
        )
        if handed is not None:
            db.add(handed)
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
            actor=by or system_actor.SYSTEM_ACTOR,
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
        actor=by or system_actor.SYSTEM_ACTOR,
        reason=f"gate {gate} answered {option}: the work it starts runs",
    )
    if moved is not None:
        db.add(moved)
        wrote = True
    return wrote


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
        newest = max(rows, key=lambda e: gate_answers.utc(getattr(e, "at", None)))
        if gate not in answered_now and getattr(newest, "to_value", None) != gate_answers.ANSWERED:
            return False
    if await open_gates.open_gate_item_keys(db, str(case.id)):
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
    if evidence_requests.person_evidence_requests(
        sorted(requests, key=lambda e: gate_answers.utc(getattr(e, "at", None)))
    ):
        return False
    moved = case_status.move(
        case,
        "analyzing",
        now,
        actor=system_actor.SYSTEM_ACTOR,
        reason="every gate answered and nothing pending: the Gate answered run reads the answers and sets the next step",
    )
    if moved is None:
        return False
    db.add(moved)
    return True


async def hand_back_after_evidence(db: AsyncSession, case: Any, events: list[Any], *, now: datetime) -> bool:
    """#5892: re-evaluate a case in ``waiting_decision`` once an evidence request of it is answered; ``True`` when moved.

    *events* are the case's whole history, the answer just recorded included. A case parked by a gate whose
    answer is already recorded is not "parked on evidence" (``case_status.parked_on_evidence``), so the
    evidence move leaves it: here, every gate answered, no open decision and no open person evidence request
    hand it back to ``analyzing`` (:func:`_hand_back_answered`), whatever the reason of the park. The caller
    commits; any other state, a wait still open or a pending person request moves nothing.
    """
    if case.state != "waiting_decision" or getattr(case, "demo", False):
        return False
    gate_events = [e for e in events if getattr(e, "kind", None) == "gate"]
    return await _hand_back_answered(db, case, gate_events, set(), now=now)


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


__all__ = [
    "ACCEPT_GATES",
    "ACCEPT_RISK_GATE",
    "REMEDIATION_GATE",
    "accept_card_problem",
    "accept_date_words",
    "accepts_on_gate",
    "answer_accepts",
    "answered_acceptance",
    "answered_close",
    "apply_answer",
    "approves_mobilize",
    "check_acceptance",
    "hand_back_after_evidence",
    "option_acceptance",
    "option_accepts",
    "pair_withdrawn",
    "proposed_reason",
    "text_accepts_on_gate",
]
