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

"""Web search by OpenAI: the ``web_search`` tool of the Responses API.

Citations read ``output[].content[].annotations[] -> {url, title, start_index,
end_index}``: offsets into the block's own text, from which the quote is cut.
"""

from __future__ import annotations

import logging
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

logger = logging.getLogger(__name__)

API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o"


def parse_openai(data: dict[str, Any]) -> SearchAnswer:
    """Normalise an OpenAI Responses payload that used the web_search tool.

    `url_citation` annotations carry offsets into their own `output_text`
    block, which have to be shifted by everything already accumulated and then
    bounds-checked: a malformed or stale index would otherwise slice an
    unrelated part of the answer and present it as a quotation.
    """
    parts: list[str] = []
    citations: list[SearchCitation] = []
    cursor = 0

    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "output_text":
                continue
            text = block.get("text")
            if not isinstance(text, str) or not text:
                continue
            parts.append(text)
            base = cursor
            cursor += len(text)

            for ann in block.get("annotations") or []:
                if not isinstance(ann, dict) or ann.get("type") != "url_citation":
                    continue
                url = _clean(ann.get("url"))
                if not url or not _linkable(url):
                    continue
                start, end = ann.get("start_index"), ann.get("end_index")
                quote, abs_start, abs_end = "", None, None
                if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(text):
                    quote = _quote(text[start:end])
                    abs_start, abs_end = base + start, base + end
                else:
                    if start is not None or end is not None:
                        # Keep the source, drop the span: a citation that
                        # cannot be placed must not be placed at a guess.
                        logger.debug(
                            "discarding unusable citation offsets %r/%r for %s",
                            start,
                            end,
                            url,
                        )
                citations.append(
                    SearchCitation(
                        url=url,
                        title=_title(ann.get("title")) or url,
                        quote=quote,
                        start=abs_start,
                        end=abs_end,
                    )
                )

    text, anchored = _anchor("".join(parts), citations)
    return SearchAnswer(
        text=text,
        citations=anchored,
        provider="openai",
        model=_clean(data.get("model")) or None,
    )


def _request(api_key: str, query: str, model: str | None, max_searches: int) -> SearchRequest:
    # The Responses API exposes no per-request search ceiling: ``max_output_tokens``
    # is the only cost bound this path has.
    del max_searches
    return SearchRequest(
        url=f"{API_BASE}/responses",
        headers={"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
        payload={
            "model": model or DEFAULT_MODEL,
            "input": query,
            "tools": [{"type": "web_search"}],
            "max_output_tokens": MAX_ANSWER_TOKENS,
        },
    )


SEARCH = SearchApi("openai", _request, parse_openai)
