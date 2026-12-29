# SPDX-License-Identifier: Apache-2.0

"""#6863 on PostgreSQL: an address or an account seen in OpenCTI is a signal, never an exposure finding.

The deliveries go through ``note_event``: the signal and its case are as before, no finding is written. The rows older
builds stored on a signal's subject (an address, an account, a GHSA id, a CVE) are deleted by the hourly findings pass:
the counts and the list agree after it, and the rows on an asset, the Entra leaked accounts and the code scanner
secrets stay.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.entra import signals as entra_signals
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services import exposure_finding_counts as counts
from app.services import exposure_findings as ef
from app.services.ctem.cases import source_events
from app.services.ctem.scheduling import background_passes as ctem_background_passes
from app.services.ctem.signals import signal_listeners as listeners
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

OWNED = "jdoe@eu.corp.example"
OUTSIDE = "actor@mail.example"
LINKED = "known@corp.example"
GHSA = "GHSA-2222-3333-4444"
CVE = "CVE-2026-4242"
CTI = "cti-int"


@asynccontextmanager
async def _database() -> AsyncIterator[tuple[ScratchDatabase, uuid.UUID]]:
    async with scratch_database("identity6863", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            session.add(org)
            await session.flush()
            profile = {
                "owned_domains": ["corp.example"],
                "assets_exposure": [{"name": LINKED, "category": "host", "source": "manual", "external_id": "a1"}],
            }
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile=profile, source="api"))
            await session.flush()
            assert await store.ensure_built(session) == org.id
            await session.commit()
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: counts.rebuild(sync_conn.engine))
        yield db, org.id


def _observable(kind: str, value: str, number: int) -> dict[str, Any]:
    key = "value" if kind == "email-addr" else "account_login"
    return {"type": "create", "data": {"type": kind, "id": f"{kind}--{number}", key: value}}


async def _stored_as_before(
    session: AsyncSession, org: uuid.UUID, path: str, ref: str, external_id: str, *, label: str | None = None
) -> None:
    """One OpenCTI row as a build of before #5820 and #6863 wrote it: the signal's ``ref`` as the asset."""
    fields = {"external_id": external_id, "ref": ref, "label": label, "evidence": {"event": "create"}}
    row = ef.from_signal_fields(fields, asset_key=ref, trigger_path=path)
    assert row is not None
    await _record(session, org, "opencti", row, kind="listener", integration=CTI)


async def _record(
    session: AsyncSession, org: uuid.UUID, provider: str, row: ef.FindingRow, *, kind: str, integration: str
) -> None:
    done = await ef.record(
        session,
        organization_id=org,
        provider=provider,
        source_kind=kind,
        integration_id=integration,
        rows={row.asset_key: [row]},
        close_gone=False,
    )
    assert done.written == 1


async def _run_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctem_background_passes, "_exposure_retention_at", None)
    await ctem_background_passes._exposure_findings_retention(time.monotonic() + 60)


async def _listed(session: AsyncSession, org: uuid.UUID) -> set[tuple[str, str]]:
    page = await ef.list_source_findings(session, org, ef.FindingFilter(), limit=100)
    return {(str(row["source_provider"]), str(row["asset_key"])) for row in page["findings"]}


@pytest.mark.parametrize("kind", ["email-addr", "user-account"])
async def test_a_delivery_records_its_signal_and_its_case_and_no_finding(kind: str) -> None:
    async with _database() as (db, org):
        for number, address in enumerate((OWNED, OUTSIDE)):
            assert await source_events.note_event(
                "opencti", "create", _observable(kind, address, number), verified=True
            )
        async with db.sessions() as session:
            assert (await session.execute(select(func.count()).select_from(F))).scalar() == 0
            found = await session.execute(select(CtemSignal.subject_ref, CtemSignal.state, CtemSignal.case_id))
            signals = {ref: (state, case_id) for ref, state, case_id in found.all()}
            assert signals[OUTSIDE] == ("to_validate", None)
            state, case_id = signals[OWNED]
            assert state == "case_opened" and case_id is not None
            case = await session.get(CtemCase, case_id)
            # The case names the address from its signal: no finding is needed for it.
            assert case is not None and case.organization_id == org and OWNED in case.title


