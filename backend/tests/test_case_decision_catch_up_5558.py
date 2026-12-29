"""#5558: the whole draft of a folded card is kept on the decision, never cut at the note cap.

``folded_artefacts`` holds it and Full context names it; nothing is answered for the person.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.core import card_leads
from app.services.decision_ask import FULL_CONTEXT_FIELD

NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
LONG_RULE = "let Scope = DeviceProcessEvents | where " + " or ".join(f"FileName == 'tool{n}.exe'" for n in range(200))


def test_a_folded_card_keeps_its_whole_draft_on_the_decision() -> None:
    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={},
        description="brief",
        title="Production change",
        status="blocked",
        last_activity_at=None,
        ask={"question": "Deploy?", "context": "The case's rule change.", "options": []},
    )
    card_payload = {"technique": "T1046", "root_cause": "no_rule", "ctem_case_id": str(uuid.uuid4())}
    made = fold.note_folded_card(
        decision,
        key="openaev:detection-desk:gap:a:T1046:no_rule",
        payload=card_payload,
        title="Detection gap T1046",
        description=f"Drafted rule (kql):\n{LONG_RULE}",
        now=NOW,
    )
    assert made.note is not None and "whole text in this decision's payload folded_artefacts" in made.note
    [kept] = decision.payload[fold.FOLDED_ARTEFACTS_KEY]
    assert LONG_RULE in kept["text"] and kept["technique"] == "T1046" and kept["root_cause"] == "no_rule"
    assert card_leads.FOLDED_CONTEXT_LEAD + "1 folded card (T1046 no_rule)" in decision.ask["context"]
    assert "The case's rule change." in decision.ask["context"]
    # The rule is an artifact of the card (#5742): Full context names it in one line, never repeats it.
    assert LONG_RULE[:200] not in decision.ask[FULL_CONTEXT_FIELD]
    assert "shown as an artifact on this card" in decision.ask[FULL_CONTEXT_FIELD]
    # Folding the same key again adds nothing; a second card adds its own entry and one line.
    fold.note_folded_card(decision, key=kept["key"], payload=card_payload, title="x", description="y", now=NOW)
    assert len(decision.payload[fold.FOLDED_ARTEFACTS_KEY]) == 1
    fold.note_folded_card(
        decision,
        key="openaev:detection-desk:gap:a:T1102.001:no_response",
        payload={"technique": "T1102.001", "root_cause": "no_response"},
        title="t",
        description="Invoke-WebRequest x",
        now=NOW,
    )
    assert len(decision.payload[fold.FOLDED_ARTEFACTS_KEY]) == 2
    assert decision.ask["context"].count(card_leads.FOLDED_CONTEXT_LEAD) == 1
    assert "2 folded cards" in decision.ask["context"]


def test_a_full_context_over_its_cap_says_it_is_cut() -> None:
    from app.services.decision_ask import MAX_FULL_CONTEXT_CHARS

    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={},
        description="brief",
        title="Production change",
        status="blocked",
        last_activity_at=None,
        ask={"question": "Deploy?", "context": "The case's rule change.", "options": []},
    )
    for n in range(3):
        fold.note_folded_card(
            decision,
            key=f"openaev:detection-desk:gap:a:T10{n}:no_rule",
            payload={"technique": f"T10{n}", "root_cause": "no_rule"},
            title="t",
            # A briefing with no drafted rule block stays text under Full context, so the cap is reached.
            description=f"Briefing:\n{LONG_RULE}",
            now=NOW,
        )
    full = decision.ask[FULL_CONTEXT_FIELD]
    assert len(full) == MAX_FULL_CONTEXT_CHARS
    assert full.endswith(fold.FULL_CONTEXT_CUT_MARKER)
    assert full.count(fold.FULL_CONTEXT_CUT_MARKER) == 1
    # The whole drafts stay in the payload.
    assert all(LONG_RULE in entry["text"] for entry in decision.payload[fold.FOLDED_ARTEFACTS_KEY])
