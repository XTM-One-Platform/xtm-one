# SPDX-License-Identifier: Apache-2.0

"""#4152: ``ctem_cases_store.member_ids`` reads the member columns in one query, with the same answer."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.organization import Organization
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemmemberids", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _case(org_id: uuid.UUID, *, vertical: str = "cyber", demo: bool = False) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        vertical=vertical,
        title="Upgrade Tomcat",
        remediation_kind="upgrade",
        demo=demo,
    )


async def test_member_ids_are_the_distinct_sorted_members_of_the_vertical_without_demo_or_other_org() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        other = Organization(id=uuid.uuid4(), name="B", role="tracked", relationship="customer")
        session.add_all([org, other])
        await session.flush()
        one, two = _case(org.id), _case(org.id)
        demo, risk, foreign = _case(org.id, demo=True), _case(org.id, vertical="risk"), _case(other.id)
        session.add_all([one, two, demo, risk, foreign])
        await session.flush()
        session.add_all(
            [
                CtemCaseIssue(case_id=one.id, source="opencti", external_id="v2"),
                CtemCaseIssue(case_id=one.id, source="openaev", external_id="f1", open=False),
                # The same member in two cases is answered once.
                CtemCaseIssue(case_id=two.id, source="opencti", external_id="v2"),
                CtemCaseIssue(case_id=two.id, source="signal", external_id="s1"),
                CtemCaseIssue(case_id=demo.id, source="opencti", external_id="demo"),
                CtemCaseIssue(case_id=risk.id, source="opencrq", external_id="r1"),
                CtemCaseIssue(case_id=foreign.id, source="opencti", external_id="foreign"),
            ]
        )
        await session.flush()

        assert await store.member_ids(session, organization_id=org.id, vertical="cyber") == [
            "openaev:f1",
            "opencti:v2",
            "signal:s1",
        ]
        assert await store.member_ids(session, organization_id=org.id, vertical="risk") == ["opencrq:r1"]
        assert await store.member_ids(session, organization_id=uuid.uuid4(), vertical="cyber") == []
