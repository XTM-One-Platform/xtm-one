"""#5329: the backfill reads the relevance figures of an existing scoping note, anchored, never a PIR figure."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/s5329relev01_backfill_scoping_relevance_records.py"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("s5329relev01", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The six shapes of the issue table, plus the bar each note states.
@pytest.mark.parametrize(
    ("note", "score", "bar"),
    [
        ("Verdict scoping: unproven. score 44, bar 50.", 44, 50),
        ("Verdict scoping: unproven. The threat scores 44 against a bar of 50.", 44, 50),
        ("Verdict scoping: unproven. Its relevance score of 44 stays under the bar of 50.", 44, 50),
        ("Verdict scoping: unproven. The score is 46; bar 50.", 46, 50),
        ("Verdict scoping: proven not affected. It scored 44 (bar 50).", 44, 50),
        ("Verdict scoping: unproven. PIR score 13 (PIR bar 75); relevance score 46, bar 50.", 46, 50),
    ],
)
def test_the_six_shapes_read_the_relevance_figures(note: str, score: int, bar: int) -> None:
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
        "A plain note, score 44, bar 50.",
    ],
)
def test_an_uncertain_note_gets_no_record(note: str) -> None:
    """None rather than a figure from another scale or half a pair."""
    assert _module().figures(note) is None


def test_it_revises_the_single_head_and_writes_data_in_batches() -> None:
    module = _module()
    assert module.revision == "s5329relev01"
    assert module.BATCH == 5000
    source = _MIGRATION.read_text()
    assert "autocommit_block" in source
    assert "ALTER TABLE" not in source
