"""CTEM cases of an archived or removed inventory asset close (ctem-autoresolve-archived-asset, #3802)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetChange, OrganizationAssetRecord
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_topics
from app.services.ctem.risks import case_events, close_reasons
from app.services.ctem.scoping import case_history, pending_events

NOW = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)


# ── the rule, pure ──────────────────────────────────────────────────────


def _read(
    name: str, *, status: str = "", tags: tuple[str, ...] = (), asset: str = "", rid: str = "r1", ext: str = ""
) -> retire.RecordRead:
    return retire.RecordRead(
        record_id=rid,
        source="openaev",
        name_key=name,
        external_key=ext,
        status=status,
        tags=tags,
        asset_id=asset,
    )


def test_an_archived_tag_retires_the_asset_as_archived_and_names_the_record() -> None:
    records = [_read("filigranhq/scred-project", status="inactive", tags=("archived",), ext="123", rid="rec-1")]
    found = retire.retired_of(["filigranhq/scred-project", "123"], records, [])
    assert set(found) == {"filigranhq/scred-project", "123"}
    assert found["123"].evidence == close_reasons.ARCHIVED
    assert found["123"].detail() == "record rec-1, source openaev, status inactive"


@pytest.mark.parametrize("status", ["inactive", "stale", "agentless"])
def test_an_activity_status_alone_never_retires_the_asset(status: str) -> None:
    """#3802: OpenAEV's asset_status says the agent is not seen, never that the asset is archived."""
    assert retire.retired_of(["host-1"], [_read("host-1", status=status)], []) == {}


def test_one_live_record_keeps_the_asset() -> None:
    records = [_read("host-1", tags=("archived",), rid="a"), _read("host-1", rid="b", status="active")]
    assert retire.retired_of(["host-1"], records, []) == {}


def test_a_live_record_of_the_same_asset_in_another_source_keeps_it() -> None:
    """#3802: the sibling is matched on the canonical asset, not on the subject's name key."""
    records = [
        _read("host-1", tags=("decommissioned",), asset="A", rid="a"),
        _read("laptop-host-1.corp", status="active", asset="A", rid="b"),
    ]
    assert retire.retired_of(["host-1"], records, []) == {}


def test_a_status_the_source_does_not_state_keeps_the_asset() -> None:
    assert retire.retired_of(["host-1"], [_read("host-1")], []) == {}


def test_a_deleted_record_retires_the_asset_as_removed_and_an_unknown_subject_stays() -> None:
    found = retire.retired_of(["gone", "never-held"], [], [("gone", "rec-9", "intune")])
    assert set(found) == {"gone"}
    assert found["gone"].evidence == retire.REMOVED
    assert found["gone"].detail() == "record rec-9, source intune, status deleted"


def test_the_subject_key_folds_case_and_whitespace_as_the_records_do() -> None:
    assert retire.subject_key("  FiligranHQ/Scred-Project ") == "filigranhq/scred-project"


# ── the pass, on PostgreSQL ─────────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemassetretire", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _record(
    org: uuid.UUID,
    name: str,
    status: str,
    external_id: str,
    *,
    source: str = "github",
    tags: list[str] | None = None,
    asset_id: uuid.UUID | None = None,
) -> OrganizationAssetRecord:
    return OrganizationAssetRecord(
        organization_id=org,
        source=source,
        external_id=external_id,
        name=name,
        name_key=retire.subject_key(name),
        category="source_code",
        asset_id=asset_id,
        fields={"name": name, "category": "source_code", "status": status, "tags": tags or []},
    )


async def _case_on(
    session: Any, org: uuid.UUID, subject: str, *, path: str = "control_decay", kind: str = "close_exposure"
) -> tuple[CtemCase, CtemSignal]:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=f"Restore evidence of {subject}",
        remediation_kind=kind,
        keys=[f"{kind}:asset/{subject}"],
        pinned_issues=[],
        state="waiting_decision",
        trigger_path=path,
        validations=[],
    )
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org,
        trigger_path=path,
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
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    return case, signal


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _gate(case_id: uuid.UUID) -> WorkItem:
    return WorkItem(
        title="Approve the remediation",
        correlation_key=f"ctem:remediation:{case_id}",
        status="open",
        needs_human=True,
    )


