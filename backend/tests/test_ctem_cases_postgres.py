"""CTEM Cases on PostgreSQL (#11545): recompute keeps the user's work, expiry reopens.

The store against the real schema: a recompute adds members to a case a user
started and leaves its state, owner and due date alone; members all closed at
source resolve it with evidence; an expired accepted risk returns to needs
attention; the accepted-risk check constraint refuses an incomplete row.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_announce, case_merge
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_store as store
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import case_history
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
KEY = "upgrade:apache/tomcat@9.0.98"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemcases", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _issue(ext: str, cve: str) -> SourceIssue:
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


async def _seed(session) -> tuple[uuid.UUID, uuid.UUID]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(
        id=uuid.uuid4(), email=f"ctem-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x"
    )
    session.add_all([org, user])
    await session.flush()
    return org.id, user.id


@pytest.fixture(autouse=True)
def _gate_opens_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope gate decides ``case`` on every source signal: these tests are about the case store (#1529)."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def evaluate(db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


async def _members(session, case: CtemCase) -> dict[str, bool]:
    """The source issue members of *case*; the signals the issues recorded are members too, left out here."""
    rows = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars()
    return {f"{r.source}:{r.external_id}": r.open for r in rows if r.source != "signal"}


async def test_recompute_keeps_state_owner_and_due_date_and_resolves_when_all_closed():
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        counts = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_issue("v1", "CVE-1")], now=NOW
        )
        assert counts == {
            "created": 1,
            "updated": 0,
            "resolved": 0,
            "reopened": 0,
            "signals": 1,
            "no_known_fix": 0,
            "not_affected": 0,
        }
        case = (await session.execute(select(CtemCase))).scalar_one()
        due = NOW + timedelta(days=14)
        await store.update_case(
            session,
            case,
            actor=str(owner_id),
            actor_kind="user",
            state="remediating",
            owner_user_id=owner_id,
            due_at=due,
            now=NOW,
        )
        await session.commit()

        counts = await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_issue("v1", "CVE-1"), _issue("v2", "CVE-2")],
            now=NOW + timedelta(hours=1),
        )
        await session.commit()
        assert counts["updated"] == 1 and counts["created"] == 0
        await session.refresh(case)
        assert (case.state, case.owner_user_id, case.due_at) == ("remediating", owner_id, due)
        assert await _members(session, case) == {"opencti:v1": True, "opencti:v2": True}

        counts = await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[],
            closed=["opencti:v1", "opencti:v2"],
            now=NOW + timedelta(hours=2),
        )
        await session.commit()
        await session.refresh(case)
        assert counts["resolved"] == 1 and case.state == "resolved"
        assert case.owner_user_id == owner_id
        last = (
            (
                await session.execute(
                    select(CtemCaseEvent).where(CtemCaseEvent.kind == "state").order_by(CtemCaseEvent.at.desc())
                )
            )
            .scalars()
            .first()
        )
        assert last.evidence == close_reasons.CLOSED_AT_SOURCE and last.actor == SYSTEM_ACTOR
        assert await _members(session, case) == {"opencti:v1": False, "opencti:v2": False}


async def test_an_expired_acceptance_returns_to_new():
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_issue("v1", "CVE-1")], now=NOW
        )
        case = (await session.execute(select(CtemCase))).scalar_one()
        await store.update_case(
            session,
            case,
            actor=str(owner_id),
            actor_kind="user",
            state="accepted_risk",
            owner_user_id=owner_id,
            reason="compensating control",
            accepted_until=NOW + timedelta(days=7),
            now=NOW,
        )
        await session.commit()
        assert await store.expire_acceptances(session, now=NOW + timedelta(days=6)) == 0
        assert await store.expire_acceptances(session, now=NOW + timedelta(days=7)) == 1
        await session.commit()
        await session.refresh(case)
        assert (case.state, case.accepted_reason, case.owner_user_id) == (
            "new",
            "compensating control",
            owner_id,
        )


async def test_a_manual_split_pins_its_issues_through_recompute():
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _issue("v2", "CVE-2")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        source = (await session.execute(select(CtemCase))).scalar_one()
        manual = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat on the DMZ",
            member_ids=["opencti:v2"],
            visible={"opencti:v1", "opencti:v2"},
            actor=str(owner_id),
            now=NOW,
        )
        await session.commit()
        assert await _members(session, source) == {"opencti:v1": True}
        assert await _members(session, manual) == {"opencti:v2": True} and manual.pinned_issues == ["opencti:v2"]

        counts = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW + timedelta(hours=1)
        )
        await session.commit()
        assert counts["created"] == 0
        await session.refresh(manual)
        assert await _members(session, source) == {"opencti:v1": True}
        assert await _members(session, manual) == {"opencti:v2": True} and manual.state == "new"
        with pytest.raises(rules.CaseRuleError):
            await store.create_manual_case(
                session,
                organization_id=org_id,
                vertical="cyber",
                title="x",
                member_ids=["opencti:nope"],
                visible={"opencti:nope"},
                actor=str(owner_id),
            )


async def test_two_users_with_different_visibility_share_cases_and_see_only_their_issues():
    """#11613: Alice sees CVE-1 and CVE-2 in OpenCTI, Bob only CVE-1 (another group, other markings).

    One shared case. Bob's recompute (he cannot see CVE-2) neither closes nor
    shrinks it; rendered for Bob, CVE-2 is a bare Restricted row; Carol (sees neither) does not see the case or
    its count; Bob cannot split CVE-2 out; nothing of the source is stored. Since #1930
    Bob's detail aggregates are unknown (null with aggregates_restricted), never the
    CVE-1-only figures a reader takes for the case's.
    """
    from app.services.ctem.reporting import cases_view as view_of

    def _view(*issues: SourceIssue) -> view_of.ViewerView:
        return view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})

    one = _issue("v1", "CVE-1")
    two = SourceIssue(
        source="opencti",
        external_id="v2",
        name="CVE-2",
        cve="CVE-2",
        product="Tomcat",
        vendor="Apache",
        fixed_version="9.0.98",
        cvss=10.0,
        kev=True,
        assets=("secret-host",),
    )
    alice, bob, carol = _view(one, two), _view(one), _view()
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=[one, two], now=NOW)
        await session.commit()
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[one], now=NOW + timedelta(hours=1)
        )
        await session.commit()

        (stored,) = await store.list_cases(session, organization_id=org_id, vertical="cyber")
        case, rows = stored
        assert case.state == "new"
        issue_rows = {f"{r.source}:{r.external_id}": r.open for r in rows if r.source != "signal"}
        assert issue_rows == {"opencti:v1": True, "opencti:v2": True}
        # Nothing of the source in the database: no name, score, asset or count column.
        for table in (CtemCase.__table__, CtemCaseIssue.__table__):
            assert not {"name", "cvss", "epss", "kev", "assets", "issue_count", "priority"} & set(table.c.keys())

        # Each viewer sees the source signals of the issues they see (#1529), the rule of viewer_view.
        alice = replace(alice, signals=await view_of.source_signal_members(session, set(alice.issues)))
        bob = replace(bob, signals=await view_of.source_signal_members(session, set(bob.issues)))
        assert len(alice.signals) == 2 and len(bob.signals) == 1
        case_id, rows, events = await store.get_case(session, case.id, organization_id=org_id)
        for_alice = view_of.hydrate(case_id, rows, events, alice)
        for_bob = view_of.hydrate(case_id, rows, events, bob)
        assert for_alice is not None and for_bob is not None
        assert for_alice["restricted_count"] == 0 and for_alice["max_cvss"] == 10.0
        # CVE-2 and the signal it recorded are both restricted for Bob.
        assert for_bob["restricted_count"] == 2 and for_bob["members_without_details"] == 1
        assert for_bob["aggregates_restricted"] is True
        assert for_bob["max_cvss"] is None and for_bob["kev_count"] is None
        assert for_alice["aggregates_restricted"] is False and for_alice["members_without_details"] == 0
        assert {"restricted": True} in for_bob["issues"]
        assert "CVE-2" not in str(for_bob) and "secret-host" not in str(for_bob) and "opencti:v2" not in str(for_bob)
        assert view_of.hydrate(case_id, rows, events, carol) is None
        listed, counts = view_of.list_for_viewer([(case, rows)], carol)
        assert listed == [] and counts == {}
        assert view_of.owner_sees(rows, bob) and not view_of.owner_sees(rows, carol)
        with pytest.raises(rules.CaseRuleError):
            await store.create_manual_case(
                session,
                organization_id=org_id,
                vertical="cyber",
                title="steal",
                member_ids=["opencti:v2"],
                visible=set(bob.open_ids),
                actor="bob",
            )


def _other(ext: str, cve: str) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ext,
        name=cve,
        cve=cve,
        product="OpenSSL",
        vendor="OpenSSL",
        fixed_version="3.0.15",
    )


async def test_a_manual_merge_keeps_the_survivor_and_maps_every_key_through_recompute():
    """S5c: the survivor keeps state, owner and due date, takes the keys, members and history."""
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _other("o1", "CVE-9")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        cases = {c.title: c for c in (await session.execute(select(CtemCase))).scalars()}
        assert len(cases) == 2
        target, merged = sorted(cases.values(), key=lambda c: "Tomcat" not in c.title)
        merged_id, merged_keys = merged.id, list(merged.keys)
        # #3112: the merged case's managed ticket survives the merge with its sync record.
        merged.tickets = [
            {"integration": "i", "key": "ITS-7", "status": "open", "at": NOW.isoformat(), "sync": {"state": "in_sync"}}
        ]
        await store.update_case(
            session,
            target,
            actor=str(owner_id),
            actor_kind="user",
            state="remediating",
            owner_user_id=owner_id,
            now=NOW,
        )
        await session.commit()

        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=target.id,
            source_ids=[merged_id],
            actor=str(owner_id),
            now=NOW,
        )
        await session.commit()
        await session.refresh(target)
        assert (target.state, target.owner_user_id) == ("remediating", owner_id)
        assert set(target.keys) == {KEY, *merged_keys}
        assert await _members(session, target) == {"opencti:v1": True, "opencti:o1": True}
        assert (await session.get(CtemCase, merged_id)) is None
        assert [(t["key"], t["sync"]["state"]) for t in target.tickets] == [("ITS-7", "in_sync")]
        kinds = [
            e.kind
            for e in (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == target.id))).scalars()
        ]
        assert kinds.count("created") == 2 and "merge" in kinds

        counts = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW + timedelta(hours=1)
        )
        await session.commit()
        assert counts["created"] == 0
        assert len((await session.execute(select(CtemCase))).scalars().all()) == 1
        with pytest.raises(rules.CaseRuleError):
            await case_merge.merge_cases(
                session,
                organization_id=org_id,
                vertical="cyber",
                target_id=target.id,
                source_ids=[target.id],
                actor=str(owner_id),
            )


async def test_a_merged_id_finds_its_survivor_by_id_and_prefix() -> None:
    """#2289: the merge event names the survivor of a merged id; a never-merged id finds none."""
    from app.services.ctem.cases import case_run_start as run_start

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _other("o1", "CVE-9")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        await session.commit()
        target, merged = sorted(
            (await session.execute(select(CtemCase))).scalars(), key=lambda c: "Tomcat" not in c.title
        )
        target_id, merged_id = target.id, merged.id
        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=target_id,
            source_ids=[merged_id],
            actor="agent-1",
            now=NOW,
        )
        await session.commit()
        found = await store.merged_into(session, merged_id, organization_id=org_id)
        assert found is not None and (found.survivor_id, found.actor) == (target_id, "agent-1")
        assert (await store.merged_into(session, merged_id, organization_id=None)) == found
        assert await store.merged_into(session, merged_id, organization_id=uuid.uuid4()) is None
        assert await store.merged_into(session, uuid.uuid4(), organization_id=org_id) is None
        by_prefix = await store.merged_with_prefix(session, str(merged_id)[:8], organization_id=org_id)
        assert [m.case_id for m in by_prefix] == [merged_id]
        start = await run_start.case_start(session, merged_id)
        assert start.proceed and start.context[run_start.MERGED_INTO_KEY]["case_id"] == str(target_id)
        assert not (await run_start.case_start(session, uuid.uuid4())).proceed
        assert (await run_start.case_start(session, target_id)).context == {}


