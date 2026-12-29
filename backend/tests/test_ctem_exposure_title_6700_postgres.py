# SPDX-License-Identifier: Apache-2.0

"""#6700 on PostgreSQL: the title of an open new-asset case follows what is read, and only a platform title moves."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import drift_titles, validation_record
from app.services.ctem.cases.patch_case_title import set_case_title
from app.services.ctem.scoping.exposure_hold import flag_listed
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
ASSET = "0d2c6f1e-7a55-4a39-9c7e-1b7f3f0c2a11"
LABEL = "New internet-facing host app.example.com (203.0.113.7) seen by OpenAEV nmap, 2026-12-08"
OLD = f"Close the exposure of {LABEL}"
NEW = "Check new host app.example.com: no open port seen yet"


class World:
    def __init__(self, sessions: Any, org: uuid.UUID) -> None:
        self.sessions, self.org = sessions, org

    async def signal(self, case: uuid.UUID | None, evidence: dict[str, Any], **over: Any) -> None:
        fields: dict[str, Any] = {
            "trigger_path": "surface_drift",
            "source_provider": "openaev",
            "source_external_id": ASSET,
            "subject_ref": f"openaev asset {ASSET}",
            "subject_label": LABEL,
        }
        row = CtemSignal(
            **{**fields, **over},
            id=uuid.uuid4(),
            organization_id=self.org,
            lens="outside",
            subject_kind="asset",
            dedupe_key=uuid.uuid4().hex,
            evidence=evidence,
            state="case_opened" if case else "to_validate",
            decision={},
            recorded_via="listener",
            recorded_by="system",
            first_seen_at=NOW,
            last_seen_at=NOW,
            observed_at=NOW,
            seen_count=1,
            case_id=case,
        )
        async with self.sessions() as db:
            db.add(row)
            if case:
                db.add(CtemCaseIssue(case_id=case, source="signal", external_id=str(row.id), open=True))
            await db.commit()

    async def case(self, title: str = OLD, state: str = "analyzing", listed: bool = True) -> uuid.UUID:
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=self.org,
            vertical="cyber",
            title=title,
            remediation_kind="close_exposure",
            keys=[f"close_exposure:asset/{uuid.uuid4()}"],
            pinned_issues=[],
            state=state,
            state_since=NOW,
            trigger_path="surface_drift",
            risk_scenario_ids=[],
            severity="P3",
            tickets=[],
            fixed_versions={},
            validations=[],
            validation_plan=False,
            created_at=NOW,
        )
        async with self.sessions() as db:
            db.add(case)
            await db.commit()
        if listed:
            await self.signal(
                case.id,
                {"event": "asset_created", "asset_category": "HOST", "hostnames": ["app.example.com"]},
            )
        return case.id

    async def sweep(self) -> int:
        async with self.sessions() as db:
            changed = await drift_titles.retitle_open_drift_cases(db, vertical="cyber", now=NOW)
            await db.commit()
            return changed

    async def check(self, case: uuid.UUID, ref: str, **over: Any) -> None:
        async with self.sessions() as db:
            row = await db.get(CtemCase, case)
            fields: dict[str, Any] = {"kind": "rescan", "result": "failed", "conclusive": True, "source_mode": "active"}
            await validation_record.record_validation(
                db, row, provider="openaev", ref=ref, now=NOW, **{**fields, **over}
            )
            await db.commit()

    async def set_title(self, case: uuid.UUID, title: str) -> None:
        async with self.sessions() as db:
            await set_case_title(db, await db.get(CtemCase, case), title, actor="a-person", reason="r", now=NOW)
            await db.commit()

    async def title(self, case: uuid.UUID) -> str:
        async with self.sessions() as db:
            row = await db.get(CtemCase, case)
            return str(row.title)

    async def history(self, case: uuid.UUID) -> list[tuple[str, str, str]]:
        async with self.sessions() as db:
            query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case, CtemCaseEvent.kind == "title")
            rows = (await db.execute(query)).scalars()
            return [(e.actor, str(e.from_value), str(e.to_value)) for e in rows]


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with scratch_database("ctemexposuretitle", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.commit()
        yield World(db.sessions, org.id)


async def test_an_open_case_with_the_old_title_is_retitled_once() -> None:
    async with _world() as world:
        opened, closed = await world.case(), await world.case(state="resolved")
        assert await world.sweep() == 1
        assert await world.title(opened) == NEW
        assert await world.title(closed) == OLD
        assert await world.history(opened) == [("system", OLD, NEW)]
        assert await world.sweep() == 0
        assert len(await world.history(opened)) == 1


async def test_a_title_someone_set_is_never_replaced() -> None:
    async with _world() as world:
        own, same = await world.case(), await world.case()
        await world.set_title(own, "Close the exposure of the partner portal")
        # Someone chose the very words the platform would have written.
        await world.set_title(same, "Another title")
        await world.set_title(same, NEW)
        await world.check(own, "scan-1", open_ports=["443/tcp"])
        await world.check(same, "scan-1", open_ports=["443/tcp"])
        assert await world.sweep() == 0
        assert await world.title(own) == "Close the exposure of the partner portal"
        assert await world.title(same) == NEW


async def test_the_title_follows_the_check_that_reads_a_port_open() -> None:
    async with _world() as world:
        case = await world.case(NEW)
        passive = {"source_mode": "passive", "evidence_type": "exposure", "open_ports": ["443/tcp"]}
        # Too old to prove anything, then recent enough: the title says what the page says.
        await world.check(case, "passive-1", **passive, observed_at="2026-06-01T00:00:00+00:00")
        assert (await world.title(case)).endswith("exposure reported, not confirmed by an active check")
        await world.check(case, "passive-2", **passive, observed_at="2026-12-26T09:00:00+00:00")
        assert await world.title(case) == "Close the exposure of app.example.com"
        await world.check(case, "scan-1", open_ports=["443/tcp"])
        assert await world.title(case) == "Close the exposure of app.example.com: 443/tcp open"
        assert await world.sweep() == 0


async def test_a_port_finding_on_the_asset_reaches_the_title() -> None:
    async with _world() as world:
        case = await world.case(NEW)
        finding = {"finding_type": "portscan", "finding_observation": "ACTIVE", "finding_protocol": "tcp"}
        for value, asset in (("203.0.113.7:443 (http)", ASSET), ("203.0.113.8:22 (ssh)", str(uuid.uuid4()))):
            await world.signal(
                None,
                {**finding, "finding_value": value, "finding_asset_ids": [asset]},
                trigger_path="new_exposure",
                source_external_id=uuid.uuid4().hex,
            )
        assert await world.sweep() == 1
        assert await world.title(case) == "Close the exposure of app.example.com: 443/tcp open"
        # The row of the asset agrees: a port was read on it, so it is not only listed.
        row = {"source_provider": "openaev", "trigger_path": "surface_drift", "external_id": ASSET}
        async with world.sessions() as db:
            await flag_listed(db, world.org, [row])
        assert not row.get("listed_only")


@pytest.mark.parametrize(
    "title",
    [
        "Host declared since: app.example.com is record app (source manual)",
        "Exposure of a declared host: app.example.com (record app) answers on 443/tcp",
    ],
)
async def test_the_title_of_a_declared_host_survives_two_sweeps_and_a_check(title: str) -> None:
    async with _world() as world:
        case = await world.case(title)
        assert (await world.sweep(), await world.sweep()) == (0, 0)
        await world.check(case, "scan-1", open_ports=["443/tcp"])
        assert await world.title(case) == title
        assert await world.history(case) == []


async def test_a_host_a_source_saw_answering_keeps_its_title() -> None:
    async with _world() as world:
        label = "app.example.com: a host neither declared nor seen by an earlier pass"
        case = await world.case(f"Close the exposure of {label}", listed=False)
        await world.signal(
            case,
            {"source": "attack_surface", "baseline": "absent", "ports": ["443/tcp"]},
            source_provider="shodan",
            subject_ref="app.example.com",
            subject_label=label,
        )
        assert await world.sweep() == 0
        assert await world.title(case) == f"Close the exposure of {label}"
