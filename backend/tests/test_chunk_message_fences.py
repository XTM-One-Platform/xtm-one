# SPDX-License-Identifier: Apache-2.0

"""A code block split across channel messages is closed and reopened on every part (#3839)."""

import pytest

from app.channels.base import chunk_message

LINES = [f"line{i}" for i in range(60)]


def _code(chunk: str) -> list[str]:
    return [line for line in chunk.split("\n") if line.startswith("line")]


@pytest.mark.parametrize("marker", ["```", "````", "~~~"])
@pytest.mark.parametrize("max_chars", [30, 64, 100, 101])
def test_a_long_block_stays_fenced_on_every_part(marker, max_chars):
    text = "\n".join([f"{marker}py", *LINES, marker])

    chunks = chunk_message(text, max_chars=max_chars)

    assert len(chunks) > 2
    for chunk in chunks:
        assert len(chunk) <= max_chars
        assert chunk.startswith(f"{marker}py\nline")
        assert chunk.endswith(f"\n{marker}")
        assert chunk.count(marker) == 2
    assert [line for chunk in chunks for line in _code(chunk)] == LINES


def test_a_block_opening_after_the_split_adds_no_stray_fence():
    chunks = chunk_message("a" * 40 + "\n\n```\ncode\n```", max_chars=46)

    assert chunks == ["a" * 40, "```\ncode\n```"]


def test_a_block_opening_just_before_the_split_starts_the_next_part():
    chunks = chunk_message("a" * 30 + "\n```python\n" + "b" * 30 + "\n```", max_chars=50)

    assert chunks == ["a" * 30, "```python\n" + "b" * 30 + "\n```"]


@pytest.mark.parametrize("max_chars", range(20, 60))
def test_no_empty_block_when_the_split_meets_the_closing_line(max_chars):
    text = "```\n" + "\n".join(LINES[:6]) + "\n\n```\n" + "after " * 8

    chunks = chunk_message(text, max_chars=max_chars)

    for chunk in chunks:
        assert len(chunk) <= max_chars
        assert chunk.count("```") in (0, 2)
        assert "```\n```" not in chunk
    assert [line for chunk in chunks for line in _code(chunk)] == LINES[:6]


def test_an_indented_block_under_a_list_stays_fenced():
    text = "- item\n\n      ```\n" + "".join(f"      {line}\n" for line in LINES) + "      ```"

    chunks = chunk_message(text, max_chars=120)

    assert all(len(chunk) <= 120 and chunk.count("```") in (0, 2) for chunk in chunks)
    assert [word for chunk in chunks for word in chunk.split() if word.startswith("line")] == LINES


def test_a_line_too_long_for_a_part_is_split_inside_its_block():
    chunks = chunk_message("```\n" + "x" * 200 + "\n```", max_chars=60)

    assert all(len(chunk) <= 60 and chunk.startswith("```\nx") and chunk.endswith("x\n```") for chunk in chunks)
    assert "".join(chunks).count("x") == 200