async def test_a_merged_duplicate_never_comes_back_and_the_survivor_keeps_its_sla() -> None:
    """#2037: merge, then two recompute passes: no new case, no ctem_case.opened, the SLA of the survivor kept."""
    from app.services.ctem.cases import case_topics
    from app.services.ctem.scoping import pending_events

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _other("o1", "CVE-9")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        await session.commit()
        target, merged = sorted(
            (await session.execute(select(CtemCase))).scalars(), key=lambda c: "Tomcat" not in c.title
        )
        sla, target_id = target.sla_due_at, target.id
        await case_merge.merge_cases(
            session,
            organization_id=org_id,
            vertical="cyber",
            target_id=target_id,
            source_ids=[merged.id],
            actor="agent-1",
            now=NOW,
        )
        await session.commit()
        for hours in (1, 2):
            events = pending_events.PendingEvents()
            counts = await store.apply_recompute(
                session,
                organization_id=org_id,
                vertical="cyber",
                issues=issues,
                events=events,
                now=NOW + timedelta(hours=hours),
            )
            await session.commit()
            assert counts["created"] == 0 and case_topics.CASE_OPENED not in _names(events)
        (survivor,) = (await session.execute(select(CtemCase))).scalars().all()
        assert survivor.id == target_id and survivor.sla_due_at == sla
        merge = (
            await session.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == target_id, CtemCaseEvent.kind == "merge")
            )
        ).scalar_one()
        assert merge.actor == "agent-1"


