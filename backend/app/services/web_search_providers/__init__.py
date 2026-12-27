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

"""The model providers that search the web and answer with citations.

A new one adds its module here and its line in :data:`SEARCH_APIS`; the search,
its errors and its spans are ``app.services.web_search``.
"""

from __future__ import annotations

from app.services.web_search import SearchApi
from app.services.web_search_providers import anthropic, openai

#: By provider name, the preferred one first.
SEARCH_APIS: dict[str, SearchApi] = {api.provider: api for api in (anthropic.SEARCH, openai.SEARCH)}
SEARCH_PROVIDERS: tuple[str, ...] = tuple(SEARCH_APIS)