async def test_the_hourly_pass_deletes_the_rows_stored_on_a_subject_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as (db, org):
        async with db.sessions() as session:
            subjects = [
                ("credential_leak", OUTSIDE, "email-addr--1", OUTSIDE),
                ("credential_leak", OWNED, "user-account--1", OWNED),
                ("new_vulnerability", GHSA, "vulnerability--1", GHSA),
                ("new_vulnerability", CVE, "vulnerability--2", CVE),
                # An object OpenCTI gives no name: stored on its STIX id, with no title.
                ("new_vulnerability", "vulnerability--3", "relationship--3", None),
            ]
            for path, ref, external_id, label in subjects:
                await _stored_as_before(session, org, path, ref, external_id, label=label)
            # The same shape, on an asset the inventory holds.
            await _stored_as_before(session, org, "credential_leak", LINKED, "email-addr--9", label=LINKED)
            # An identity whose evidence names its asset, whatever the names.
            named = {
                "external_id": "email-addr--8",
                "ref": "x@corp.example",
                "label": "x@corp.example",
                "evidence": {"assets": ["x@corp.example"]},
            }
            asset = listeners.finding_asset(named, "identity")
            on_asset = ef.from_signal_fields(named, asset_key=asset, trigger_path="credential_leak")
            assert on_asset is not None
            await _record(session, org, "opencti", on_asset, kind="listener", integration=CTI)
            # An Entra leaked account, through its own mapper: the integration as asset, keyed by the account's own id
            # (#6859), named by its address.
            account = entra_signals.RiskyAccount(user_id="u-1", upn=OWNED)
            spec = entra_signals.ENTRA_RISK
            read, _keys = ef.rows_of_read(
                {"entra-int": [account.as_record("entra-int")]}, spec.fields, trigger_path=spec.trigger_path
            )
            ((entra,),) = read.values()
            assert (entra.asset_key, entra.finding_key, entra.kind) == ("entra-int", "id:entra-int:u-1", "secret")
            assert OWNED in entra.title
            await _record(session, org, "entra", entra, kind="sync", integration="entra-int")
            # Code scanners: a secret, and a GHSA finding on a repository.
            for external_id, path, ref in (("s-1", "credential_leak", "org/app AWS key"), ("g-1", "code_flaw", GHSA)):
                fields = {"external_id": external_id, "ref": ref, "label": ref, "evidence": {"repository": "org/app"}}
                scanner = ef.from_signal_fields(
                    fields, asset_key=listeners.finding_asset(fields, "code"), trigger_path=path
                )
                assert scanner is not None
                await _record(session, org, "github", scanner, kind="listener", integration="gh-int")
            await session.commit()
            # The two code scanner findings share their repository.
            assert len(await _listed(session, org)) == 9

        await _run_pass(monkeypatch)

        async with db.sessions() as session:
            kept = {
                ("opencti", LINKED),
                ("opencti", "x@corp.example"),
                ("entra", "entra-int"),
                ("github", "org/app"),
            }
            assert await _listed(session, org) == kept
            assert await ef.open_by_provider(session, org) == {"opencti": 2, "entra": 1, "github": 2}
            intake = {k: v["findings_30d"] for k, v in (await ef.intake_counts(session, org)).items()}
            assert intake == {CTI: 2, "entra-int": 1, "gh-int": 2}
            by_day = await ef.findings_by_day(session, org, since=datetime.now(UTC) - timedelta(days=2))
            per_kind: dict[tuple[str, str], int] = {}
            for row in by_day:
                key = (row["provider"], row["kind"])
                per_kind[key] = per_kind.get(key, 0) + row["count"]
            assert per_kind == {
                ("opencti", "secret"): 2,
                ("entra", "secret"): 1,
                ("github", "secret"): 1,
                ("github", "code_flaw"): 1,
            }
        # Run again: nothing left to delete.
        assert await listeners.delete_subject_findings(time.monotonic() + 60) == {}


async def test_the_rows_go_by_batches_until_the_deadline_and_never_before_their_link_was_tried() -> None:
    async with _database() as (db, org):
        async with db.sessions() as session:
            for number in range(5):
                ref = f"actor{number}@mail.example"
                await _stored_as_before(session, org, "credential_leak", ref, f"email-addr--{number}", label=ref)
            await session.commit()
        # Not tried by the linker yet: kept, so a row the inventory knows is never deleted.
        assert await listeners.delete_subject_findings(time.monotonic() + 60) == {}
        async with db.sessions() as session:
            await session.execute(update(F).values(asset_linked_at=datetime.now(UTC)))
            await session.commit()
        assert await listeners.delete_subject_findings(time.monotonic() - 1, batch=2) == {}
        assert await listeners.delete_subject_findings(time.monotonic() + 60, batch=2) == {"secret": 5}