async def test_a_vendor_less_spelling_of_an_open_case_product_opens_no_second_case() -> None:
    """#2037: MinIO under minio/minio and -/minio, same CVEs and assets: one case."""

    def _minio(ext: str, cve: str, vendor: str | None, product: str) -> SourceIssue:
        return SourceIssue(
            source="opencti", external_id=ext, name=cve, cve=cve, product=product, vendor=vendor, cvss=9.8
        )

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        first = [_minio("m1", "CVE-2023-28432", None, "minio")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=first, now=NOW)
        await session.commit()
        second = [*first, _minio("m2", "CVE-2023-28434", "MinIO", "MinIO")]
        counts = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=second, now=NOW + timedelta(hours=1)
        )
        await session.commit()
        assert counts["created"] == 0
        (case,) = (await session.execute(select(CtemCase))).scalars().all()
        assert set(case.keys) == {"upgrade:-/minio@latest", "upgrade:minio/minio@latest"}
        assert await _members(session, case) == {"opencti:m1": True, "opencti:m2": True}


def _names(events: Any) -> list[str]:
    return [name for name, _, _ in events.items]


async def test_a_reader_case_raises_its_events_once_and_takes_the_severity_of_its_priority() -> None:
    """#1206: opened on a new case, nothing on a repeat, resolved when all close, reopened after."""
    from app.services.ctem.cases import case_publish, case_topics
    from app.services.ctem.scoping import pending_events

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        events = pending_events.PendingEvents()
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_issue("v1", "CVE-1")], events=events, now=NOW
        )
        await session.commit()
        case = (await session.execute(select(CtemCase))).scalar_one()
        assert _names(events) == [case_topics.CASE_OPENED]
        assert events.items[0][1]["case_id"] == str(case.id)
        # CVSS 9.8 is critical: the scope gate's P1 and its 24 hour SLA, no human ranks it.
        assert (case.severity, case.sla_due_at) == ("P1", NOW + timedelta(hours=24))

        again = pending_events.PendingEvents()
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_issue("v1", "CVE-1")],
            events=again,
            now=NOW + timedelta(hours=1),
        )
        await session.commit()
        assert again.items == []
        assert await case_publish.announce_unannounced(session, events=again, now=NOW) == 0
        # Opened from its signal (#1529): the ``created`` event names the signal, no backfill announce.
        created = (
            await session.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "created")
            )
        ).scalar_one()
        assert (created.reason or "").startswith("signal ")

        closing = pending_events.PendingEvents()
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[],
            closed=["opencti:v1"],
            events=closing,
            now=NOW + timedelta(hours=2),
        )
        await session.commit()
        assert _names(closing) == [case_topics.CASE_RESOLVED]

        reopening = pending_events.PendingEvents()
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_issue("v1", "CVE-1")],
            events=reopening,
            now=NOW + timedelta(hours=3),
        )
        await session.commit()
        assert _names(reopening) == [case_topics.CASE_REOPENED]
        announced = (
            await session.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == case_announce.ANNOUNCED
                )
            )
        ).scalars()
        assert list(announced) == []


