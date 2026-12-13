"""#5329 reopened: the second backfill reads the wordings the first one missed, anchored, never a PIR figure."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic/versions/t5329relev02_backfill_scoping_relevance_wordings.py"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("t5329relev02", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("note", "score", "bar"),
    [
        # The two wordings of the retest FAIL (Lumma, HackBrowserData).
        ("Verdict scoping: unproven. Lumma rescored at 44, under the bar of 50.", 44, 50),
        ("Verdict scoping: unproven. Scored HackBrowserData 44 against the bar of 50.", 44, 50),
        ("Verdict scoping: unproven. It now scores 47 against a bar of 50.", 47, 50),
        ("Verdict scoping: unproven. Re-scored APT28 44 (bar 50).", 44, 50),
        # The six shapes s5329relev01 already read stay read the same way.
        ("Verdict scoping: unproven. score 44, bar 50.", 44, 50),
        ("Verdict scoping: unproven. The threat scores 44 against a bar of 50.", 44, 50),
        ("Verdict scoping: unproven. Its relevance score of 44 stays under the bar of 50.", 44, 50),
        ("Verdict scoping: unproven. The score is 46; bar 50.", 46, 50),
        ("Verdict scoping: proven not affected. It scored 44 (bar 50).", 44, 50),
        ("Verdict scoping: unproven. PIR score 13 (PIR bar 75); relevance score 46, bar 50.", 46, 50),
        ("Verdict scoping: unproven. score: 44, bar: 50.", 44, 50),
    ],
)
def test_the_wordings_read_the_relevance_figures(note: str, score: int, bar: int) -> None:
    record = _module().figures(note)
    assert record is not None
    assert (record["score"], record["bar"]) == (score, bar)
    assert record["pir_score"] is None


@pytest.mark.parametrize(
    "note",
    [
        "Verdict scoping: unproven. No figure here.",
        "Verdict scoping: unproven. PIR score 13, PIR bar 75.",
        "Verdict scoping: unproven. score 44 and nothing else.",
        "Verdict scoping: unproven. Scored under the bar of 50.",
        "Verdict scoping: unproven. rescored at 144, bar 50.",
        "A plain note, rescored at 44, bar 50.",
        # A move between two figures never reads the figure the score moved from (review of #5347).
        "Verdict scoping: unproven. Lumma rescored from 48 to 44, bar 50.",
        "Verdict scoping: unproven. The score rose from 40 to 44 (bar 50).",
        "Verdict scoping: unproven. Rescored 48 to 44, bar 50.",
        "Verdict scoping: unproven. Scored Lumma from 48 to 44, bar 50.",
        "Verdict scoping: unproven. score 48 -> 44, bar 50.",
    ],
)
def test_an_uncertain_note_gets_no_record(note: str) -> None:
    """None rather than a figure from another scale, half a pair, or the bar taken for the score."""
    assert _module().figures(note) is None


def test_it_revises_the_first_backfill_and_writes_data_in_batches() -> None:
    module = _module()
    # down_revision is re-pointed onto main's head whenever main gains a migration: the chain
    # is guarded by test_single_head and the migration-integrity tests, never pinned here.
    assert module.revision == "t5329relev02"
    assert module.BATCH == 5000
    source = _MIGRATION.read_text()
    assert "autocommit_block" in source
    assert "ALTER TABLE" not in source
