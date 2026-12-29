# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#6099: a re-filed or unparked card keeps its own context readable and never offers a Done it cannot mean."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.services import work_item_case_decision_fold as fold
from app.services.ctem.cases.detection_gap_merge import UNDRAFTED_DONE_EFFECT, corrected_gap_ask
from app.services.ctem.core import card_leads
from app.services.ctem.validation import execution_failure_link as link
from app.services.decision_ask import FULL_CONTEXT_FIELD
from app.services.work_item_ask_backfill import card_unreadable

NOW = datetime(2026, 12, 17, 20, 0, tzinfo=UTC)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
GAP_LABEL = "Prevention for local account discovery (Defender rule 773 detects it)"
REMEDIATION = "No applicable response action exists: whoami.exe is a signed system binary. Accept the gap."
SENTENCE = "The test ran whoami on the laptop and the existing rule alerted, but nothing blocked it. "


def _long_context() -> str:
    """A plain context of about 780 characters, whole sentences."""
    text = ""
    while len(text) + len(SENTENCE) <= 780:
        text += SENTENCE
    return text.strip()


def _filed_ask(context: str) -> dict[str, Any]:
    return {
        "question": "Add a prevention or response action to the existing detection?",
        "context": context,
        "options": [
            {"key": "done", "label": "Done", "effect": f"Confirms {GAP_LABEL} is in place; the desk then re-tests."},
            {"key": "accept_unmet", "label": "Accept as residual risk", "effect": "Accept the missing prevention."},
            {"key": "declined", "label": "Declined", "effect": "The gap stays open on the case, recorded."},
        ],
        "recommendation": "done",
    }


def _refiled(context: str) -> dict[str, Any]:
    payload = {
        "techniques": ["T1033"],
        "control": GAP_LABEL,
        "remediation": REMEDIATION,
        "missing": ["prevention"],
    }
    entry = fold.folded_artefact(
        "gap:T1033",
        {**payload, "technique": "T1033", "root_cause": "no_response"},
        "Gap",
        "D",
        _filed_ask(context),
    )
    decision = SimpleNamespace(id=uuid.uuid4(), title="Remediation of the laptop case " * 6)
    ask = fold._refiled_ask(entry, decision, "answered [A] Apply")
    ask["_decision"] = str(decision.id)
    return ask


def test_a_refiled_card_with_a_long_context_has_no_id_and_ends_at_a_sentence() -> None:
    ask = _refiled(_long_context())
    decision_id = ask.pop("_decision")
    context = ask["context"]
    assert UUID.search(context) is None
    assert len(context) <= 800
    assert context.endswith(".")
    assert not card_unreadable(ask)
    # The provenance stays reachable: the full context names the source decision.
    assert decision_id in ask[FULL_CONTEXT_FIELD]


def test_a_refiled_card_with_a_short_context_keeps_an_id_free_lead() -> None:
    ask = _refiled("The existing rule alerted, nothing blocked.")
    decision_id = ask.pop("_decision")
    subject, line = ask["context"].splitlines()
    assert subject == "The existing rule alerted, nothing blocked."
    assert line.startswith("This drafted change (T1033 no_response) was folded into another decision")
    assert decision_id not in ask["context"] and decision_id in ask[FULL_CONTEXT_FIELD]
    assert not card_unreadable(ask)


def test_an_undrafted_no_response_refiled_card_offers_no_done() -> None:
    ask = _refiled(_long_context())
    ask.pop("_decision")
    assert [o["key"] for o in ask["options"]] == ["accept_unmet", "declined"]
    assert ask["recommendation"] == "accept_unmet"
    assert all("Confirms the fix is made" not in str(o.get("effect")) for o in ask["options"])


def test_done_kept_on_a_two_option_card_says_no_action_is_drafted() -> None:
    ask = {
        "question": "Q?",
        "context": "C.",
        "options": [
            {"key": "done", "label": "Done", "effect": "Confirms the fix is made; the desk then re-tests the gap."},
            {"key": "declined", "label": "Declined", "effect": "Stays open."},
        ],
        "recommendation": "done",
    }
    fixed = corrected_gap_ask(ask, {"control": None, "remediation": REMEDIATION}, "no_response")
    assert [o["key"] for o in fixed["options"]] == ["done", "declined"]
    assert fixed["options"][0]["effect"] == UNDRAFTED_DONE_EFFECT
    assert fixed["recommendation"] == "declined"


def _gate(context: str) -> SimpleNamespace:
    return SimpleNamespace(
        needs_human=None,
        status="blocked",
        blocked_on=["x"],
        blocked_reason="parked",
        ask={
            "question": "Re-run the validation?",
            "context": context,
            "options": [{"key": "A", "label": "Re-run", "effect": "Runs."}, {"key": "B", "label": "Skip"}],
            "recommendation": "A",
        },
        last_activity_at=None,
        description="brief",
    )


def test_the_unpark_path_keeps_the_card_readable_and_whole_sentences() -> None:
    fault = str(uuid.uuid4())
    gate = _gate(f"{_long_context()} {SENTENCE.strip()}")
    shown = "The execution fault was answered fixed: the re-run can run."
    link._restore(gate, f"The execution fault {fault} was answered fixed: the re-run can run.", NOW, shown)
    context = gate.ask["context"]
    assert context.splitlines()[1] == shown and len(context) <= 800 and context.endswith(".")
    assert UUID.search(context) is None
    # The context as it was stays whole under the full context.
    assert len(gate.ask["context"]) < len(gate.ask[FULL_CONTEXT_FIELD])
    assert set(_long_context().split()) <= set(gate.ask[FULL_CONTEXT_FIELD].split())
    assert fault in gate.description and not card_unreadable(gate.ask)


def test_the_sweep_restore_shows_no_id_on_the_card() -> None:
    gate = _gate("Short.")
    note = f"unblocked: {uuid.uuid4()} done"
    line = f"The execution fault this re-run waited on ended ({note}): the re-run is asked again."
    link._restore(gate, line, NOW, card_leads.RESTORED_CARD_LINE)
    assert gate.ask["context"] == f"Short.\n{card_leads.RESTORED_CARD_LINE}"
    assert note in gate.description and not card_unreadable(gate.ask)
