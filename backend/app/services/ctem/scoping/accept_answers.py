# SPDX-License-Identifier: Apache-2.0

"""Whether an answer accepts a risk."""

from __future__ import annotations

import re
import uuid

#: The reason an accept recorded with no words of the person and no reason on the card carries (#6001): never
#: the option's label nor its effect (#5939).
ANSWERED_ACCEPT_REASON = "Risk accepted by the person's answer to the {gate} decision (no reason given)"


def says_no_reason(reason: object) -> bool:
    """Whether *reason* is the platform's own sentence for an accept given with none (pure)."""
    before, after = ANSWERED_ACCEPT_REASON.split("{gate}")
    text = str(reason or "").strip()
    return text.startswith(before) and text.endswith(after)


_ANSWERED_ACCEPT = re.compile(r"set by (.+) on behalf of \S+, decision ([0-9a-f-]{36})")


def accepted_evidence(evidence: object) -> tuple[bool, uuid.UUID] | None:
    """Whether the platform applied the accept :data:`ANSWERED_ACCEPT_EVIDENCE` records, and its decision (pure)."""
    found = _ANSWERED_ACCEPT.search(str(evidence or ""))
    item = person_id(found.group(2)) if found else None
    return (found.group(1) == "the platform", item) if found and item else None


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


def person_id(by: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(by))
    except (ValueError, TypeError):
        return None