async def test_a_lower_priority_read_never_relaxes_the_severity() -> None:
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        low = SourceIssue(
            source="opencti", external_id="v1", name="CVE-1", product="Tomcat", vendor="Apache", fixed_version="9.0.98"
        )
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=[low], now=NOW)
        await session.commit()
        case = (await session.execute(select(CtemCase))).scalar_one()
        assert (case.severity, case.sla_due_at) == ("P3", NOW + timedelta(hours=720))
        await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[low, _issue("v2", "CVE-2")], now=NOW
        )
        await session.commit()
        await session.refresh(case)
        assert (case.severity, case.sla_due_at) == ("P1", NOW + timedelta(hours=24))
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=[low], now=NOW)
        await session.commit()
        await session.refresh(case)
        assert case.severity == "P1"


async def test_the_backfill_announces_every_open_case_once() -> None:
    """#1206: cases written before their own event raise ctem_case.opened once on the sweep, never twice."""
    from app.services.ctem.cases import case_publish, case_topics
    from app.services.ctem.scoping import pending_events

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        # Written by a source read without events: what every case of a build before #1206 looks like.
        for title, label, state in (
            ("Upgrade Tomcat", "Apache Tomcat", "new"),
            ("Upgrade nginx", "F5 nginx", "resolved"),
        ):
            session.add(
                CtemCase(
                    organization_id=org_id,
                    vertical="cyber",
                    title=title,
                    remediation_kind="upgrade",
                    product_label=label,
                    keys=[f"upgrade:-/{label.lower()}@latest"],
                    pinned_issues=[],
                    state=state,
                    state_since=NOW,
                )
            )
        await session.commit()
        cases = (await session.execute(select(CtemCase))).scalars().all()
        resolved = next(c for c in cases if c.state == "resolved")

        first = pending_events.PendingEvents()
        assert await case_publish.announce_unannounced(session, events=first, now=NOW) == 1
        await session.commit()
        assert _names(first) == [case_topics.CASE_OPENED]
        assert first.items[0][1]["case_id"] != str(resolved.id)

        second = pending_events.PendingEvents()
        assert await case_publish.announce_unannounced(session, events=second, now=NOW) == 0
        assert second.items == []
        assert await case_publish.announce_unannounced(session, events=None, now=NOW) == 0


