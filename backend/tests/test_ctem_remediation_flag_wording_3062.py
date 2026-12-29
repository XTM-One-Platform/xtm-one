"""The card states the irreversible flag as what it means, never as the bare word (#3062).

``services/ctem/decisions/remediation_decision.py``: the flag of #2947 means "not undone by
reopening the case". An archive an owner can lift on the target system carries it
on purpose, so the card must not say "irreversible" next to a label that says
"reversible by an org admin". Wording only: the flag, the classification of
``_check_declared_reach`` and the wait for a person are unchanged.
"""

from __future__ import annotations

import re

import pytest

from app.services.ctem.decisions import remediation_decision as rd
from app.services.decision_ask import MAX_EFFECT_CHARS

ARCHIVE = {
    "key": "archive",
    "label": "Archive the repository (read-only, reversible by an org admin)",
    "irreversible": True,
}
DELETE = {"key": "delete", "label": "Delete the repository", "irreversible": True}
TICKET = {"key": "ticket", "label": "Open a ticket to the repository owner"}

_BARE = re.compile(r"\birreversible\b", re.IGNORECASE)


@pytest.mark.parametrize("item", [ARCHIVE, DELETE], ids=["archive", "delete"])
def test_the_effect_states_the_flag_without_the_bare_word(item) -> None:
    (option,) = rd.parse_options([item])
    for figures in (False, True):
        effect = rd.option_effect(option, figures=figures)
        assert rd.NOT_UNDONE_BY_REOPENING in effect
        assert not _BARE.search(effect), effect


@pytest.mark.parametrize("item", [ARCHIVE, DELETE], ids=["archive", "delete"])
def test_the_option_still_waits_for_a_person_below_full_autonomous(item) -> None:
    options = [item, TICKET]
    decision = rd.decide(
        rd.parse_options(options),
        item["key"],
        gate_waits=False,
        gate_by="pin run",
        approval_threshold=1_000_000.0,
        level="low",
    )
    assert decision.waits and not decision.chosen
    assert "is irreversible" not in decision.case_reason
    assert "reopening the case does not undo it" in decision.case_reason


def test_the_reason_with_preconditions_drops_the_bare_word_too() -> None:
    options = [{**ARCHIVE, "preconditions": ["check no secrets are left"]}, TICKET]
    decision = rd.decide(
        rd.parse_options(options), "archive", gate_waits=False, gate_by="pin run", approval_threshold=None, level="low"
    )
    assert decision.waits
    assert not _BARE.search(decision.case_reason)
    assert "preconditions" in decision.case_reason


def test_the_card_of_the_stale_repository_case_does_not_contradict_its_label() -> None:
    options = rd.parse_options([ARCHIVE, DELETE, TICKET])
    ask = rd.decision_ask("Stale repository", options, "archive", figures=False, reason="the gate waits")
    for entry in ask["options"]:
        assert not _BARE.search(entry["effect"]), entry
        assert len(entry["effect"]) <= MAX_EFFECT_CHARS


def test_a_label_without_the_flag_is_still_refused() -> None:
    with pytest.raises(rd.DecisionInputError, match="does not declare irreversible"):
        rd.parse_options([{"key": "A", "label": "Archive the repository"}])
