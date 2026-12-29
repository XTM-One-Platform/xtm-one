"""Folding a card into a decision keeps the visible context in whole sentences (#6517).

The platform line follows the subject of the decision's context (#6185); the agent's text after it was sliced at the cap,
mid-word and unmarked, and each further fold cut the already cut text again.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.services import work_item_case_decision_fold as fold
from app.services.ctem.core import card_leads
from app.services.decision_ask import CUT_MARK, FULL_CONTEXT_FIELD, MAX_CONTEXT_CHARS, normalize_ask

SENTENCES = [f"Sentence {n} explains one fact of the re-test to the person deciding." for n in range(1, 11)]
CONTEXT = " ".join(SENTENCES)


def _entry(key: str, technique: str = "T1574.001", text: str = "Block the DLL load.") -> dict[str, Any]:
    return {"key": key, "technique": technique, "root_cause": "no_response", "text": text}


def _decision(context: str = CONTEXT, **ask: Any) -> SimpleNamespace:
    return SimpleNamespace(payload={}, ask={"question": "Run the re-test?", "context": context, "options": [], **ask})


def _visible(context: str, entries: list[dict[str, Any]]) -> str:
    """The visible context of folding *entries* at once, from the original text."""
    ask = fold._with_folded_line({"context": context}, entries)
    assert isinstance(ask, dict)
    return str(ask["context"])


def _agent_text(context: str) -> str:
    """The agent's text, the platform line taken out from after its subject."""
    subject, line, *rest = context.split("\n", 2)
    assert line.startswith(card_leads.FOLDED_CONTEXT_LEAD) and line.endswith("(#5611).")
    return " ".join([subject, *rest])


def test_a_context_the_line_pushes_over_the_cap_ends_on_a_whole_sentence() -> None:
    assert len(CONTEXT) < MAX_CONTEXT_CHARS
    decision = _decision()
    fold.keep_artefact(decision, _entry("a"))
    shown = decision.ask["context"]
    rest = _agent_text(shown)
    assert len(shown) <= MAX_CONTEXT_CHARS
    assert rest and rest == " ".join(SENTENCES[: rest.count("Sentence ")])
    assert len(shown) + 1 + len(SENTENCES[rest.count("Sentence ")]) > MAX_CONTEXT_CHARS


def test_a_context_that_fits_with_the_line_is_shown_whole() -> None:
    text = "Why now: the control changed. - first check\n  - nested check"
    decision = _decision(text)
    for key in ("a", "b"):
        fold.keep_artefact(decision, _entry(key))
        assert _agent_text(decision.ask["context"]) == text


def test_a_second_fold_reads_as_folding_both_from_the_original_text() -> None:
    first, second = _entry("a"), _entry("b", "T1046")
    decision = _decision()
    fold.keep_artefact(decision, first)
    fold.keep_artefact(decision, second)
    assert decision.ask["context"] == _visible(CONTEXT, [first, second])


def test_a_redrafted_card_with_a_shorter_line_gives_the_agent_text_back() -> None:
    long_entry = {"key": "a", "title": "A long card title " * 12, "text": "old"}
    short_entry = _entry("a", text="new")
    decision = _decision()
    fold.keep_artefact(decision, long_entry)
    before = _agent_text(decision.ask["context"])
    fold.keep_artefact(decision, short_entry, replace=True)
    after = _agent_text(decision.ask["context"])
    assert len(after) > len(before)
    assert decision.ask["context"] == _visible(CONTEXT, [short_entry])


def test_a_context_the_card_already_cut_is_read_from_its_full_context() -> None:
    long_context = " ".join(f"Fact {n} of the case is stated here." for n in range(60))
    ask = normalize_ask({"question": "Run the re-test?", "context": long_context})
    assert ask is not None and ask["context"].endswith(CUT_MARK)
    decision = SimpleNamespace(payload={}, ask=ask)
    fold.keep_artefact(decision, _entry("a"))
    assert decision.ask["context"].endswith("is stated here.")
    assert all(f"Fact {n} of" in decision.ask[FULL_CONTEXT_FIELD] for n in range(60))


def test_a_context_sliced_before_the_fix_is_whole_again_at_the_next_fold() -> None:
    first, second = _entry("a"), _entry("b", "T1046")
    line = fold.folded_context_line([first])
    whole = f"{line}\n{CONTEXT}"
    decision = _decision(whole[:MAX_CONTEXT_CHARS], context_full=f"{whole}\n\nFolded draft a:\nBlock the DLL load.")
    decision.payload = {fold.FOLDED_ARTEFACTS_KEY: [first]}
    fold.keep_artefact(decision, second)
    assert decision.ask["context"] == _visible(CONTEXT, [first, second])


def test_text_written_under_full_context_only_stays_there() -> None:
    moved = "Recommendation moved from run to repair."
    decision = _decision("Short card text.", context_full=f"Short card text.\n{moved}")
    for key in ("a", "b"):
        fold.keep_artefact(decision, _entry(key))
        assert _agent_text(decision.ask["context"]) == "Short card text."
        assert moved in decision.ask[FULL_CONTEXT_FIELD]


def test_the_full_context_keeps_the_line_the_whole_text_and_each_draft() -> None:
    entries = [_entry("a", text="Draft one."), _entry("b", "T1046", text="Draft two.")]
    decision = _decision()
    for entry in entries:
        fold.keep_artefact(decision, entry)
    line = fold.folded_context_line(entries)
    assert decision.ask[FULL_CONTEXT_FIELD] == (
        f"{SENTENCES[0]}\n{line}\n{' '.join(SENTENCES[1:])}\n\nFolded draft a:\nDraft one.\n\nFolded draft b:\nDraft two."
    )


def test_a_decision_with_no_context_never_shows_a_draft_as_its_text() -> None:
    entries = [_entry("a", text="Draft one."), _entry("b", "T1046", text="Draft two.")]
    decision = _decision("")
    for entry in entries:
        fold.keep_artefact(decision, entry)
    assert decision.ask["context"] == fold.folded_context_line(entries)
    assert decision.ask[FULL_CONTEXT_FIELD].count("Folded draft a:") == 1
