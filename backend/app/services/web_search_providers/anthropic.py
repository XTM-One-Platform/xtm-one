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

"""Web search by Claude: the ``web_search`` server tool of the Messages API.

Citations read ``content[].citations[] -> {url, title, cited_text}``: the quote
is handed over, and the block it hangs off is the span it supports.
"""

from __future__ import annotations

from typing import Any

from app.services.web_search import (
    MAX_ANSWER_TOKENS,
    SearchAnswer,
    SearchApi,
    SearchCitation,
    SearchRequest,
    _anchor,
    _clean,
    _linkable,
    _quote,
    _title,
)

API_BASE = "https://api.anthropic.com/v1"
API_VERSION = "2023-06-01"
SEARCH_TOOL = "web_search_20250305"
DEFAULT_MODEL = "claude-sonnet-5"


def parse_anthropic(data: dict[str, Any]) -> SearchAnswer:
    """Normalise a Claude Messages response that used the web_search tool.

    Citations hang off each `text` block, so a block's offset inside the
    assembled answer has to be tracked as the blocks are concatenated —
    otherwise every citation in the second and later blocks would point into
    the first one.
    """
    parts: list[str] = []
    citations: list[SearchCitation] = []
    cursor = 0

    for block in data.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str) or not text:
            continue
        parts.append(text)
        span_start, span_end = cursor, cursor + len(text)
        cursor = span_end

        for cite in block.get("citations") or []:
            if not isinstance(cite, dict):
                continue
            url = _clean(cite.get("url"))
            if not url or not _linkable(url):
                continue
            citations.append(
                SearchCitation(
                    url=url,
                    title=_title(cite.get("title")) or url,
                    quote=_quote(cite.get("cited_text")),
                    # Anthropic attaches a citation to the whole block, not to
                    # a character range inside it, so the block IS the span.
                    start=span_start,
                    end=span_end,
                )
            )

    text, anchored = _anchor("".join(parts), citations)
    return SearchAnswer(
        text=text,
        citations=anchored,
        provider="anthropic",
        model=_clean(data.get("model")) or None,
    )


def _request(api_key: str, query: str, model: str | None, max_searches: int) -> SearchRequest:
    return SearchRequest(
        url=f"{API_BASE}/messages",
        headers={
            "x-api-key": api_key,
            "anthropic-version": API_VERSION,
            "content-type": "application/json",
        },
        payload={
            "model": model or DEFAULT_MODEL,
            "max_tokens": MAX_ANSWER_TOKENS,
            "messages": [{"role": "user", "content": query}],
            "tools": [
                {
                    "type": SEARCH_TOOL,
                    "name": "web_search",
                    "max_uses": max(1, min(int(max_searches), 10)),
                }
            ],
        },
    )


SEARCH = SearchApi("anthropic", _request, parse_anthropic)
