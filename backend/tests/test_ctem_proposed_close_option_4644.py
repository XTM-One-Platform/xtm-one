"""#4644: a close the vulnerability-policy backfill, the re-scope sweep or the OpenAEV finding-class repair
proposes to a person-held gate is the recommended option of the open decision, not a history note alone.

Under full gates (#3802) the case still closes only on the person's answer: the open ``ctem:remediation``
decision gets the recommended "Close: ..." option and its ``proposed_close`` payload, answering it resolves
the case ``not_relevant`` in one step, and a second run adds nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.repairs import openaev_finding_class_repair as repair
from app.services.ctem.repairs import scope_gate_backfill as backfill
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
ASK = {
    "question": "Approve the remediation of this case?",
    "context": "The case waits for a person.",
    "options": [
        {"key": "act_now", "label": "Remediate now"},
        {"key": "defer", "label": "Defer"},
        {"key": "accept_risk", "label": "Accept the risk"},
    ],
    "recommendation": "act_now",
}
#: CVSS 9.3, EPSS 0.00267 against epss_min 0.05, no KEV: below the vulnerability policy.
_BELOW = gate.Decision(
    outcome="watchlist",
    reason="score_below_policy",
    severity=None,
    record={
        "outcome": "watchlist",
        "reason_code": "score_below_policy",
        "policy_checks": [{"rule": "epss_min", "value": 0.00267, "threshold": 0.05, "passed": False}],
    },
)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemcloseoption", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _seed(sessions: async_sessionmaker[AsyncSession], *, path: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An organization, one waiting_decision case with one signal member and its open remediation decision."""
    async with sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Fix the dependency",
            remediation_kind="manual",
            keys=["manual:dependency/lodash"],
            pinned_issues=[],
            state="waiting_decision",
            trigger_path=path,
            validations=[],
        )
        session.add(case)
        await session.flush()
        signal = CtemSignal(
            organization_id=org.id,
            trigger_path=path,
            lens="inside",
            source_provider="github",
            subject_kind="software",
            subject_ref="lodash",
            dedupe_key=f"{path}:github:{uuid.uuid4().hex}",
            state="case_opened",
            case_id=case.id,
            evidence={"repository": "acme/portal"},
            recorded_via="listener",
            recorded_by="system",
        )
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        item = WorkItem(
            title="Approve the remediation",
            correlation_key=f"ctem:remediation:{case.id}",
            status="blocked",
            needs_human=True,
            ask=dict(ASK),
            payload={},
        )
        session.add(item)
        await session.commit()
        return org.id, case.id, item.id


def _holds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def held(_db: object, _case: object) -> bool:
        return True

    monkeypatch.setattr(retire, "_gate_holds", held)


def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backfill's reads, stubbed: every signal leaves on ``score_below_policy``."""

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    async def scenarios(_db: Any, *, user_id: Any, **_k: Any) -> Any:
        return gate.ScenarioIndex(note="")

    async def decide(_db: Any, _row: Any, **_k: Any) -> Any:
        return _BELOW

    monkeypatch.setattr(store, "_profile", none)
    monkeypatch.setattr(store, "_primary_assets", none)
    monkeypatch.setattr(store, "prepare_cve_reads", none)
    monkeypatch.setattr(store, "read_scenarios", scenarios)
    monkeypatch.setattr(backfill, "_decide", decide)


async def _proposed_notes(session: AsyncSession, case_id: uuid.UUID) -> list[str]:
    rows = await session.execute(
        select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note")
    )
    return [r for r in rows.scalars().all() if r and r.startswith(retire.PROPOSED_CLOSE)]


async def _assert_close_offered(
    sessions: async_sessionmaker[AsyncSession], case_id: uuid.UUID, item_id: uuid.UUID, *, evidence: str
) -> None:
    async with sessions() as session:
        case = await session.get(CtemCase, case_id)
        assert case is not None and case.state == "waiting_decision"
        item = await session.get(WorkItem, item_id)
        assert item is not None and item.status == "blocked" and item.needs_human is True
        keys = [o["key"] for o in item.ask["options"]]
        assert keys.count(retire.PROPOSED_CLOSE_OPTION) == 1
        assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
        close = next(o for o in item.ask["options"] if o["key"] == retire.PROPOSED_CLOSE_OPTION)
        assert close["label"].startswith("Close: ")
        proposed = item.payload[retire.PROPOSED_CLOSE_PAYLOAD]
        assert proposed["evidence"] == evidence and proposed["resolution"] == "not_relevant"
        assert len(await _proposed_notes(session, case_id)) == 1