async def test_a_source_read_records_one_signal_per_issue_and_opens_the_case_from_it() -> None:
    """#1529: the case of a source read opens from its signal; a second read adds no signal and no case."""
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _issue("v2", "CVE-2")]
        first = await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        await session.commit()
        again = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW + timedelta(hours=1)
        )
        await session.commit()
        assert (first["created"], first["signals"]) == (1, 2)
        assert (again["created"], again["signals"]) == (0, 0)
        case = (await session.execute(select(CtemCase))).scalar_one()
        assert case.trigger_path == "new_vulnerability" and case.keys == [KEY]
        signals = (await session.execute(select(CtemSignal))).scalars().all()
        assert {s.source_external_id for s in signals} == {"v1", "v2"}
        assert all(s.case_id == case.id and s.state == "case_opened" for s in signals)
        assert {s.seen_count for s in signals} == {2}
        rows = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
        assert {f"{r.source}:{r.external_id}" for r in rows} == {
            "opencti:v1",
            "opencti:v2",
            *(f"signal:{s.id}" for s in signals),
        }
        events = (await session.execute(select(CtemCaseEvent))).scalars().all()
        created = [e for e in events if e.kind == "created"]
        assert len(created) == 1 and (created[0].reason or "").startswith("signal ")
        assert not [e for e in events if e.reason == "source read"]


