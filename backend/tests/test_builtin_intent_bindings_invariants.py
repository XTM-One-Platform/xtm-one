"""Regression tests for the :data:`BUILTIN_INTENT_BINDINGS` shape.

The bindings are read off each built-in agent's ``supported_intents``. The six
editing intents must be served by the assistant of every vertical that shows
them: a missing entry cuts one editing action from a chat surface in silence.
"""

from __future__ import annotations

import pytest

from app.agents.seed import _INTENT_DESCRIPTIONS, BUILTIN_INTENT_BINDINGS

_EDITING_INTENTS = (
    "global.make_it_shorter",
    "global.make_it_longer",
    "global.fix_spelling",
    "global.change_tone",
    "global.summarize",
    "global.explain",
)
_EDITING_ASSISTANTS = {("opencti-assistant", "cti"), ("openaev-assistant", "aev"), ("fimi-analyst", "fimi")}


class TestEditingIntentBindings:
    @pytest.mark.parametrize("intent_name", _EDITING_INTENTS)
    def test_editing_intent_present_for_all_verticals(self, intent_name):
        """Every editing intent is wired against every vertical assistant
        exactly once (CTI, AEV, FIMI today), under one description."""
        rows = [row for row in BUILTIN_INTENT_BINDINGS if row["intent_name"] == intent_name]
        assert {(row["agent_slug"], row["vertical"]) for row in rows} == _EDITING_ASSISTANTS
        assert {row["intent_description"] for row in rows} == {_INTENT_DESCRIPTIONS[intent_name]}

    def test_no_duplicate_intent_bindings(self):
        """The full builtin list must have no duplicate
        ``(intent_name, agent_slug, vertical)`` tuples — accidental
        duplication would inflate the seed transaction and confuse the
        stale-binding cleanup.
        """
        fingerprints = [(row["intent_name"], row["agent_slug"], row["vertical"]) for row in BUILTIN_INTENT_BINDINGS]
        assert len(fingerprints) == len(set(fingerprints)), (
            f"duplicates in BUILTIN_INTENT_BINDINGS: {[fp for fp in fingerprints if fingerprints.count(fp) > 1]}"
        )
