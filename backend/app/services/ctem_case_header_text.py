# SPDX-License-Identifier: Apache-2.0
"""The texts a CTEM case header draws, clean (#5284, Sam 13 Dec 2026).

The header of a case draws texts the loop's agents write: the product label, the threat package's
name, the open agent read (``evidence_request`` reason) and the step of the armed loop reminder
(``next_check.action``). Sam: "It's bad having IDs and plain text not correctly formatted in the
header". Every such text goes through :func:`clean_header_text` where it is served, and the CTEM
orchestrator rewrites the stored ones with ``rewrite_ctem_case_header_texts`` (no data migration).

The rules are the frontend guard's (``frontend/src/pages/xtm-one/ctem/case-header-text.ts``):
no UUID, no 8+ hex id, no "(case <id>)", no "CTEM <hex>:" or "CTEM threat package - " lead; an
internal step of the loop (a snake_case tool name, "collect the task result") is no text at all.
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
_SNAKE = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")
_INTERNAL_STEPS = (
    re.compile(r"^collect the task results?\b", re.IGNORECASE),
    re.compile(r"^record (?:it|the result)\b", re.IGNORECASE),
    re.compile(r"^re-?arm\b", re.IGNORECASE),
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


def is_internal_step(value: str) -> bool:
    """True when *value* is a step of the loop itself (a tool name, "collect the task result"): never drawn."""
    text = value.strip()
    return not text or bool(_SNAKE.search(text)) or any(step.match(text) for step in _INTERNAL_STEPS)


def header_text(value: object) -> str | None:
    """The text a header may draw: cleaned, ``None`` for nothing or an internal step."""
    text = clean_header_text(value)
    if not text or is_internal_step(text):
        return None
    return text


def needs_rewrite(value: object) -> bool:
    """True when the stored *value* is not what the header draws (an id, a lead, an internal step)."""
    raw = " ".join(str(value or "").split())
    if not raw:
        return False
    return header_text(raw) != raw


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