async def test_a_source_signal_the_gate_keeps_out_opens_no_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1529: a watchlisted source signal stays a signal; no case, no member."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def watch(db: Any, row: CtemSignal, **_: Any) -> None:
        row.state = "watchlist"
        row.decision = {"outcome": "watchlist", "state": "watchlist"}

    monkeypatch.setattr(gate_store, "evaluate", watch)
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        counts = await store.apply_recompute(
            session, organization_id=org_id, vertical="cyber", issues=[_issue("v1", "CVE-1")], now=NOW
        )
        await session.commit()
        assert (counts["created"], counts["signals"]) == (0, 1)
        assert (await session.execute(select(CtemCase))).scalars().all() == []
        (signal,) = (await session.execute(select(CtemSignal))).scalars().all()
        assert (signal.state, signal.case_id, signal.trigger_path) == ("watchlist", None, "new_vulnerability")


async def test_a_manual_split_announces_the_new_case() -> None:
    from app.services.ctem.cases import case_topics
    from app.services.ctem.scoping import pending_events

    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _issue("v2", "CVE-2")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        events = pending_events.PendingEvents()
        manual = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat on the DMZ",
            member_ids=["opencti:v2"],
            visible={"opencti:v1", "opencti:v2"},
            actor=str(owner_id),
            events=events,
            now=NOW,
        )
        await session.commit()
        assert _names(events) == [case_topics.CASE_OPENED]
        assert events.items[0][1]["case_id"] == str(manual.id)


async def test_a_manual_split_inherits_the_source_loop_context_unless_told_not_to() -> None:
    """#3111: the split case carries the source's package, review, scenario and ticket; inherit=false nothing."""
    from app.services.ctem.cases import case_facts, review_gate
    from app.services.ctem.cases.case_split_inherit import REVIEW_GATE, Inheritance

    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        issues = [_issue("v1", "CVE-1"), _issue("v2", "CVE-2"), _issue("v3", "CVE-3")]
        await store.apply_recompute(session, organization_id=org_id, vertical="cyber", issues=issues, now=NOW)
        source = (await session.execute(select(CtemCase))).scalar_one()
        ticket = {
            "integration": "jira",
            "key": "SEC-1",
            "status": "open",
            "at": NOW.isoformat(),
            "sync": {"state": "synced"},
        }
        source.tickets = [ticket]
        page = "https://opencti.example/dashboard/analyses/groupings/grouping--1"
        session.add_all(
            [
                CtemCaseEvent(
                    case_id=source.id,
                    actor="system",
                    kind="gate",
                    at=NOW - timedelta(minutes=5),
                    from_value=REVIEW_GATE,
                    to_value="passed_automatically",
                ),
                CtemCaseEvent(
                    case_id=source.id,
                    actor="system",
                    kind="threat_package",
                    at=NOW - timedelta(minutes=4),
                    to_value="grouping--1",
                    reason="Tomcat",
                    evidence=page,
                ),
                CtemCaseEvent(
                    case_id=source.id,
                    actor="system",
                    kind="scenario",
                    at=NOW - timedelta(minutes=3),
                    from_value="2/2",
                    to_value="scn-1",
                    reason="Tomcat check",
                ),
            ]
        )
        await session.flush()
        report = Inheritance()
        manual = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="DMZ",
            member_ids=["opencti:v2"],
            visible={"opencti:v1", "opencti:v2", "opencti:v3"},
            actor=str(owner_id),
            now=NOW,
            report=report,
        )
        bare = await store.create_manual_case(
            session,
            organization_id=org_id,
            vertical="cyber",
            title="Lab",
            member_ids=["opencti:v3"],
            visible={"opencti:v1", "opencti:v2", "opencti:v3"},
            actor=str(owner_id),
            now=NOW,
            inherit=False,
        )
        await session.commit()
        history = await case_history.events_of(session, [source.id, manual.id, bare.id])
        assert {"threat_package", "scenario", "ticket"} <= set(report.inherited) and report.not_inherited == []
        assert (case_facts.threat_package_of(history[manual.id]) or {})["url"] == page
        assert review_gate.review_outcome(history[manual.id]) == review_gate.REVIEW_APPROVED
        assert manual.tickets == [ticket] and source.tickets == [ticket]
        assert (case_facts.threat_package_of(history[source.id]) or {})["url"] == page
        assert bare.tickets == [] and case_facts.threat_package_of(history[bare.id]) is None
        assert {e.kind for e in history[bare.id]} <= {"created", "announced"}


