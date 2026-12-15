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

"""#5531: the detection gap card context ends on a whole sentence, never joins around a dropped one."""

from __future__ import annotations

from app.services.builtin_tools.ctem_cases import (GAP_CONTEXT_CHARS,
                                                   GAP_ID_SENTENCE, gap_ask,
                                                   gap_ask_context)
from app.services.decision_ask import (CUT_MARK, FULL_CONTEXT_FIELD,
                                       normalize_ask)

TITLE = "Credential theft on the finance laptops"
RULE_SENTENCE = "Then add it on rule 1795175038574 (then no_response)."
REMEDIATION = (
    "Add the response action on the existing custom detection; the isolation action is too broad for these hosts. "
    "The quarantine action is not wanted either because it removes the evidence the analysts need. "
    f"{RULE_SENTENCE} "
    "The done option means adding the action available on the device page of the EDR console, under the response "
    "actions of the custom detection, and saving the detection so the next alert triggers it automatically. "
    "The accept option records the missing response as residual risk on the case and the desk does not re-test it. "
    "The declined option keeps the gap open on the case so the next validation run measures it again."
)
BASE = {
    "question": "Add a prevention or response action to the existing detection?",
    "options": [{"key": "done", "label": "Done", "effect": "The fix is made; the desk re-tests the gap."}],
    "recommendation": "done",
}


def test_the_remediation_is_long_enough_to_be_cut() -> None:
    assert len(REMEDIATION) > 600


def test_a_long_remediation_ends_on_a_whole_sentence_and_the_cut_mark() -> None:
    context = gap_ask_context(TITLE, REMEDIATION)
    assert len(context) <= GAP_CONTEXT_CHARS
    assert context.endswith(f" {CUT_MARK}")
    # The last text before the mark ends a sentence (the remediation's own or the id mark).
    assert context.removesuffix(f" {CUT_MARK}").endswith((".", ".)"))
    assert "1795175038574" not in context
    # Every sentence shown is a whole sentence of the remediation, or the id mark in its place.
    body = context.removeprefix(f"CTEM case {TITLE}: ").removesuffix(f" {CUT_MARK}")
    assert body.startswith("Add the response action on the existing custom detection;")
    for word in body.split():
        assert word in REMEDIATION or word in GAP_ID_SENTENCE


def test_a_dropped_sentence_is_marked_in_place_never_joined() -> None:
    full = gap_ask(TITLE, REMEDIATION, BASE)[FULL_CONTEXT_FIELD]
    before = "because it removes the evidence the analysts need."
    after = "The done option means adding the action"
    assert f"{before} {GAP_ID_SENTENCE} {after}" in full
    assert "1795175038574" not in full and "The ids are in the item description" not in full


def test_the_ask_keeps_the_whole_readable_remediation_as_full_context() -> None:
    ask = gap_ask(TITLE, REMEDIATION, BASE)
    assert ask["context"] == gap_ask_context(TITLE, REMEDIATION)
    full = ask[FULL_CONTEXT_FIELD]
    assert full.startswith(f"CTEM case {TITLE}: ") and full.endswith("measures it again.")
    assert len(full) > len(ask["context"])
    # The card validation keeps both: the card text and its "Full context".
    stored = normalize_ask(ask)
    assert stored is not None
    assert stored["context"] == ask["context"] and stored[FULL_CONTEXT_FIELD] == full


def test_a_short_remediation_without_id_is_unchanged_and_carries_no_full_context() -> None:
    remediation = "Deploy the drafted Sigma rule on the SIEM. Re-run the simulation after."
    ask = gap_ask(TITLE, remediation, BASE)
    assert ask["context"] == f"CTEM case {TITLE}: {remediation}"
    assert FULL_CONTEXT_FIELD not in ask


def test_a_rule_named_by_a_short_number_is_kept_on_the_card() -> None:
    remediation = "Add the response action on rule 752. Then re-test."
    assert gap_ask_context(TITLE, remediation) == f"CTEM case {TITLE}: {remediation}"


def test_a_remediation_of_ids_only_points_to_the_description() -> None:
    context = gap_ask_context(TITLE, "Seen in simulation 9f3c2a7be41d.")
    assert context == f"CTEM case {TITLE}: The remediation and its ids are in the item description."


def test_consecutive_id_sentences_give_one_mark() -> None:
    remediation = "Fix the rule. Seen in simulation 9f3c2a7be41d. Inject 1795175038574 failed. Then re-test."
    context = gap_ask_context(TITLE, remediation)
    assert context == f"CTEM case {TITLE}: Fix the rule. {GAP_ID_SENTENCE} Then re-test."


def test_a_single_sentence_past_the_room_is_cut_on_a_word_and_marked() -> None:
    remediation = " ".join(["deploy the response action on every host of the group"] * 12) + "."
    context = gap_ask_context(TITLE, remediation)
    assert len(context) <= GAP_CONTEXT_CHARS and context.endswith(CUT_MARK)
    assert context.removesuffix(CUT_MARK).split()[-1] in remediation.split()
