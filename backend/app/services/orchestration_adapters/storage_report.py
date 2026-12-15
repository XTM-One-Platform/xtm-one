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

"""The storage report as a durable execution (#3405).

``storage_report.start`` queues one execution per report; a worker claims it
and lists the bucket, so a report outlives the process that served the call
(a deployment, a scale-down). One attempt: a listing that failed is written
``failed`` on its run id, and a dead-lettered execution (deadline, lost
worker) is written ``failed`` too, never left ``running``.
"""

from __future__ import annotations

from app.models.orchestration import OrchestrationExecution
from app.services.orchestration_adapters.base import (AdapterContext,
                                                      AdapterResult,
                                                      OrchestrationAdapter)

ADAPTER_NAME = "storage_report"


class StorageReportAdapter(OrchestrationAdapter):
    name = ADAPTER_NAME

    async def execute(self, ctx: AdapterContext, execution: OrchestrationExecution) -> AdapterResult:
        from app.services import storage_report

        if await storage_report.run(dict(execution.payload or {})):
            return AdapterResult.completed()
        return AdapterResult.failed("storage report failed", retryable=False)

    async def on_dead_letter(self, ctx: AdapterContext, execution: OrchestrationExecution) -> None:
        from app.services import storage_report

        payload = dict(execution.payload or {})
        if payload.get("run_id"):
            await storage_report.fail(payload, execution.last_error or "the execution was dead-lettered")