async def test_the_openaev_identity_remap_keeps_the_case_merges_duplicates_and_retires_the_rest():
    """OpenAEV #9233 re-keyed every finding (xtm-one #1994): the case keeps its row, owner and history."""
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        case = CtemCase(
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat",
            remediation_kind="upgrade",
            keys=[KEY],
            pinned_issues=["openaev:o1"],
            state="remediating",
            owner_user_id=owner_id,
        )
        session.add(case)
        await session.flush()
        session.add_all(
            [
                CtemCaseIssue(case_id=case.id, source="openaev", external_id="o1", open=True),
                CtemCaseIssue(case_id=case.id, source="openaev", external_id="o2", open=False),
                # The new id of o2 joined since the OpenAEV deploy: a duplicate.
                CtemCaseIssue(case_id=case.id, source="openaev", external_id="n2", open=True),
                CtemCaseIssue(case_id=case.id, source="openaev", external_id="o3", open=True),
                CtemCaseIssue(case_id=case.id, source="opencti", external_id="v1", open=True),
            ]
        )
        await session.flush()
        first_row = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.external_id == "o1"))).scalar_one()

        counts = await store.remap_members(
            session,
            organization_id=org_id,
            vertical="cyber",
            remap={"openaev:o1": "openaev:n1", "openaev:o2": "openaev:n2", "openaev:o3": None},
            retired_line="Replaced by OpenAEV finding identity migration",
            now=NOW,
        )
        await session.commit()

        assert counts == {"remapped": 1, "merged": 1, "retired": 1, "resolved": 0}
        assert await _members(session, case) == {"openaev:n1": True, "openaev:n2": True, "opencti:v1": True}
        moved = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.external_id == "n1"))).scalar_one()
        assert moved.id == first_row.id  # the same row: nothing of the case is lost
        await session.refresh(case)
        assert case.state == "remediating" and case.owner_user_id == owner_id
        assert case.pinned_issues == ["openaev:n1"]
        notes = (
            (
                await session.execute(
                    select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "note")
                )
            )
            .scalars()
            .all()
        )
        retired = [e for e in notes if e.issue == "openaev:o3"]
        assert [e.reason for e in retired] == ["Replaced by OpenAEV finding identity migration"]
        assert {(e.from_value, e.to_value) for e in notes if e.from_value} == {
            ("openaev:o1", "openaev:n1"),
            ("openaev:o2", "openaev:n2"),
        }

        # A second pass with the same answer finds nothing left to move.
        again = await store.remap_members(
            session,
            organization_id=org_id,
            vertical="cyber",
            remap={"openaev:o1": "openaev:n1", "openaev:o3": None},
            retired_line="Replaced by OpenAEV finding identity migration",
            now=NOW,
        )
        assert again == {"remapped": 0, "merged": 0, "retired": 0, "resolved": 0}


