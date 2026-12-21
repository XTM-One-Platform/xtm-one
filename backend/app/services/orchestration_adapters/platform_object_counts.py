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

"""The platform object counts, refreshed on the worker's reconciler cycle (#6248).

No execution is ever created for this adapter: it exists for its periodic
hook. Each process asks every ``object_counts.REFRESH_INTERVAL_SECONDS``;
``object_counts.take_lease`` answers yes once per interval for the whole
install, and the refresh runs in a task of its own so the reconciler cycle
never waits on the counts.
"""

from __future__ import annotations

import asyncio
import time

from app.models.orchestration import OrchestrationExecution
from app.services.orchestration_adapters.base import AdapterContext, AdapterResult, OrchestrationAdapter

ADAPTER_NAME = "platform_object_counts"


class PlatformObjectCountsAdapter(OrchestrationAdapter):
    name = ADAPTER_NAME
    _refresh_task: asyncio.Task[None] | None = None
    _last_refresh: float | None = None

    async def execute(self, ctx: AdapterContext, execution: OrchestrationExecution) -> AdapterResult:
        return AdapterResult.failed(f"{self.name} runs no executions", retryable=False)

    async def periodic(self, ctx: AdapterContext) -> None:
        from app.services.platform_insights.object_counts import REFRESH_INTERVAL_SECONDS, refresh_with_lease

        if self._refresh_task is not None and not self._refresh_task.done():
            return
        now = time.monotonic()
        if self._last_refresh is not None and now - self._last_refresh < REFRESH_INTERVAL_SECONDS:
            return
        self._last_refresh = now
        self._refresh_task = asyncio.create_task(refresh_with_lease(), name="platform-object-counts")