async def _answer_closes(sessions: async_sessionmaker[AsyncSession], case_id: uuid.UUID, item_id: uuid.UUID) -> None:
    async with sessions() as session:
        item = await session.get(WorkItem, item_id)
        events = pending_events.PendingEvents()
        assert await retire.apply_proposed_close(session, item, answered_by="ana", now=NOW, events=events)
        await session.commit()
    async with sessions() as session:
        case = await session.get(CtemCase, case_id)
        assert case is not None and case.state == "resolved" and case.resolution_kind == "not_relevant"
        answered = await session.get(WorkItem, item_id)
        assert answered is not None and answered.status == "done"


@pytest.mark.integration
async def test_the_backfill_offers_the_close_recommended_and_the_answer_resolves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch)
    _policy(monkeypatch)
    async with _database() as sessions:
        org, case_id, item_id = await _seed(sessions, path="code_flaw")
        for run in range(2):
            async with sessions() as session:
                out = await backfill.apply(session, organization_id=org, user_id=None, now=NOW)
                await session.commit()
            assert out["close_proposed"] == 1 and out["re_decided"] == 0, run
        # The second run adds nothing: one option, one note.
        await _assert_close_offered(sessions, case_id, item_id, evidence=backfill.APPLY_LEAD)
        await _answer_closes(sessions, case_id, item_id)


@pytest.mark.integration
async def test_a_case_noted_before_the_fix_gets_the_option_at_the_next_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The legacy cases: the note an earlier boot wrote stays single, the open decision gets the option."""
    _holds(monkeypatch)
    _policy(monkeypatch)
    async with _database() as sessions:
        org, case_id, item_id = await _seed(sessions, path="code_flaw")
        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            # What the backfill wrote before #4644: the history note alone.
            assert await retire._propose_close(
                session,
                case,
                reason=f"{backfill.APPLY_LEAD}: score_below_policy",
                evidence=backfill.APPLY_LEAD,
                now=NOW,
            )
            await session.commit()
        async with sessions() as session:
            await backfill.apply(session, organization_id=org, user_id=None, now=NOW)
            await session.commit()
        async with sessions() as session:
            item = await session.get(WorkItem, item_id)
            assert item is not None and item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
            assert item.payload[retire.PROPOSED_CLOSE_PAYLOAD]["resolution"] == "not_relevant"


@pytest.mark.integration
async def test_the_rescope_proposal_offers_the_close_on_the_open_decision() -> None:
    async with _database() as sessions:
        _, case_id, item_id = await _seed(sessions, path="code_flaw")
        for _ in range(2):
            async with sessions() as session:
                case = await session.get(CtemCase, case_id)
                await rescope._propose_close(
                    session,
                    case,
                    reason=f"{rescope.EVIDENCE_LEAD}: no longer holds: out_of_scope",
                    resolution=rescope.close_resolution("out_of_scope"),
                    now=NOW,
                )
                await session.commit()
        await _assert_close_offered(sessions, case_id, item_id, evidence=rescope.EVIDENCE_LEAD)
        await _answer_closes(sessions, case_id, item_id)


@pytest.mark.integration
async def test_the_finding_class_repair_offers_the_close_on_the_open_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    async with _database() as sessions:
        _, case_id, item_id = await _seed(sessions, path="proven_exploitable")
        for _ in range(2):
            async with sessions() as session:
                case = await session.get(CtemCase, case_id)
                assert await repair._close(session, case, [], ["note"], NOW) == "proposed"
                await session.commit()
        await _assert_close_offered(sessions, case_id, item_id, evidence=repair.LEAD)
        await _answer_closes(sessions, case_id, item_id)


def test_the_rescope_resolution_is_fixed_when_the_exposure_is_gone() -> None:
    assert rescope.close_resolution(rescope.EXPOSURE_GONE) == "fixed"
    assert rescope.close_resolution("out_of_scope") == "not_relevant"
