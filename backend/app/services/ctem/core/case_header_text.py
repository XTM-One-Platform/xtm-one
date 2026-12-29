# SPDX-License-Identifier: Apache-2.0
"""The texts a CTEM case header draws, clean (#5284, Sam 13 Dec 2026).

The header of a case draws texts the loop's agents write: the product label, the threat package's
name, the open agent read (``evidence_request`` reason) and the step of the armed loop reminder
(``next_check.action``). Sam: "It's bad having IDs and plain text not correctly formatted in the
header". Every such text goes through :func:`clean_header_text` where it is served, and the CTEM
orchestrator rewrites the stored ones with ``rewrite_ctem_case_header_texts`` (no data migration).

The rules are the frontend guard's (``frontend/src/pages/xtm-one/ctem/case-header-text.ts``):
no UUID, no 8+ hex id, no "(case <id>)", no "CTEM <hex>:" or "CTEM threat package - " lead; a value
of the loop in words ("not exposed"); a sentence naming a tool or a field dropped whole, never cut
inside (#6700); an internal step of the loop ("collect the task result") is no text at all. Both
guards are held to one list of texts, ``frontend/tests_e2e/fixtures/case-header-texts.json``.
Pure: no I/O.
"""

from __future__ import annotations

import re

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_HEX_ID = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b", re.IGNORECASE)
_EMPTY_BRACKET = re.compile(r"\s*[(\[]\s*(?:case|id|ref)?\s*:?\s*[)\]]", re.IGNORECASE)
_INTERNAL_LEAD = re.compile(
    r"^\s*CTEM(?:\s+threat\s+package)?(?:\s+[0-9a-f]{6,})?\s*[:\-\u2013\u2014]\s*", re.IGNORECASE
)
#: A code word: a tool or field name (snake_case).
_SNAKE = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")
#: The snake_case VALUES of the loop, the one rule telling a value from a tool or a field (#6700): a verdict
#: or a state is written in words ("not exposed"); every other code word is a tool or a field. Same list as
#: the frontend guard; a test holds it against the case and signal models and the tool names.
VALUE_WORDS: tuple[str, ...] = (
    "accepted_risk",
    "case_opened",
    "closed_at_source",
    "closed_by_decision",
    "in_progress",
    "mitigated_watching",
    "not_affected",
    "not_exposed",
    "not_relevant",
    "to_validate",
    "waiting_decision",
)
_VALUE = re.compile(rf"`?\b({'|'.join(VALUE_WORDS)})\b`?", re.IGNORECASE)
_INTERNAL_STEPS = (
    re.compile(r"^collect the task results?\b", re.IGNORECASE),
    re.compile(r"^record (?:it|the result)\b", re.IGNORECASE),
    re.compile(r"^re-?arm\b", re.IGNORECASE),
)
#: The end of a sentence: its mark, then a capital letter (checked by the caller) or a step number.
_SENTENCE_END = re.compile(r"(?P<mark>[.!?][\"')\]]?)\s+(?=[\"'(\[]?(?P<letter>[^\W\d_])|\d{1,2}[.)]\s)")
_ABBREVIATIONS = frozenset({"e.g", "i.e", "vs", "etc", "approx", "no", "inc", "ltd", "corp", "cf"})
#: The words by which a sentence restricts another one (English, French, Spanish, German).
_RESTRICTS = re.compile(
    r"\b(?:unless|except|only|instead|but|however|not|no|never|cannot|don't|before|first|until|while"
    r"|sauf|jamais|pas|seulement|uniquement|mais|avant|tant|salvo|nunca|solo|pero|antes|hasta"
    r"|nicht|nie|nur|aber|bevor|erst|bis)\b",
    re.IGNORECASE,
)
_EDGE = " ,:;.-\u2013\u2014"

#: Longest header text a rewrite stores (the event and column limits are larger).
HEADER_TEXT_MAX = 200
#: The header texts a case carries, as the tools name them.
HEADER_FIELDS: tuple[str, ...] = ("product_label", "threat_package_name", "evidence_read", "next_check_action")


def clean_header_text(value: object) -> str:
    """*value* with every id and internal lead removed, whitespace collapsed; ``""`` when nothing is left."""
    text = str(value or "")
    text = _UUID.sub("", text)
    text = _HEX_ID.sub("", text)
    text = _EMPTY_BRACKET.sub("", text)
    text = _INTERNAL_LEAD.sub("", text)
    text = re.sub(r"\s+([,.:;])", r"\1", text)
    text = " ".join(text.split())
    return text.strip(_EDGE)


def sentence_ends(text: str) -> list[int]:
    """Where each sentence of *text* ends, the last one included. Pure.

    A sentence ends on ``.``, ``!`` or ``?`` before a capital letter or a step number. When unsure (an
    abbreviation, a lower-case follow-up) it goes on: a sentence too long is dropped whole, while a cut
    inside one can reverse what it says (#6700).
    """
    ends: list[int] = []
    start = 0
    for mark in _SENTENCE_END.finditer(text):
        if mark["letter"] and not mark["letter"].isupper():
            continue
        words = text[start : mark.start()].split()
        last = words[-1].lstrip("([\"'").lower() if words else ""
        if text[mark.start()] == "." and (last in _ABBREVIATIONS or (last.isdigit() and len(words) == 1)):
            continue
        ends.append(mark.end("mark"))
        start = mark.end()
    if text[start:].strip():
        ends.append(len(text))
    return ends


def _readable(text: str) -> str:
    """The sentences of *text* a person can read, up to the first one naming a tool or a field.

    That sentence goes whole, and so does what follows it: a later step may depend on its result ("Read the
    verdict with <tool>. Close the case."). When it restricts what precedes it ("Close the case. Not while
    <field> reads exposed."), nothing is left: a wrong instruction is worse than a missing one (#6700).
    """
    start = 0
    for end in sentence_ends(text):
        sentence = text[start:end]
        if _SNAKE.search(sentence):
            return "" if _RESTRICTS.search(sentence) else text[:start]
        start = end
    return text


def header_text(value: object) -> str | None:
    """The text a header may draw, ``None`` for nothing readable (the date is then drawn alone).

    Cleaned; a value of the loop (:data:`VALUE_WORDS`) written in words; a sentence naming a tool or a field
    dropped whole (:func:`_readable`), never cut inside; an internal step of the loop is no text at all.
    """
    text = clean_header_text(value)
    text = _VALUE.sub(lambda m: m.group(1).replace("_", " "), text)
    if any(step.match(text) for step in _INTERNAL_STEPS):
        return None
    return _readable(text).strip(_EDGE) or None


def needs_rewrite(value: object) -> bool:
    """True when the stored *value* is not what the header draws (an id, a lead, a code word, an internal step).

    A final period alone is no defect: a ``waiting_for`` is a sentence, the header only leaves its period out.
    """
    raw = " ".join(str(value or "").split())
    if not raw:
        return False
    return header_text(raw) != raw.rstrip(" .")


def rewrite_refusal(field: str, value: object) -> str | None:
    """Why a rewritten *value* of *field* is refused, else ``None``: it must already be clean header text."""
    text = " ".join(str(value or "").split())
    if not text:
        return f"{field}: an empty text is not a header text."
    if len(text) > HEADER_TEXT_MAX:
        return f"{field}: at most {HEADER_TEXT_MAX} characters (got {len(text)})."
    if header_text(text) != text:
        return f"{field}: no id, UUID, internal label or tool name in a header text; write it in plain words."
    return None
