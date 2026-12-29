"""The retired-asset close reads its candidates page by page in case order (#4335).

Before, the candidate read ended in an unordered ``.limit(PASS_BATCH)``: with more open live members
than one batch, a retired asset's member could stay outside the batch on every sweep and never close.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_asset_retire as retire
from tests.test_ctem_case_asset_retire import NOW, _database, _org, _record


async def _case_with_signal(session: Any, org: uuid.UUID, subject: str, signal_id: uuid.UUID) -> CtemCase:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=f"Restore evidence of {subject}",
        remediation_kind="close_exposure",
        keys=[f"close_exposure:asset/{subject}"],
        pinned_issues=[],
        state="waiting_decision",
        trigger_path="control_decay",
        validations=[],
    )
    session.add(case)
    await session.flush()
    session.add(
        CtemSignal(
            id=signal_id,
            organization_id=org,
            trigger_path="control_decay",
            lens="inside",
            source_provider="opencrq",
            subject_kind="asset",
            subject_ref=subject,
            dedupe_key=f"d-{uuid.uuid4().hex}",
            state="case_opened",
            case_id=case.id,
            recorded_via="listener",
            recorded_by="system",
        )
    )
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal_id), open=True))
    return case


@pytest.mark.integration
async def test_a_retired_member_past_the_first_batch_closes_in_the_same_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retire, "PASS_BATCH", 2)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            for n in range(5):
                session.add(_record(org, f"FiligranHQ/live-{n}", "active", f"live-{n}"))
                await _case_with_signal(session, org, f"FiligranHQ/live-{n}", uuid.UUID(int=n + 1))
            session.add(_record(org, "FiligranHQ/old", "inactive", "old", tags=["archived"]))
            # The retired member has the highest signal id: three batches of two ahead of it in key order.
            archived = await _case_with_signal(session, org, "FiligranHQ/old", uuid.UUID(int=99))
            await session.commit()
            archived_id = archived.id
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            assert (await session.get(CtemCase, archived_id)).state == "resolved"


@pytest.mark.integration
async def test_the_paged_pass_still_stops_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retire, "PASS_BATCH", 1)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, "FiligranHQ/old", "inactive", "old", tags=["archived"]))
            archived = await _case_with_signal(session, org, "FiligranHQ/old", uuid.UUID(int=7))
            await session.commit()
            archived_id = archived.id
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW, deadline=time.monotonic() - 1) == 0
        async with sessions() as session:
            assert (await session.get(CtemCase, archived_id)).state == "waiting_decision"
