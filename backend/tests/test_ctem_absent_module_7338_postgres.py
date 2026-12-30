# SPDX-License-Identifier: Apache-2.0

"""#7338 on PostgreSQL: a module disconnected, on purpose or by accident, never closes a case nor relaxes it."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import cases_store as store
from tests.test_ctem_cases_postgres import NOW, _database, _gate_opens_a_case, _issue, _members, _seed

pytestmark = pytest.mark.integration

__all__ = ["_gate_opens_a_case"]


def _aev(ext: str, cve: str) -> Any:
    return replace(_issue(ext, cve), source="openaev")


async def test_a_disconnected_module_closes_no_case_and_the_other_one_still_does() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        both = [_issue("v1", "CVE-1"), _aev("f1", "CVE-1")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=both, now=NOW)
        await session.commit()
        case = (await session.execute(select(CtemCase))).scalar_one()
        before = case.state

        # OpenAEV is disconnected, then OpenCTI reads its own issue fixed: that one alone is closed.
        for hours, closed in ((1, []), (2, ["opencti:v1"])):
            issues = [] if closed else [_issue("v1", "CVE-1")]
            await store.apply_recompute(
                session,
                organization_id=org_id,
                vertical="cyber",
                issues=issues,
                closed=closed,
                absent=["openaev"],
                now=NOW + timedelta(hours=hours),
            )
            await session.commit()
            await session.refresh(case)
            assert case.state == before
            assert await _members(session, case) == {"opencti:v1": not closed, "openaev:f1": True}

        # OpenAEV is back and says its finding is fixed: the case resolves as it always did.
        counts = await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[],
            closed=["opencti:v1", "openaev:f1"],
            now=NOW + timedelta(hours=3),
        )
        await session.commit()
        await session.refresh(case)
        assert counts["resolved"] == 1 and case.state == "resolved"


async def test_every_module_disconnected_leaves_every_case_as_it_was() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        both = [_issue("v1", "CVE-1"), _aev("f1", "CVE-1")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=both, now=NOW)
        await session.commit()
        case = (await session.execute(select(CtemCase))).scalar_one()
        held = (case.state, case.severity, case.sla_due_at)
        counts = await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[],
            absent=["opencti", "openaev"],
            now=NOW + timedelta(hours=1),
        )
        await session.commit()
        await session.refresh(case)
        assert counts["resolved"] == 0 and (case.state, case.severity, case.sla_due_at) == held
        assert await _members(session, case) == {"opencti:v1": True, "openaev:f1": True}
