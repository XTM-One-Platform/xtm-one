"""#5672: a manual split moves the keys and signals of its issues; an emptied source folds into the new case.

Before the fix ``ctem_cases_store.create_manual_case`` created the new case with no key, left the moved
issues' signals on the source and left an emptied source open with its keys, SLA and decisions, so a
new signal of the same fix joined the empty case. A merge cancelled the PIR desk draft cards of the
merged-away case, which strands the draft in OpenCTI. The boot repair folds the cases a split emptied
before the fix.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_merge
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
TOMCAT = "upgrade:apache/tomcat@9.0.98"
OPENSSL = "upgrade:openssl/openssl@3.0.15"
DRAFT_KEY = "opencti:pir-desk:approval:draft:draft-1"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemsplitfold", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _gate_opens_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope gate decides ``case`` on every source signal: these tests are about the case store."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def evaluate(db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


def _tomcat(ext: str, cve: str) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ext,
        name=cve,
        cve=cve,
        product="Tomcat",
        vendor="Apache",
        fixed_version="9.0.98",
        cvss=9.8,
    )


def _openssl(ext: str, cve: str) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ext,
        name=cve,
        cve=cve,
        product="OpenSSL",
        vendor="OpenSSL",
        fixed_version="3.0.15",
    )


async def _seed(session: Any) -> tuple[uuid.UUID, uuid.UUID]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(
        id=uuid.uuid4(), email=f"ctem-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x"
    )
    session.add_all([org, user])
    await session.flush()
    return org.id, user.id


def _draft_card(user_id: uuid.UUID, case_id: uuid.UUID) -> WorkItem:
    return WorkItem(
        user_id=user_id,
        title="Approve the PIR draft",
        correlation_key=DRAFT_KEY,
        status="blocked",
        needs_human=True,
        payload={"ctem_case_ids": [str(case_id)], "ctem_case_id": str(case_id), "pir_id": "pir-1"},
    )


async def _members(session: Any, case_id: uuid.UUID) -> dict[str, bool]:
    rows = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))).scalars()
    return {f"{r.source}:{r.external_id}": r.open for r in rows if r.source != "signal"}


async def _signal_of(session: Any, external_id: str) -> CtemSignal:
    found: CtemSignal = (
        await session.execute(select(CtemSignal).where(CtemSignal.source_external_id == external_id))
    ).scalar_one()
    return found


async def test_a_split_of_every_issue_moves_keys_and_signals_and_folds_the_source() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_tomcat("v1", "CVE-1")], now=NOW
        )
        source = (await session.execute(select(CtemCase))).scalar_one()
        source_id = source.id
        assert source.keys == [TOMCAT]
        card = _draft_card(owner_id, source_id)
        session.add(card)
        await session.commit()

        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat on the DMZ",
            member_ids=["opencti:v1"],
            visible={"opencti:v1"},
            actor=str(owner_id),
            now=NOW,
        )
        await session.commit()

        assert new.keys == [TOMCAT]
        assert await session.get(CtemCase, source_id) is None
        merge = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.kind == "merge"))).scalar_one()
        assert (merge.case_id, merge.from_value, merge.reason) == (new.id, str(source_id), store.SPLIT_FOLD_REASON)
        assert (await _signal_of(session, "v1")).case_id == new.id
        await session.refresh(card)
        assert card.status == "blocked" and card.needs_human
        payload = card.payload or {}
        assert payload["ctem_case_ids"] == [str(new.id)] and payload["ctem_case_id"] == str(new.id)

        # A new signal of the same fix joins the new case, never an empty one.
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_tomcat("v1", "CVE-1"), _tomcat("v3", "CVE-3")],
            now=NOW + timedelta(hours=3),
        )
        await session.commit()
        assert [c.id for c in (await session.execute(select(CtemCase))).scalars()] == [new.id]
        assert await _members(session, new.id) == {"opencti:v1": True, "opencti:v3": True}
        assert (await _signal_of(session, "v3")).case_id == new.id


async def test_a_full_split_with_inherited_history_holds_each_event_once() -> None:
    """#5672 review: the folded source brings its own history, so the inheritance copy writes none of it twice."""
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_tomcat("v1", "CVE-1")], now=NOW
        )
        source = (await session.execute(select(CtemCase))).scalar_one()
        source_id = source.id
        session.add_all(
            [
                CtemCaseEvent(
                    case_id=source_id,
                    actor="analyst",
                    kind="treatment_plan",
                    to_value="patch the DMZ hosts",
                    at=NOW - timedelta(hours=2),
                ),
                CtemCaseEvent(
                    case_id=source_id,
                    actor="loop",
                    kind="risk",
                    evidence='{"score": 7.5}',
                    at=NOW - timedelta(hours=1),
                ),
            ]
        )
        await session.commit()

        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat on the DMZ",
            member_ids=["opencti:v1"],
            visible={"opencti:v1"},
            actor=str(owner_id),
            now=NOW,
        )
        await session.commit()

        assert await session.get(CtemCase, source_id) is None
        rows = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == new.id))).scalars().all()
        assert [r.to_value for r in rows if r.kind == "treatment_plan"] == ["patch the DMZ hosts"]
        assert len([r for r in rows if r.kind == "risk"]) == 1


