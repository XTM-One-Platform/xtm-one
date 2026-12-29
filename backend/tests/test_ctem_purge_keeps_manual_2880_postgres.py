# SPDX-License-Identifier: Apache-2.0

"""#2880 on PostgreSQL: a purge records the manual and agent signals again and their cases come back,
lists the removed case ids, leaves no running step; a deleted case answers its tombstone by prefix;
a merge writes one audit row per merged-away case; the signals filter on a CVE id."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.audit_log import AuditLog
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.services.builtin_tools.ctem_cases import resolve_case_id
from app.services.ctem.cases import case_delete, case_merge, intake_pause
from app.services.ctem.core import redis_connection
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.signals import signal_refused as kept_store
from app.services.ctem.signals import signals as ctem_signals
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


class _Redis:
    """The keys and hashes the purge and the kept-signal store use."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.data)

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.data

    async def hset(self, key: str, field: str, value: str) -> int:
        self.data.setdefault(key, {})[field] = value
        return 1

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.data.get(key, {})

    async def hlen(self, key: str) -> int:
        return len(self.data.get(key, {}))

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.data.get(key, {}))

    async def hdel(self, key: str, field: str) -> int:
        return int(self.data.get(key, {}).pop(field, None) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    async def _nothing(*_a: Any, **_k: Any) -> Any:
        return []

    monkeypatch.setattr(redis_connection, "connect", _client)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    monkeypatch.setitem(intake_pause.LOCAL, "status", None)
    monkeypatch.setattr("app.services.ctem.cases.case_publish.publish_pending", _nothing)
    monkeypatch.setattr("app.services.ctem.core.loop_stream.publish_signal_update", _nothing)
    return fake


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctempurgemanual", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


AGENT = str(uuid.uuid4())
RUN = str(uuid.uuid4())


async def _world(session: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin")
    session.add_all([org, admin])
    await session.flush()
    case = CtemCase(organization_id=org.id, title="Upgrade Java", remediation_kind="upgrade", keys=["k:j"], state="new")
    session.add(case)
    await session.flush()
    session.add_all(
        [
            CtemSignal(
                organization_id=org.id,
                trigger_path="new_vulnerability",
                lens="world",
                source_provider="manual",
                subject_kind="software",
                subject_ref="CVE-2022-22965",
                subject_label="Spring4Shell",
                evidence={"cve": "CVE-2022-22965", "note": "seen on the build servers"},
                dedupe_key="manual-1",
                state="case_opened",
                case_id=case.id,
                recorded_via="tool",
                recorded_by=str(admin.id),
                recorded_by_agent_id=AGENT,
                recorded_by_run_id=RUN,
            ),
            # #2971: an agent recorded it through the tool under an integration it read, not under manual.
            CtemSignal(
                organization_id=org.id,
                trigger_path="new_vulnerability",
                lens="world",
                source_provider="defender",
                subject_kind="software",
                subject_ref="CVE-2026-125350",
                evidence={"source": "an inventory read by an agent"},
                dedupe_key="agent-defender-1",
                state="new",
                recorded_via="tool",
                recorded_by=str(admin.id),
                recorded_by_agent_id=AGENT,
                recorded_by_run_id=RUN,
            ),
            CtemSignal(
                organization_id=org.id,
                trigger_path="new_vulnerability",
                lens="world",
                source_provider="opencti",
                subject_kind="software",
                subject_ref="cpe:/a:vendor:product",
                evidence={"cves": ["CVE-2021-44228"]},
                dedupe_key="listener-1",
                state="confirmed",
                recorded_via="listener",
                recorded_by="system",
            ),
        ]
    )
    await session.commit()
    return {"org": org.id, "admin": admin.id, "case": case.id}


async def test_the_manual_signal_is_recorded_again_and_its_case_audited(
    redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    replayed: list[dict[str, Any]] = []

    async def _gate(db: Any, row: Any, *, created: bool) -> list[Any]:
        replayed.append(
            {
                "via": row.recorded_via,
                "by": row.recorded_by,
                "ref": row.subject_ref,
                "new": created,
                "agent": row.recorded_by_agent_id,
                "run": row.recorded_by_run_id,
            }
        )
        return []

    monkeypatch.setattr("app.services.ctem.cases.signal_admission.evaluate_after_record", _gate)
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        admin = await session.get(User, world["admin"])
        status = purge.new_status(str(uuid.uuid4()), admin, resync=False)
        done = await purge.run_job(status, world["admin"], sessions=sessions)
        assert done["state"] == "done", done["error"]
        purged = done["steps"]["purge"]
        assert purged["counts"]["manual_kept"] == 1
        assert purged["removed_case_ids"] == {"new_vulnerability": [str(world["case"])]}
        assert done["steps"]["resume"]["counts"]["manual_replayed"] == 1
        # Recorded again as it was, by the same recorder through the same intake: the gate opens its case.
        # #2971: only the manual one; the agent's defender signal went with the purge, and the replay keeps
        # the agent and the run that recorded it.
        assert replayed == [
            {
                "via": "tool",
                "by": str(world["admin"]),
                "ref": "CVE-2022-22965",
                "new": True,
                "agent": AGENT,
                "run": RUN,
            }
        ]
        session.expire_all()
        back = (await session.execute(select(CtemSignal))).scalars().all()
        assert [(s.subject_ref, s.evidence.get("note")) for s in back] == [
            ("CVE-2022-22965", "seen on the build servers")
        ]
        assert kept_store.MANUAL_KEY not in redis.data or not redis.data[kept_store.MANUAL_KEY]
        assert all(state["state"] != "running" for state in done["steps"].values())
        # The deleted case answers its tombstone, by id and by an 8-character prefix.
        found, answer = await resolve_case_id(session, str(world["case"])[:8], world["org"])
        assert found is None and "was deleted" in answer and "Upgrade Java" in answer
        assert "new_vulnerability" in answer


async def test_keep_manual_false_drops_them_and_says_how_many(redis: _Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        admin = await session.get(User, world["admin"])
        status = purge.new_status(str(uuid.uuid4()), admin, resync=False, keep_manual=False)
        done = await purge.run_job(status, world["admin"], sessions=sessions)
        assert done["state"] == "done", done["error"]
        assert done["steps"]["purge"]["counts"]["manual_dropped"] == 1
        assert "manual_replayed" not in done["steps"]["resume"]["counts"]
        assert await session.scalar(select(func.count()).select_from(CtemSignal)) == 0


async def test_a_snapshot_that_cannot_keep_stops_before_any_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _down() -> Any:
        raise ConnectionError("no redis in this test")

    monkeypatch.setattr(redis_connection, "connect", _down)
    monkeypatch.setitem(intake_pause.LOCAL, "paused", False)
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        admin = await session.get(User, world["admin"])
        done = await purge.run_job(
            purge.new_status(str(uuid.uuid4()), admin, resync=False), world["admin"], sessions=sessions
        )
        assert done["state"] == "failed" and "nothing was deleted" in done["error"]
        # The world's three signals (manual, the agent's defender one, the listener's) are all still there.
        assert await session.scalar(select(func.count()).select_from(CtemSignal)) == 3
        assert await session.scalar(select(func.count()).select_from(CtemCase)) == 1


async def test_signals_filter_on_a_cve_id_and_refuse_anything_else() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        rows, total, _ = await ctem_signals.list_signals(
            session, organization_id=world["org"], recorded_by=None, cve="cve-2021-44228"
        )
        assert total == 1 and rows[0].dedupe_key == "listener-1"
        total, _rows = await ctem_signals.count_signals(
            session, organization_id=world["org"], recorded_by=None, group_by=["state"], cve="CVE-2022-22965"
        )
        assert total == 1
        # A shorter id never matches a longer one.
        _none, total, _ = await ctem_signals.list_signals(
            session, organization_id=world["org"], recorded_by=None, cve="CVE-2021-4422"
        )
        assert total == 0
        with pytest.raises(ctem_signals.SignalError):
            await ctem_signals.list_signals(session, organization_id=world["org"], recorded_by=None, cve="log4j")


async def test_a_merge_audits_each_merged_away_case() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        admin = await session.get(User, world["admin"])
        other = CtemCase(
            organization_id=world["org"],
            title="Upgrade Java again",
            remediation_kind="upgrade",
            keys=["k:j2"],
            state="new",
        )
        session.add(other)
        await session.commit()
        await case_merge.merge_cases(
            session,
            organization_id=world["org"],
            vertical=other.vertical,
            target_id=world["case"],
            source_ids=[other.id],
            actor="agent-1",
            reason="same fix",
            audit_user=admin,
        )
        await session.commit()
        rows = (await session.execute(select(AuditLog).where(AuditLog.entity_type == "ctem_case"))).scalars().all()
        assert [(r.action, r.entity_id, r.details["into"]) for r in rows] == [("merge", other.id, str(world["case"]))]
        assert rows[0].details["actor"] == "agent-1" and rows[0].details["reason"] == "same fix"
        # A merged id still answers its survivor, never a tombstone.
        assert await case_delete.deleted_with_prefix(session, str(other.id)[:8]) == []
