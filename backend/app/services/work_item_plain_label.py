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

"""The one-line label a person reads for a work item that waits for them (#6243).

The home dashboard notice names the items waiting for the person. What it
shows is built here, never copied from ``blocked_reason``: that field is
written by agents for agents and carries ids, gate keys and run ids. The
label is the structured ask's question when there is one, else the item's
title, with every machine token removed (:func:`plain_label`), collapsed to
one line and capped (:data:`LABEL_MAX_CHARS`). An item whose question and
title are nothing but tokens answers ``None``: the client then says a work
item is waiting, it never shows the raw text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: The longest label sent; the notice truncates on screen as well.
LABEL_MAX_CHARS = 140

# A UUID, whole or cut by an agent ("2ae858ea-...", "a390ef58-…").
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
# A hex id or SHA of 7+ characters with at least one digit and one letter a-f,
# its trailing dash and ellipsis included ("a43fef072-...", "ff4fdda8"). A run
# of digits alone is a number or a date ("1500000", "20261218") and stays.
_HEX_ID = re.compile(
    r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b(?:-[0-9a-f]*)*(?:\.{3}|\u2026)?", re.IGNORECASE
)
# A dotted machine key ("ctem.validation.non_readonly", "work_item.past_due").
_DOTTED_KEY = re.compile(
    r"\b[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*\.[a-z0-9]*_[a-z0-9_]*\b|\b[a-z][a-z0-9_]*(?:\.[a-z0-9_]+){2,}\b"
)
# A correlation key ("dev:xtm-one-6242", "ux:gate:xtm-one-1", "fleet:read-x").
_CORRELATION_KEY = re.compile(r"\b[a-z][a-z0-9_-]*:[a-z0-9][a-z0-9_:/-]*")
# A snake_case identifier ("needs_human", "blocked_reason").
_SNAKE = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b")
# What a removal leaves behind: empty brackets, a lone separator, doubled punctuation.
_EMPTY_BRACKETS = re.compile(r"[(\[{]\s*[,;:+/&\s]*[)\]}]")
_LONE_SEPARATOR = re.compile(r"\s+[+/&]\s+(?=[\s,;.)]|$)|(?:^|\s)[+/&](?=\s|$)")
_DOUBLE_PUNCT = re.compile(r"\s*([,;:])(?:\s*[,;:])+")
# Only the punctuation no locale spaces before: a French " ?" or " :" stays.
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.)\]])")
# A removed token marks its place: right before punctuation it takes its space
# with it ("case <uuid>?" reads "case?"), elsewhere it leaves one space.
_REMOVED = "\x00"
_REMOVED_BEFORE_PUNCT = re.compile(r"\s*\x00+(?=[?!:;,.])")
_REMOVED_ANYWHERE = re.compile(r"\s*\x00+\s*")
_SPACES = re.compile(r"\s+")

_PATTERNS = (_UUID, _CORRELATION_KEY, _HEX_ID, _DOTTED_KEY, _SNAKE)


def plain_label(text: str | None, *, max_chars: int = LABEL_MAX_CHARS) -> str | None:
    """*text* on one line with no id, gate key, run id or correlation key.

    ``None`` when nothing readable is left (fewer than three letters).
    """
    if not isinstance(text, str) or not text.strip():
        return None
    out = text
    for pattern in _PATTERNS:
        out = pattern.sub(_REMOVED, out)
    out = _REMOVED_ANYWHERE.sub(" ", _REMOVED_BEFORE_PUNCT.sub("", out))
    for _ in range(2):
        out = _EMPTY_BRACKETS.sub(" ", out)
        out = _LONE_SEPARATOR.sub(" ", out)
    out = _SPACES.sub(" ", out)
    out = _DOUBLE_PUNCT.sub(r"\1", out)
    out = _SPACE_BEFORE_PUNCT.sub(r"\1", out)
    out = out.strip(" ,;:-+/&")
    if sum(ch.isalpha() for ch in out) < 3:
        return None
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip(" ,;:-") + "\u2026"
    return out


def waiting_item_label(ask: Any, title: str | None) -> str | None:
    """The person-facing label of a waiting item: the ask's question, else the title."""
    question = ask.get("question") if isinstance(ask, Mapping) else None
    return plain_label(question if isinstance(question, str) else None) or plain_label(title)