async def test_a_partial_split_leaves_the_source_its_members_and_their_keys() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_tomcat("v1", "CVE-1"), _openssl("o1", "CVE-9")],
            now=NOW,
        )
        cases = {c.keys[0]: c for c in (await session.execute(select(CtemCase))).scalars()}
        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=cases[TOMCAT].id,
            source_ids=[cases[OPENSSL].id],
            actor=str(owner_id),
            now=NOW,
        )
        await session.commit()
        source = cases[TOMCAT]
        assert set(source.keys) == {TOMCAT, OPENSSL}

        new = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="OpenSSL",
            member_ids=["opencti:o1"],
            visible={"opencti:v1", "opencti:o1"},
            actor=str(owner_id),
            now=NOW + timedelta(minutes=5),
        )
        await session.commit()
        await session.refresh(source)
        assert source.keys == [TOMCAT] and new.keys == [OPENSSL]
        assert await _members(session, source.id) == {"opencti:v1": True}
        assert await _members(session, new.id) == {"opencti:o1": True}
        assert (await _signal_of(session, "o1")).case_id == new.id
        assert (await _signal_of(session, "v1")).case_id == source.id
        signal_rows = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.source == "signal"))).scalars()
        held = {r.external_id: r.case_id for r in signal_rows}
        assert held[str((await _signal_of(session, "o1")).id)] == new.id


async def test_a_merge_hands_a_pir_desk_draft_card_to_the_survivor() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_tomcat("v1", "CVE-1"), _openssl("o1", "CVE-9")],
            now=NOW,
        )
        cases = {c.keys[0]: c for c in (await session.execute(select(CtemCase))).scalars()}
        merged, survivor = cases[OPENSSL].id, cases[TOMCAT].id
        card = _draft_card(owner_id, merged)
        gate = WorkItem(
            user_id=owner_id,
            title="gate",
            correlation_key=f"ctem:remediation:{merged}",
            status="blocked",
            needs_human=True,
        )
        session.add_all([card, gate])
        await session.commit()

        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=survivor,
            source_ids=[merged],
            actor=str(owner_id),
            now=NOW,
            actor_kind="user",
        )
        await session.commit()
        await session.refresh(card)
        await session.refresh(gate)
        assert card.status == "blocked" and card.needs_human
        payload = card.payload or {}
        assert payload["ctem_case_ids"] == [str(survivor)] and payload["ctem_case_id"] == str(survivor)
        assert f"merged into {survivor}" in (card.description or "")
        # The merged case's own decision still ends with it (#4379).
        assert gate.status == "cancelled"


async def test_the_boot_repair_folds_an_emptied_split_source_once() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org_id, _ = await _seed(session)
            emptied = CtemCase(
                organization_id=org_id,
                vertical="cyber",
                title="Patch CVE-1 on 16 devices",
                remediation_kind="patch",
                keys=["patch:vulnerability/cve-1"],
                pinned_issues=[],
                state="analyzing",
                state_since=NOW,
                severity="P1",
                sla_due_at=NOW + timedelta(days=2),
            )
            new = CtemCase(
                organization_id=org_id,
                vertical="cyber",
                title="Patch CVE-1",
                remediation_kind="manual",
                keys=[],
                pinned_issues=["signal:x"],
                state="remediating",
                state_since=NOW,
            )
            kept = CtemCase(
                organization_id=org_id,
                vertical="cyber",
                title="Still holds a device",
                remediation_kind="patch",
                keys=["patch:vulnerability/cve-2"],
                pinned_issues=[],
                state="analyzing",
                state_since=NOW,
            )
            session.add_all([emptied, new, kept])
            await session.flush()
            session.add_all(
                [
                    CtemCaseEvent(
                        case_id=emptied.id,
                        at=NOW,
                        actor="someone",
                        kind="split",
                        issue="signal:a",
                        to_value=str(new.id),
                    ),
                    CtemCaseEvent(
                        case_id=kept.id, at=NOW, actor="someone", kind="split", issue="signal:b", to_value=str(new.id)
                    ),
                    CtemCaseIssue(case_id=kept.id, source="opencti", external_id="d2", open=True),
                ]
            )
            await session.commit()
            ids = (emptied.id, new.id, kept.id)
        async with sessions() as session:
            assert await store.fold_emptied_split_sources(session, now=NOW + timedelta(hours=3)) == {"cases": 1}
            await session.commit()
        async with sessions() as session:
            assert await session.get(CtemCase, ids[0]) is None
            survivor = await session.get(CtemCase, ids[1])
            assert survivor is not None and survivor.keys == ["patch:vulnerability/cve-1"]
            assert await session.get(CtemCase, ids[2]) is not None
            assert await store.fold_emptied_split_sources(session, now=NOW + timedelta(hours=4)) == {"cases": 0}


def test_the_repair_runs_with_the_upgrade_repairs() -> None:
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    assert "ctem-split-fold-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]
