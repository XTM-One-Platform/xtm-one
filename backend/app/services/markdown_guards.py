# SPDX-License-Identifier: Apache-2.0

"""Line rules shared by the code that renders and splits outgoing agent Markdown.

Python-Markdown reads a few lines differently from CommonMark, the dialect
agents write in. The guards rewrite one line of agent Markdown (outside
fenced code, which the callers skip) so it renders the way the author meant.
The fence and pipe-table finders are shared with the channel chunker.
"""

from __future__ import annotations

import re

#: A line that opens with ``#`` glued to its text (``#9195 is the refill PR``),
#: after an optional indent, list marker or blockquote marker. CommonMark needs
#: a space after the ``#`` run for a heading; Python-Markdown does not, so the
#: line became a big ``<h1>``. ``# Title`` and ``## Title`` do not match.
_GLUED_HASH_RE = re.compile(r"^(?P<lead>[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+|>[ \t]?)*)(?P<hashes>#+)(?=[^#\s])")


#: A fenced code-block delimiter (opening or closing): three or more backticks
#: or tildes, with its indentation.
_FENCE_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>`{3,}|~{3,})")


def fence_blocks(lines: list[str], *, max_indent: int | None = 3) -> list[tuple[int, int | None, str]]:
    """The fenced code blocks of *lines*, as ``(opening_line, closing_line, marker)``.

    A fence opened with ``` ``` ``` / ``~~~`` is closed only by a delimiter of
    the same character whose run length is at least as long (CommonMark
    semantics); *closing_line* is ``None`` for a block left open. A delimiter
    indented more than *max_indent* characters is ordinary text; ``None``
    accepts any indentation (a block nested under list items).
    """
    blocks: list[tuple[int, int | None, str]] = []
    opening: tuple[int, str] | None = None
    for idx, line in enumerate(lines):
        match = _FENCE_RE.match(line)
        if not match or (max_indent is not None and len(match.group("indent")) > max_indent):
            continue
        marker = match.group("marker")
        if opening is None:
            opening = (idx, marker)
        elif marker[0] == opening[1][0] and len(marker) >= len(opening[1]):
            blocks.append((opening[0], idx, opening[1]))
            opening = None
    if opening is not None:
        blocks.append((opening[0], None, opening[1]))
    return blocks


def code_fence_mask(lines: list[str]) -> list[bool]:
    """Flag every line that is inside (or delimits) a fenced code block.

    Returns a per-line boolean mask so the callers leave fenced snippets
    untouched - a code block may legitimately contain pipe tables, ``---`` rows
    or ``#`` lines that must NOT be reinterpreted as Markdown. The blocks are
    those of :func:`fence_blocks`.
    """
    mask = [False] * len(lines)
    for opening, closing, _marker in fence_blocks(lines):
        end = len(lines) if closing is None else closing + 1
        mask[opening:end] = [True] * (end - opening)
    return mask


def escape_glued_hash(line: str) -> str:
    """*line* with a line-start ``#`` glued to its text escaped (``\\#9195``).

    The escape renders as a plain ``#`` in a paragraph. A real ATX heading
    (``# Title``), a lone ``#`` and any other line are returned unchanged.
    """
    return _GLUED_HASH_RE.sub(lambda m: f"{m.group('lead')}\\{m.group('hashes')}", line, count=1)


def _pipe_row_cells(line: str) -> int:
    """The cell count of a pipe row (``| a | b |``), 0 when *line* is not one."""
    s = line.strip()
    if len(s) < 2 or not (s.startswith("|") and s.endswith("|")):
        return 0
    return len(s[1:-1].replace(r"\|", "").split("|"))


def _is_delimiter(line: str) -> bool:
    s = line.strip().strip("|")
    cells = [c.strip() for c in s.split("|")]
    return bool(cells) and all(re.fullmatch(r":?-+:?", c) for c in cells)


def add_missing_table_delimiters(lines: list[str], in_code: list[bool]) -> tuple[list[str], list[bool]]:
    """Give a pipe table written without its separator row (``| --- |``) one.

    Two or more consecutive lines outside fenced code that start and end with
    ``|`` and have the same cell count are a table; when the line under the
    first one is not a delimiter row, ``| --- | ... |`` is inserted there so
    the renderer sees a table instead of raw pipes. A single pipe line, a
    table that has its separator and pipes inside code are left unchanged.
    Returns the new lines and their code mask.
    """
    out: list[str] = []
    code: list[bool] = []
    previous_pipe = False
    for idx, line in enumerate(lines):
        out.append(line)
        code.append(in_code[idx])
        if in_code[idx]:
            previous_pipe = False
            continue
        cells = _pipe_row_cells(line)
        if not previous_pipe and _opens_undelimited_table(lines, in_code, idx):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(indent + "| " + " | ".join(["---"] * cells) + " |")
            code.append(False)
        previous_pipe = bool(cells)
    return out, code


def pipe_tables(lines: list[str], in_code: list[bool]) -> list[tuple[int, int, int]]:
    """Every pipe table outside fenced code, as ``(header, first_row, end)`` line indexes.

    A table is a header line over its delimiter row, or one written without it
    that :func:`add_missing_table_delimiters` completes. ``lines[header:first_row]``
    is what makes the following lines a table, ``lines[first_row:end]`` are its
    data rows (possibly none).
    """
    tables: list[tuple[int, int, int]] = []
    previous_pipe = False
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        delimited = (
            not in_code[idx]
            and "|" in line
            and idx + 1 < len(lines)
            and not in_code[idx + 1]
            and "|" in lines[idx + 1]
            and _is_delimiter(lines[idx + 1])
        )
        if delimited:
            first_row = idx + 2
        elif not in_code[idx] and not previous_pipe and _opens_undelimited_table(lines, in_code, idx):
            first_row = idx + 1
        else:
            previous_pipe = not in_code[idx] and bool(_pipe_row_cells(line))
            idx += 1
            continue
        end = first_row
        while end < len(lines) and not in_code[end] and "|" in lines[end] and not _is_delimiter(lines[end]):
            end += 1
        tables.append((idx, first_row, end))
        previous_pipe = bool(_pipe_row_cells(lines[end - 1]))
        idx = end
    return tables


def _opens_undelimited_table(lines: list[str], in_code: list[bool], idx: int) -> bool:
    """Whether ``lines[idx]`` and the line under it are pipe rows of one width, with no delimiter row."""
    cells = _pipe_row_cells(lines[idx])
    return bool(
        cells
        and not _is_delimiter(lines[idx])
        and idx + 1 < len(lines)
        and not in_code[idx + 1]
        and _pipe_row_cells(lines[idx + 1]) == cells
        and not _is_delimiter(lines[idx + 1])
    )
