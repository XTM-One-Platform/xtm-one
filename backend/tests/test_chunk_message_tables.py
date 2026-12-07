# SPDX-License-Identifier: Apache-2.0

"""A pipe table split across channel messages keeps its header on every part (#3836)."""

import pytest

from app.channels.base import chunk_message
from app.services.teams_format import markdown_to_teams_text

HEADER = "| A | B |\n|---|---|"
ROWS = [f"| r{i} | v |" for i in range(30)]
TABLE = "\n".join([HEADER, *ROWS]) + "\n"


def _rows(chunk: str) -> list[str]:
    return [line for line in chunk.split("\n") if line.startswith("| r")]


@pytest.mark.parametrize("max_chars", [40, 64, 120, 121, 200])
def test_every_part_of_a_split_table_repeats_header_and_delimiter(max_chars):
    chunks = chunk_message(TABLE, max_chars=max_chars)

    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= max_chars
        assert chunk.startswith(f"{HEADER}\n| r")
    assert [row for chunk in chunks for row in _rows(chunk)] == ROWS


def test_a_continuation_loses_no_record_on_teams():
    chunks = chunk_message(TABLE, max_chars=120)

    records = [line for chunk in chunks for line in markdown_to_teams_text(chunk).split("\n") if line]

    assert records == [f"- **A:** r{i}, **B:** v" for i in range(30)]


@pytest.mark.parametrize("max_chars", [60, 120])
def test_a_table_without_delimiter_row_repeats_its_header(max_chars):
    chunks = chunk_message("\n".join(["| A | B |", *ROWS]), max_chars=max_chars)

    for chunk in chunks:
        assert len(chunk) <= max_chars
        assert chunk.startswith("| A | B |\n| r")
    assert [row for chunk in chunks for row in _rows(chunk)] == ROWS


def test_a_table_whose_first_row_does_not_fit_starts_the_next_part():
    intro = "word " * 14
    chunks = chunk_message(f"{intro}\n{TABLE}", max_chars=90)

    assert chunks[0] == intro.rstrip()
    assert all(chunk.startswith(f"{HEADER}\n| r") for chunk in chunks[1:])


def test_rows_are_never_cut_when_prose_precedes_and_follows_the_table():
    text = f"Intro paragraph.\n\n{TABLE}\n" + "Closing words. " * 20

    for max_chars in range(50, 200):
        chunks = chunk_message(text, max_chars=max_chars)
        assert all(len(chunk) <= max_chars for chunk in chunks)
        assert [row for chunk in chunks for row in _rows(chunk)] == ROWS
        assert all(HEADER in chunk for chunk in chunks if _rows(chunk))


def test_a_code_block_after_the_split_does_not_fence_the_table():
    text = f"{TABLE}\n```\ncode\n```"

    chunks = chunk_message(text, max_chars=len(TABLE) - 20)

    assert "```" not in chunks[0]
    assert chunks[1].startswith(f"{HEADER}\n| r")
    assert chunks[1].endswith("```\ncode\n```")


def test_a_row_too_long_for_the_header_is_split_and_the_header_resumes_after_it():
    long_row = "| long | " + "x " * 60 + "|"
    text = "\n".join([HEADER, ROWS[0], long_row, *ROWS[1:12]])

    chunks = chunk_message(text, max_chars=60)

    assert all(len(chunk) <= 60 for chunk in chunks)
    assert "".join(chunks).count("x") == 60
    assert [row for chunk in chunks for row in _rows(chunk)] == ROWS[:12]
    assert all(chunk.startswith(HEADER) for chunk in chunks if _rows(chunk))


def test_pipe_rows_inside_a_code_block_are_not_a_table():
    chunks = chunk_message(f"```\n{TABLE}```", max_chars=100)

    assert "".join(chunks).count("|---|---|") == 1