@pytest.mark.integration
async def test_an_archived_repository_resolves_its_case_and_names_the_record() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            record = _record(org, "FiligranHQ/scred-project", "inactive", "123", tags=["archived"])
            session.add(record)
            session.add(_record(org, "FiligranHQ/live", "active", "456"))
            archived, _ = await _case_on(session, org, "FiligranHQ/scred-project")
            live, _ = await _case_on(session, org, "FiligranHQ/live")
            await session.commit()
            ids = (archived.id, live.id, record.id)
        async with sessions() as session:
            events = pending_events.PendingEvents()
            assert await retire.close_retired_asset_cases(session, events=events, now=NOW) == 1
            await session.commit()
            assert [name for name, _, _ in events.items] == [case_topics.CASE_RESOLVED]
        async with sessions() as session:
            archived_case = await session.get(CtemCase, ids[0])
            assert archived_case.state == "resolved" and archived_case.resolution_kind == retire.RESOLUTION
            assert (await session.get(CtemCase, ids[1])).state == "waiting_decision"
            rows = (
                await session.execute(
                    select(CtemCaseEvent.kind, CtemCaseEvent.evidence, CtemCaseEvent.reason).where(
                        CtemCaseEvent.case_id == ids[0]
                    )
                )
            ).all()
            assert {(k, e) for k, e, _ in rows} >= {
                ("issue_closed", close_reasons.ARCHIVED),
                ("state", close_reasons.ARCHIVED),
            }
            # Every system close names the record id, its source and the status read (#3802).
            reasons = [r for k, _, r in rows if k in ("issue_closed", "state")]
            assert all(f"record {ids[2]}, source github, status inactive" in r for r in reasons)
            # A second pass finds nothing left to close.
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0


