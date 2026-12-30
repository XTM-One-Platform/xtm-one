# SPDX-License-Identifier: Apache-2.0

"""The answer to the review of a threat package."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import gate_pairs

#: The review gate of the CTEM loop: its answer decides whether the package may be published (#1573).
REVIEW_GATE = "ctem.analyst_review"


#: Outcomes of the newest review gate of a case (:func:`review_outcome`).
REVIEW_APPROVED = "approved"


REVIEW_WAITING = "waiting"


REVIEW_REJECTED = "rejected"


REVIEW_REPLAN = "replan"


#: Answered with no option recorded: the answer cannot be read, the page rule alone decides.
REVIEW_UNREAD = "unread"


#: An answered option that approves the package, or refuses it, matched on the WHOLE answer:
#: ``record_gate`` stores free text as typed, so "Yes, but split the package first" or
#: "No problem, publish it" must stay a re-plan, never a leading-word match (#1576 review).
_APPROVE_OPTION = re.compile(
    r"^\s*(approve|approved|accept|accepted|validate|validated|publish)"
    r"(\s+(and\s+)?(request\s+(the\s+)?coverage|publish(\s+it)?|it|the\s+package))?\s*\.?\s*$",
    re.I,
)


_REJECT_OPTION = re.compile(
    r"^\s*(reject|rejected|refuse|refused|deny|denied|decline|declined)(\s+(it|the\s+package))?\s*\.?\s*$",
    re.I,
)


#: The analyst's mark in OpenCTI answers by approving (``ctem_analyst_mark``).
_MARK_ANSWER = re.compile(r"analyst'?s? mark", re.I)


def review_outcome(events: list[CtemCaseEvent]) -> str | None:
    """How the newest ``ctem.analyst_review`` gate of the case ended (#1573), ``None`` when none was written.

    ``approved``: passed automatically, answered by the analyst's mark, or
    answered with an approving option; ``rejected``: answered with a refusal;
    ``replan``: answered with free text or any other option; ``waiting``: the
    newest gate waits; ``unread``: answered with no option recorded.
    """
    newest = newest_review_gate(events)
    if newest is None:
        return None
    if newest.to_value == "passed_automatically":
        return REVIEW_APPROVED
    if newest.to_value != "answered":
        return REVIEW_WAITING
    option = (newest.evidence or "").strip()
    if _APPROVE_OPTION.fullmatch(option) or (not option and _MARK_ANSWER.search(newest.reason or "")):
        return REVIEW_APPROVED
    if _REJECT_OPTION.fullmatch(option) or rules.closes_case(option):
        return REVIEW_REJECTED
    return REVIEW_REPLAN if option else REVIEW_UNREAD


def newest_review_gate(events: list[CtemCaseEvent]) -> CtemCaseEvent | None:
    gates = [row for row in events if row.kind == "gate" and row.from_value == REVIEW_GATE and row.at is not None]
    # The ended review of a merged case says nothing of this one's (#7441), unless it is all there is.
    gates = gate_pairs.without_item_ends(gates) or gates
    return max(gates, key=lambda row: row.at) if gates else None


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
