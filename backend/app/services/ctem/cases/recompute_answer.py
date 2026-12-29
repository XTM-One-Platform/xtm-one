# SPDX-License-Identifier: Apache-2.0

"""The answer while a recompute runs."""

from __future__ import annotations

from app.services.ctem.cases import cases_store as ctem_cases_store


async def busy_answer_now(case_id: object) -> str:
    """:func:`busy_answer`, naming the source recompute when one holds its lock now (#4592)."""
    from app.services.ctem.cases.cases_refresh import recompute_running

    return ctem_cases_store.busy_answer(case_id, recompute=await recompute_running())
