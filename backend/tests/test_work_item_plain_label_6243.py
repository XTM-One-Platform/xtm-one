"""The home notice's label of a waiting work item carries no machine token (#6243).

The notice used to print an item's ``blocked_reason`` verbatim: on a CTEM
home it read UUIDs, a gate key and a run id, several lines long.
:func:`plain_label` is what the notice shows instead.
"""

from __future__ import annotations

import re

import pytest

from app.services.work_item_plain_label import LABEL_MAX_CHARS, plain_label, waiting_item_label

# The text seen on the home dashboard, as the agent wrote it.
SEEN = (
    "Gate ctem.validation.non_readonly for CTEM case 2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940. "
    "Scenario 3fc7246b-...; injects 2ae858ea-... (Nmap TCP connect, OpenAEV assets 0d6d6af3-... + "
    "control cb0e9f51-...) and 41a8cbe6-... (Nuclei panel scan). Sibling cases a43fef072-... and "
    "c8479871b-... closed not exposed 18 Dec 2026. Run a390ef58-..."
)

_ID_LIKE = re.compile(r"[0-9a-f]{7,}|[0-9a-f]{8}-|\b\w+\.\w+_\w+|\b[a-z]+:[a-z0-9-]+")


def test_the_reason_seen_on_the_home_dashboard_keeps_no_id_and_fits_one_line() -> None:
    out = plain_label(SEEN)
    assert out is not None
    assert not _ID_LIKE.search(out), out
    assert "\n" not in out
    assert len(out) <= LABEL_MAX_CHARS
    assert out.startswith("Gate for CTEM case.")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Pick a tier", "Pick a tier"),
        ("Approve the scan of 12 assets on the DMZ?", "Approve the scan of 12 assets on the DMZ?"),
        ("Approve the 2026 budget", "Approve the 2026 budget"),
        ("Approve the 1500000 EUR payment?", "Approve the 1500000 EUR payment?"),
        ("Renew before 20261218", "Renew before 20261218"),
        ("Check commit ff4fdda8 first", "Check commit first"),
        ("Should we deploy 1.261219.0 to production?", "Should we deploy 1.261219.0 to production?"),
        ("Review dev:xtm-one-6242 now", "Review now"),
        ("Run the active scan on case 2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940?", "Run the active scan on case?"),
        ("Gate ctem.validation.non_readonly", "Gate"),
        ("line one\n\nline two", "line one line two"),
        ("Valider l'analyse active ?", "Valider l'analyse active ?"),
    ],
)
def test_plain_words_stay_and_tokens_go(text: str, expected: str) -> None:
    assert plain_label(text) == expected


@pytest.mark.parametrize(
    "text", [None, "", "   ", "a390ef58-...", "2fdb6f0f-fbaf-4a80-9ab7-e7407b4f3940", "dev:x-1 ab"]
)
def test_nothing_readable_answers_none(text) -> None:
    assert plain_label(text) is None


def test_a_long_label_is_cut_with_an_ellipsis() -> None:
    out = plain_label("word " * 100)
    assert out is not None and len(out) == LABEL_MAX_CHARS and out.endswith("\u2026")


def test_the_ask_question_wins_over_the_title_and_the_title_is_the_fallback() -> None:
    assert waiting_item_label({"question": "Post Legal's comment?"}, "Gate 2fdb6f0f-fbaf") == "Post Legal's comment?"
    assert waiting_item_label({"question": "a390ef58-..."}, "Approve the scan") == "Approve the scan"
    assert waiting_item_label(None, "Approve the scan") == "Approve the scan"
    assert waiting_item_label("not a dict", None) is None