@pytest.mark.integration
async def test_a_blind_spot_on_an_inactive_agent_stays_open_with_its_gate() -> None:
    """#3802: OpenAEV's inactive agent is the blind spot itself, never an archived asset."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, "laptop-7", "inactive", "ep-7", source="openaev"))
            case, _ = await _case_on(session, org, "laptop-7", path="blind_spot", kind="restore_coverage")
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            await session.commit()
            assert (await session.get(CtemCase, ids[0])).state == "waiting_decision"
            item = await session.get(WorkItem, ids[1])
            assert item.status == "open" and item.needs_human is True


@pytest.mark.integration
async def test_an_inactive_agent_on_an_asset_active_in_another_source_retires_nothing() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            asset = OrganizationAsset(organization_id=org, canonical_key=uuid.uuid4().hex, name="laptop-8")
            session.add(asset)
            await session.flush()
            session.add(
                _record(org, "laptop-8", "inactive", "ep-8", source="openaev", tags=["retired"], asset_id=asset.id)
            )
            session.add(_record(org, "LAPTOP-8.corp", "active", "dev-8", source="intune", asset_id=asset.id))
            case, _ = await _case_on(session, org, "laptop-8", path="stale_asset", kind="decommission")
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            assert (await session.get(CtemCase, case_id)).state == "waiting_decision"


@pytest.mark.integration
async def test_a_removed_asset_with_a_waiting_gate_proposes_the_close_and_never_resolves() -> None:
    """#3802: under full_gates (here: no fleet resolved, fail closed) the person decides a removal (#4381)."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(
                OrganizationAssetChange(
                    organization_id=org,
                    entity="record",
                    entity_id=uuid.uuid4(),
                    op="delete",
                    before={"name": "old-ci", "source": "intune"},
                    after=None,
                )
            )
            case, _ = await _case_on(session, org, "old-ci", path="stale_asset", kind="decommission")
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        for _ in range(2):
            async with sessions() as session:
                assert await retire.close_retired_asset_cases(session, now=NOW) == 0
                await session.commit()
        async with sessions() as session:
            assert (await session.get(CtemCase, ids[0])).state == "waiting_decision"
            assert (await session.get(WorkItem, ids[1])).status == "open"
            notes = (
                (
                    await session.execute(
                        select(CtemCaseEvent.reason).where(
                            CtemCaseEvent.case_id == ids[0], CtemCaseEvent.kind == "note"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(notes) == 1 and notes[0].startswith(retire.PROPOSED_CLOSE)


@pytest.mark.integration
@pytest.mark.parametrize(("path", "state"), [("stale_asset", "resolved"), ("control_decay", "waiting_decision")])
async def test_an_asset_removed_as_unseen_ends_its_decommission_case_alone_7459(path: str, state: str) -> None:
    """#7459: the inventory did what the case asks; a case on another matter still waits for its person."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(
                OrganizationAssetChange(
                    organization_id=org,
                    entity="record",
                    entity_id=uuid.uuid4(),
                    op="delete",
                    origin="retention",
                    before={"name": "old-ci", "source": "defender"},
                    after=None,
                )
            )
            case, _ = await _case_on(session, org, "old-ci", path=path, kind="decommission")
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == int(state == "resolved")
            await session.commit()
        async with sessions() as session:
            assert (await session.get(CtemCase, ids[0])).state == state
            item = await session.get(WorkItem, ids[1])
            assert item.status == ("cancelled" if state == "resolved" else "open")
            if state == "resolved":
                assert retire.UNSEEN_CLOSE in item.result


@pytest.mark.integration
async def test_an_archived_asset_with_a_waiting_gate_resolves_and_cancels_it_4381() -> None:
    """#4381: the archive tag is the source's fact: the case resolves through the held gate (fail closed here)."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, "old-ci", "inactive", "789", tags=["archived"]))
            case, _ = await _case_on(session, org, "old-ci", path="stale_asset", kind="decommission")
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            assert (await session.get(CtemCase, ids[0])).state == "resolved"
            item = await session.get(WorkItem, ids[1])
            assert item.status == "cancelled" and item.needs_human is False
            assert retire.SOURCE_CLOSE in item.result and "status inactive" in item.result
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0


@pytest.mark.integration
async def test_an_archive_chosen_on_an_option_with_preconditions_keeps_the_case_open() -> None:
    """#2947: the archive state alone never closes a case whose chosen option names owner preconditions."""
    from app.services.ctem.decisions import remediation_decision as rd

    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, "FiligranHQ/old-ci", "inactive", "789", tags=["archived"]))
            case, _ = await _case_on(session, org, "FiligranHQ/old-ci")
            options = rd.parse_options(
                [
                    {
                        "key": "A",
                        "label": "Archive the repository",
                        "irreversible": True,
                        "preconditions": ["check no secrets are left"],
                    }
                ]
            )
            note = rd.outcome_note(rd.Decision(False, "answered by a person", chosen="A"), options)
            session.add(case_events.case_event(case.id, "system", "note", NOW, reason=note))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            await session.commit()
            assert (await session.get(CtemCase, case_id)).state == "waiting_decision"


@pytest.mark.integration
async def test_a_removed_asset_resolves_naming_the_record_and_a_subject_never_held_stays_open() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            record_id = uuid.uuid4()
            session.add(
                OrganizationAssetChange(
                    organization_id=org,
                    entity="record",
                    entity_id=record_id,
                    op="delete",
                    before={"name": "old-host.example.com", "source": "intune"},
                    after=None,
                )
            )
            removed, _ = await _case_on(session, org, "old-host.example.com")
            outside, _ = await _case_on(session, org, "shop.example.com")
            await session.commit()
            ids: tuple[Any, Any] = (removed.id, outside.id)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 1
            await session.commit()
            case = await session.get(CtemCase, ids[0])
            assert case.state == "resolved"
            assert (await session.get(CtemCase, ids[1])).state == "waiting_decision"
            reason = (
                await session.execute(
                    select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == ids[0], CtemCaseEvent.kind == "state")
                )
            ).scalar_one()
            assert reason.startswith(retire.REMOVED) and f"record {record_id}, source intune, status deleted" in reason


@pytest.mark.integration
async def test_the_heal_reopens_a_case_closed_on_an_activity_status() -> None:
    """#3802 heal: a system close 'asset archived' with no lifecycle fact reopens, its member with it."""
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, "laptop-9", "inactive", "ep-9", source="openaev"))
            session.add(_record(org, "FiligranHQ/gone", "inactive", "321", tags=["archived"]))
            wrong, wrong_signal = await _case_on(session, org, "laptop-9", path="blind_spot", kind="restore_coverage")
            right, right_signal = await _case_on(session, org, "FiligranHQ/gone")
            for case, signal in ((wrong, wrong_signal), (right, right_signal)):
                member = (
                    await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))
                ).scalar_one()
                member.open = False
                session.add(
                    case_events.case_event(
                        case.id,
                        "system",
                        "issue_closed",
                        NOW,
                        issue=f"signal:{signal.id}",
                        evidence=close_reasons.ARCHIVED,
                    )
                )
                session.add(
                    case_history.transition(case, "resolved", NOW, evidence=close_reasons.ARCHIVED, actor="system")
                )
                case.resolution_kind = retire.RESOLUTION
            await session.commit()
            ids = (wrong.id, right.id)
        async with sessions() as session:
            events = pending_events.PendingEvents()
            assert await retire.reopen_misretired_cases(session, events=events, now=NOW) == 1
            await session.commit()
            assert [name for name, _, _ in events.items] == [case_topics.CASE_REOPENED]
        async with sessions() as session:
            reopened = await session.get(CtemCase, ids[0])
            assert reopened.state == "new" and reopened.resolution_kind is None
            member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == ids[0]))).scalar_one()
            assert member.open is True
            assert (await session.get(CtemCase, ids[1])).state == "resolved"
            # Once reopened, a second heal finds nothing.
            assert await retire.reopen_misretired_cases(session, now=NOW) == 0
