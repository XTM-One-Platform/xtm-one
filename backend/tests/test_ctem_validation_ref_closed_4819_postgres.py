"""#4819: the validation-ref finder reaches a closed case only when asked, open cases first."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
SIM = "sim-4819"


def _case(org_id: uuid.UUID, state: str, since: datetime, ref: str = SIM) -> CtemCase:
    return CtemCase(
        organization_id=org_id,
        vertical="cyber",
        title=f"Case {state}",
        remediation_kind="upgrade",
        keys=[f"upgrade:{uuid.uuid4().hex[:8]}"],
        pinned_issues=[],
        state=state,
        state_since=since,
        validations=[{"provider": "openaev", "ref": ref}],
    )


@pytest.mark.integration
async def test_closed_cases_are_matched_only_with_include_closed_and_open_ones_win() -> None:
    async with (
        scratch_database("ctemref4819", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        older = _case(org.id, "resolved", NOW - timedelta(hours=2))
        newer = _case(org.id, "resolved", NOW - timedelta(minutes=5))
        session.add_all([older, newer])
        await session.commit()

        async def find(**kw: object) -> list[uuid.UUID]:
            return await store.case_ids_for_validation_ref(
                session, organization_id=org.id, provider="openaev", ref=SIM, **kw
            )

        # Today's behaviour without the option: a closed case is never matched.
        assert await find() == []
        # Only closed matches: the most recently closed answers alone.
        assert await find(include_closed=True) == [newer.id]
        # Two closed at the same instant: both are returned, the caller refuses to guess.
        older.state_since = newer.state_since
        await session.commit()
        assert set(await find(include_closed=True)) == {older.id, newer.id}
        # An open match wins over every closed one.
        opened = _case(org.id, "validating", NOW)
        session.add(opened)
        await session.commit()
        assert await find(include_closed=True) == [opened.id]
        assert await find() == [opened.id]
        # A ref no case names stays empty.
        assert (
            await store.case_ids_for_validation_ref(
                session, organization_id=org.id, provider="openaev", ref="other", include_closed=True
            )
            == []
        )
