# SPDX-License-Identifier: Apache-2.0
"""#6750 on PostgreSQL: a signal an older version rule discarded ``version_not_affected`` is decided again.

No profile is saved after the decision, so ``recheck_parked`` owes it nothing: the version rule alone reaches it.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOT_AFFECTED = gate.VERSION_NOT_AFFECTED_CODE


def _signal(org: uuid.UUID, ref: str, decided: datetime, **row: Any) -> CtemSignal:
    decision = {
        "reason_code": row.pop("code", NOT_AFFECTED),
        "version_rule": row.pop("rule", 6609),
        "decided_at": decided.isoformat(),
        "profile_read_at": decided.isoformat(),
    }
    fields = {
        "organization_id": org,
        "trigger_path": "new_vulnerability",
        "lens": "world",
        "source_provider": "opencti",
        "subject_kind": "vulnerability",
        "subject_ref": ref,
        "dedupe_key": ref,
        "state": "discarded",
        "decision": decision,
        "recorded_via": "listener",
        "recorded_by": "system",
        "updated_at": decided,
        "gate_attempted_at": decided,
    }
    return CtemSignal(**{**fields, **row})


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    now = datetime.now(UTC)
    decided = now - timedelta(days=2)
    monkeypatch.setattr(store, "_old_rule_discards_rest", [0.0])
    monkeypatch.setattr(store, "_lookup_retry_reached", [None])
    async with scratch_database("versionrule6750", tables=ALL_TABLES, extensions=("vector",)) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.flush()
            saved = decided - timedelta(days=1)
            session.add(
                OrganizationProfileRecord(
                    organization_id=org, revision=2, profile={}, source="form", created_at=saved, updated_at=saved
                )
            )
            session.add_all(
                [
                    _signal(org, "old-rule", decided),
                    # #7110: a version above the fix of another product was discarded under the rule 6750.
                    _signal(org, "rule-6750", decided, rule=6750),
                    _signal(org, "this-rule", decided, rule=gate.VERSION_RULE),
                    _signal(org, "dismissed", decided, code=store.DISMISSED_CODE),
                    _signal(org, "rolled-back", decided, evidence={"rolled_back": "2026-12-01"}),
                    _signal(org, "held", decided, state="to_validate", code="version_not_verified"),
                ]
            )
            await session.commit()
        yield db.sessions, now


async def _run(sessions: Any, now: datetime) -> None:
    async with sessions() as session:
        await store.recheck_lookup_failed(session, now=now, deadline=time.monotonic() + 20.0)
        await session.commit()


async def _rows(sessions: Any) -> dict[str, CtemSignal]:
    async with sessions() as session:
        return {row.subject_ref: row for row in (await session.execute(select(CtemSignal))).scalars()}


async def test_the_parked_recheck_owes_it_nothing(world: Any) -> None:
    sessions, _now = world
    async with sessions() as session:
        assert await store.count_parked_owed(session) == 0


async def test_an_old_rule_discard_is_decided_again(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions, now = world
    seen: list[str] = []

    async def evaluate(_db: Any, row: Any, **_kw: Any) -> gate.Decision:
        seen.append(row.subject_ref)
        record = {"reason_code": "version_not_verified", "version_rule": gate.VERSION_RULE, "outcome": "to_validate"}
        record |= {"state": "to_validate", "reason": "the version is not verified", "reconcile": {}}
        decision = gate.Decision(outcome="to_validate", reason="", severity=None, record=record)
        row.state, row.decision = "to_validate", record
        return decision

    monkeypatch.setattr(store, "evaluate", evaluate)
    await _run(sessions, now)
    assert sorted(seen) == ["held", "old-rule", "rule-6750"]
    rows = await _rows(sessions)
    assert (rows["old-rule"].state, (rows["old-rule"].decision or {})["reason_code"]) == (
        "to_validate",
        "version_not_verified",
    )
    for untouched in ("this-rule", "dismissed", "rolled-back"):
        assert rows[untouched].state == "discarded"
    # Nothing of an older rule is left: this process looks for it again only after its rest.
    await _run(sessions, now + timedelta(days=1))
    assert not store.old_rule_discards_due()


async def test_a_discard_whose_decision_was_kept_goes_behind_the_others(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, now = world

    async def evaluate(_db: Any, _row: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "evaluate", evaluate)
    await _run(sessions, now)
    row = (await _rows(sessions))["old-rule"]
    assert (row.state, (row.decision or {})["version_rule"], row.updated_at) == ("discarded", 6609, now)
    assert store.old_rule_discards_due()
