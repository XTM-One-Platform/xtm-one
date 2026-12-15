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


"""The delivery of a flow run's end to the platform that started it (#4892).

``flow_platform.queue_platform_callback`` queues one execution per run that
named a callback, in the transaction that ends the run; this adapter posts it
(``flow_platform.deliver_callback``). A platform that cannot take it now is
tried again, the wait doubling, until the attempts or the day run out; one
that refuses it is not. A delivery given up is logged: the platform's step
then waits for nothing, as it would for a lost connector.
"""

from __future__ import annotations

import logging
import uuid

from app.models.orchestration import OrchestrationExecution
from app.services.orchestration_adapters.base import (AdapterContext,
                                                      AdapterResult,
                                                      OrchestrationAdapter)

logger = logging.getLogger(__name__)

ADAPTER_NAME = "flow_platform_callback"


class FlowPlatformCallbackAdapter(OrchestrationAdapter):
    name = ADAPTER_NAME

    async def execute(self, ctx: AdapterContext, execution: OrchestrationExecution) -> AdapterResult:
        from app.services import flow_platform

        try:
            run_id = uuid.UUID(str((execution.payload or {}).get("flow_run_id")))
        except ValueError:
            return AdapterResult.failed("The callback execution names no run.", retryable=False)
        delivery = await flow_platform.deliver_callback(ctx.db, run_id)
        if delivery.outcome == "delivered":
            return AdapterResult.completed()
        if delivery.outcome == "refused":
            logger.warning("Flow run %s: its platform refused the callback: %s", run_id, delivery.error)
            return AdapterResult.failed(delivery.error or "The callback was refused.", retryable=False)
        return AdapterResult.failed(
            delivery.error or "The callback could not be delivered.",
            backoff_seconds=flow_platform.callback_backoff_seconds(int(execution.attempt_count or 1)),
        )

    async def on_dead_letter(self, ctx: AdapterContext, execution: OrchestrationExecution) -> None:
        logger.warning(
            "Flow run %s: gave up delivering its end to its platform: %s",
            (execution.payload or {}).get("flow_run_id"),
            execution.last_error,
        )