async def test_a_case_whose_members_were_all_retired_resolves_instead_of_staying_open_empty() -> None:
    """No member left for a recompute to resolve: the retirement resolves the case (xtm-one #2011 review)."""
    async with _database() as sessions, sessions() as session:
        org_id, owner_id = await _seed(session)
        emptied = CtemCase(
            organization_id=org_id,
            vertical="cyber",
            title="Tomcat",
            remediation_kind="upgrade",
            keys=[KEY],
            state="remediating",
            owner_user_id=owner_id,
        )
        kept = CtemCase(
            organization_id=org_id,
            vertical="cyber",
            title="Nginx",
            remediation_kind="upgrade",
            keys=["other"],
            state="new",
            owner_user_id=owner_id,
        )
        session.add_all([emptied, kept])
        await session.flush()
        session.add_all(
            [
                CtemCaseIssue(case_id=emptied.id, source="openaev", external_id="o1", open=True),
                CtemCaseIssue(case_id=emptied.id, source="openaev", external_id="o2", open=False),
                CtemCaseIssue(case_id=kept.id, source="openaev", external_id="o3", open=True),
                CtemCaseIssue(case_id=kept.id, source="opencti", external_id="v1", open=True),
            ]
        )
        await session.flush()

        counts = await store.remap_members(
            session,
            organization_id=org_id,
            vertical="cyber",
            remap={"openaev:o1": None, "openaev:o2": None, "openaev:o3": None},
            retired_line="Replaced by OpenAEV finding identity migration",
            now=NOW,
        )
        await session.commit()

        assert counts == {"remapped": 0, "merged": 0, "retired": 3, "resolved": 1}
        await session.refresh(emptied)
        await session.refresh(kept)
        assert emptied.state == "resolved" and emptied.owner_user_id == owner_id
        assert kept.state == "new" and await _members(session, kept) == {"opencti:v1": True}
        states = (
            (
                await session.execute(
                    select(CtemCaseEvent).where(CtemCaseEvent.case_id == emptied.id, CtemCaseEvent.kind == "state")
                )
            )
            .scalars()
            .all()
        )
        assert [(e.from_value, e.to_value, e.evidence) for e in states] == [
            ("remediating", "resolved", "Replaced by OpenAEV finding identity migration")
        ]


async def test_the_schema_refuses_an_incomplete_accepted_risk():
    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        session.add(
            CtemCase(
                organization_id=org_id,
                vertical="cyber",
                title="t",
                remediation_kind="upgrade",
                keys=[KEY],
                pinned_issues=[],
                state="accepted_risk",
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()


async def test_recompute_reads_of_the_history_what_the_whole_history_says() -> None:
    """#6299: the newest ``versions`` record and the closure in force, without every event of every case."""
    from app.services.ctem.assets import case_version_history as version_history

    async with _database() as sessions, sessions() as session:
        org_id, _ = await _seed(session)
        await store.apply_recompute(
            session,
            organization_id=org_id,
            vertical="cyber",
            issues=[_issue("v1", "CVE-1"), replace(_issue("v2", "CVE-2"), product="Struts", fixed_version="6.4.0")],
            now=NOW,
        )
        cases = list((await session.execute(select(CtemCase).order_by(CtemCase.title))).scalars())
        assert len(cases) == 2
        closed, live = cases
        closed.state, closed.resolution_kind = "resolved", "fixed"

        def event(case: CtemCase, kind: str, minutes: int, **fields: Any) -> CtemCaseEvent:
            return CtemCaseEvent(
                case_id=case.id, actor="system", kind=kind, at=NOW + timedelta(minutes=minutes), **fields
            )

        for case in cases:
            session.add_all(
                [
                    event(case, "versions", 1, to_value="old", evidence='{"devices": {"a": {}}}'),
                    event(case, "versions", 9, to_value="new", evidence='{"devices": {"b": {}}}'),
                    event(case, "note", 10, reason="a long note"),
                    event(case, "state", 2, to_value="resolved", evidence="ticket SEC-1"),
                    event(case, "state", 3, to_value="new"),
                    event(case, "state", 4, to_value="resolved", evidence="ticket SEC-2"),
                ]
            )
        await session.flush()

        whole = await case_history.events_of(session, [c.id for c in cases])
        read = await store._recompute_history(session, cases)
        for case in cases:
            newest, expected = version_history.latest(read[case.id]), version_history.latest(whole[case.id])
            assert newest is not None and expected is not None and newest.evidence == expected.evidence
        assert store._decided_closures({closed.id: read[closed.id]}) == {closed.id: "ticket SEC-2"}
        assert store._decided_closures({closed.id: whole[closed.id]}) == {closed.id: "ticket SEC-2"}
        # One record and the closures of a resolved case, the record alone of another: never a note, never an ORM row.
        assert [r.kind for r in read[closed.id]] == ["versions", "state", "state"]
        assert [r.kind for r in read[live.id]] == ["versions"]
        assert not any(isinstance(r, CtemCaseEvent) for rows in read.values() for r in rows)
