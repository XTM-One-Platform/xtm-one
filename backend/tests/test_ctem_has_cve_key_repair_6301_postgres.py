# SPDX-License-Identifier: Apache-2.0

"""#6301 on PostgreSQL: the one-off fold of the (CVE, family) ``has`` signals into one signal per CVE.

Ten signals of one CVE, one per vendor SKU (the key before #6311), fold into one signal keyed on the
CVE alone: every product kept in ``software``, ``seen_count`` summed, ``first_seen_at`` the oldest, and
the fold sent back to ``new`` to be decided again on its products. A signal in a case and one a person
dismissed are never merged away nor re-keyed. The dry run writes nothing; a second run changes nothing.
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
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.repairs import has_cve_key_repair as repair
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
CVE = "CVE-2026-145705"
CVE_KEY = f"new_vulnerability:opencti:{CVE}"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemhascvekeyrepair", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _sku(org: uuid.UUID, n: int, **kw: Any) -> CtemSignal:
    family = f"siemens simatic_ipc_model{n}"
    seen = NOW - timedelta(days=n)
    values: dict[str, Any] = {
        "organization_id": org,
        "trigger_path": "new_vulnerability",
        "lens": "inside",
        "source_provider": "opencti",
        "subject_kind": "vulnerability",
        "subject_ref": CVE,
        "dedupe_key": f"{CVE_KEY}|{family}",
        "evidence": {"software": [family], "stix_type": "relationship:has"},
        "state": "to_validate",
        "decision": {"reason_code": "version_not_verified", "outcome": "to_validate"},
        "recorded_via": "listener",
        "recorded_by": "system",
        "first_seen_at": seen,
        "last_seen_at": seen,
        "observed_at": seen,
        "seen_count": 1,
    }
    values.update(kw)
    return CtemSignal(**values)


def test_the_cve_key_drops_the_family() -> None:
    assert repair.cve_key(f"{CVE_KEY}|siemens simatic_ipc_bx-53a") == CVE_KEY
    assert repair.cve_key(CVE_KEY) is None
    assert repair.cve_key("new_vulnerability:opencti:indicator--x") is None
    assert repair.cve_key("threat:opencti:CVE-1|x") is None


async def test_ten_sku_signals_fold_into_one_cve_signal_and_held_rows_stay() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            case = CtemCase(organization_id=org.id, title="Patch", remediation_kind="upgrade", keys=["k"], state="new")
            session.add(case)
            await session.flush()
            session.add_all([_sku(org.id, n) for n in range(10)])
            session.add(_sku(org.id, 40, case_id=case.id, state="case_opened"))
            session.add(_sku(org.id, 41, state="discarded", decision={"reason_code": "dismissed_by_user"}))
            await session.commit()
            org_id = org.id
        async with sessions() as session:
            dry = await repair.repair_has_cve_keys(session, org_id, now=NOW)
            await session.commit()
        assert (dry["groups"], dry["merged"], dry["renamed"], dry["kept_held"]) == (1, 9, 1, 2)
        async with sessions() as session:
            assert len(list((await session.execute(select(CtemSignal.id))).scalars())) == 12
        async with sessions() as session:
            done = await repair.repair_has_cve_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (done["merged"], done["renamed"], done["requeued"], done["family_keys_after"]) == (9, 1, 1, 2)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert len(rows) == 3
        folded = next(r for r in rows if r.dedupe_key == CVE_KEY)
        assert folded.seen_count == 10
        assert len(folded.evidence["software"]) == 10
        assert folded.first_seen_at == NOW - timedelta(days=9) and folded.last_seen_at == NOW
        assert folded.state == "new" and folded.decision is None
        assert folded.gate_attempted_at is not None and folded.gate_attempted_at < NOW
        held = [r for r in rows if r.dedupe_key != CVE_KEY]
        assert {r.state for r in held} == {"case_opened", "discarded"}, "held signals are never merged away"
        async with sessions() as session:
            again = await repair.repair_has_cve_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (again["groups"], again["merged"], again["renamed"], again["kept_held"]) == (0, 0, 0, 2)


async def test_an_existing_cve_signal_on_another_page_is_the_target_and_keeps_its_decision_when_held() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            case = CtemCase(organization_id=org.id, title="Patch", remediation_kind="upgrade", keys=["k"], state="new")
            session.add(case)
            await session.flush()
            target = _sku(org.id, 50, dedupe_key=CVE_KEY, case_id=case.id, state="case_opened", seen_count=3)
            session.add(target)
            session.add_all([_sku(org.id, n) for n in range(5)])
            await session.commit()
            org_id, case_id = org.id, case.id
        async with sessions() as session:
            done = await repair.repair_has_cve_keys(session, org_id, dry_run=False, limit=2, now=NOW)
            await session.commit()
        assert (done["scanned"], done["groups"], done["merged"], done["renamed"], done["requeued"]) == (5, 1, 5, 0, 0)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert [r.dedupe_key for r in rows] == [CVE_KEY]
        assert rows[0].seen_count == 8
        assert rows[0].case_id == case_id and rows[0].state == "case_opened", "the case's signal keeps its case"
        assert len(rows[0].evidence["software"]) == 6
