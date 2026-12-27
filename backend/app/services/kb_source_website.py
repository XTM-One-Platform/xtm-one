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

"""A website as a knowledge base source, crawled by ``kb_sync.sync_website``."""

from app.services.kb_helpers import WEBSITE_ALL_PERMANENT_FAILURES_MARKER
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import sync_website


class WebsiteSource(KBSource):
    source_type = "website"
    label = "Website"

    async def sync(self, request: SyncRequest) -> SyncResult:
        config = request.config
        return SyncResult(
            await sync_website(
                request.db,
                request.kb,
                url=config.get("url", ""),
                max_pages=int(config.get("max_pages", "50")),
                max_depth=int(config.get("max_depth", "2")),
                statement_timeout_secs=request.statement_timeout_secs,
                sync_source_id=request.source_id,
            )
        )

    def is_permanent_error(self, message: str) -> bool:
        # A crawl reports many pages in one error: the marker is there only
        # when no document came and no failure could go away by itself.
        return WEBSITE_ALL_PERMANENT_FAILURES_MARKER.lower() in message


WEBSITE = WebsiteSource()
