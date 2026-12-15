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

"""The storage purge as a durable execution (#3406).

``storage_purge.start`` queues one execution per purge larger than a tool
call; a worker claims it and runs it, so a purge outlives the call and the
process that served it. One attempt: a purge that failed is written
``failed`` on its run id with the categories it finished (what was deleted
stays deleted), and a dead-lettered execution is written ``failed`` too,
never left ``running``.
"""

from __future__ import annotations

from app.models.orchestration import OrchestrationExecution
from app.services.orchestration_adapters.base import (AdapterContext,
                                                      AdapterResult,
                                                      OrchestrationAdapter)

ADAPTER_NAME = "storage_purge"


class StoragePurgeAdapter(OrchestrationAdapter):
    name = ADAPTER_NAME

    async def execute(self, ctx: AdapterContext, execution: OrchestrationExecution) -> AdapterResult:
        from app.services import storage_purge

        if await storage_purge.run(dict(execution.payload or {})):
            return AdapterResult.completed()
        return AdapterResult.failed("storage purge failed", retryable=False)

    async def on_dead_letter(self, ctx: AdapterContext, execution: OrchestrationExecution) -> None:
        from app.services import storage_purge

        payload = dict(execution.payload or {})
        if payload.get("run_id"):
            await storage_purge.fail(payload, execution.last_error or "the execution was dead-lettered")
