# SPDX-License-Identifier: Apache-2.0

"""#6834 on PostgreSQL: an evaluation cut in its final part leaves the signals and cases of one that was not.

The records, the signals, their gate, the cases, the re-scope and the settling are the real ones; the clock is a
fake one that each page read moves by a tick.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.cases import case_publish, device_lifecycle
from app.services.ctem.cases import inventory_staleness as staleness
from app.services.ctem.cases import sensor_coverage as ctem_sensor_coverage
from app.services.ctem.signals import signal_sources as sources
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
PAGE = 5


def _record(org: uuid.UUID, number: int, asset: uuid.UUID, name: str, *, source: str = "intune") -> Any:
    return OrganizationAssetRecord(
        id=uuid.UUID(int=number),
        organization_id=org,
        source=source,
        external_id=f"{source}-{number}",
        asset_id=asset,
        name=name,
        name_key=name,
        category="host",
        fields={"hostname": name},
        last_seen_at=NOW - timedelta(hours=1),
        created_at=NOW - timedelta(days=2),
    )


async def _evaluated(
    monkeypatch: pytest.MonkeyPatch, budget: float | None
) -> tuple[dict[str, Any], dict[str, Any], int]:
    """The outcome, what the database holds after it, and the runs it took, on an estate of 13 devices."""
    kept: dict[str, Any] = {}
    clock = [0.0]
    read = ctem_sensor_coverage._read_devices

    async def _save(cursor: dict[str, Any]) -> None:
        kept["cursor"] = json.loads(json.dumps(cursor))

    async def _read(*args: Any) -> list[Any]:
        clock[0] += 1.0
        return await read(*args)

    async def _quiet(*_a: Any, **_k: Any) -> int:
        return 0

    with monkeypatch.context() as patched:
        patched.setattr(staleness, "_save_cursor", _save)
        patched.setattr(device_lifecycle, "clock", lambda: clock[0])
        patched.setattr(ctem_sensor_coverage, "_read_devices", _read)
        patched.setattr(ctem_sensor_coverage, "PAGE_SIZE", PAGE)
        patched.setattr(case_publish, "publish_pending", _quiet)
        patched.setattr(sources, "is_excluded", lambda _x, path, *_a: path == staleness.PATH)
        async with scratch_database("ctemfinalpart6834", tables=ALL_TABLES, extensions=("vector",)) as db:
            async with db.sessions() as session:
                org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
                session.add(org)
                await session.flush()
                session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
                assets = [uuid.UUID(int=1000 + n) for n in range(13)]
                session.add_all(
                    OrganizationAsset(
                        id=a,
                        organization_id=org.id,
                        canonical_key=f"a-{n}",
                        name=f"lap-{n}",
                        name_key=f"lap-{n}",
                        fields={},
                    )
                    for n, a in enumerate(assets)
                )
                await session.flush()
                session.add_all(_record(org.id, n + 1, a, f"lap-{n}") for n, a in enumerate(assets))
                # lap-0 has a record on the last page too; lap-3 is the one device a sensor reports.
                session.add(_record(org.id, 50, assets[0], "lap-0-renamed"))
                session.add(_record(org.id, 51, assets[3], "lap-3", source="defender"))
                await session.commit()
            runs = 0
            while True:
                runs += 1
                async with db.sessions() as session:
                    out = await staleness.evaluate(
                        session,
                        organization_id=org.id,
                        profile=None,
                        now=NOW,
                        deadline=None if budget is None else clock[0] + budget,
                        resume=kept.get("cursor"),
                    )
                if out["complete"]:
                    break
                assert runs < 10
            async with db.sessions() as session:
                signals = (await session.execute(select(CtemSignal).order_by(CtemSignal.dedupe_key))).scalars().all()
                cases = (await session.execute(select(CtemCase).order_by(CtemCase.title))).scalars().all()
                events = (await session.execute(select(func.count()).select_from(CtemCaseEvent))).scalar_one()
                held = {
                    "signals": [(s.dedupe_key, s.subject_ref, s.seen_count, s.state) for s in signals],
                    "cases": [(c.title, c.state) for c in cases],
                    "events": events,
                }
    return out, held, runs


async def test_a_cut_evaluation_leaves_what_a_whole_one_does(monkeypatch: pytest.MonkeyPatch) -> None:
    whole, expected, once = await _evaluated(monkeypatch, None)
    cut, held, runs = await _evaluated(monkeypatch, 1)
    # Three pages and the empty one end sensor coverage, a page a run; the two last steps have the fifth.
    assert once == 1 and runs == 5 and cut["resumed"] == 4
    assert {k: v for k, v in cut.items() if k != "resumed"} == {k: v for k, v in whole.items() if k != "resumed"}
    assert cut["sensor_coverage"]["devices"] == 15 and cut["sensor_coverage"]["recorded"] == 12
    assert held == expected
    # Each device is judged once, on its first record, the one with records on two pages included.
    assert [(ref, seen) for _key, ref, seen, _state in held["signals"]] == [
        (f"lap-{n}", 1) for n in range(13) if n != 3
    ]


async def test_a_record_created_behind_the_position_does_not_hide_its_device() -> None:
    async with (
        scratch_database("ctemjudged6834", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        judged, late = uuid.UUID(int=1000), uuid.UUID(int=1001)
        session.add_all(
            OrganizationAsset(id=a, organization_id=org.id, canonical_key=str(a), name="x", name_key="x", fields={})
            for a in (judged, late)
        )
        await session.flush()
        since = _record(org.id, 2, late, "lap-late")
        since.created_at = NOW + timedelta(minutes=1)
        session.add_all([_record(org.id, 1, judged, "lap-1"), since, _record(org.id, 9, late, "lap-late")])
        await session.commit()
        assert await ctem_sensor_coverage._judged(session, org.id, uuid.UUID(int=5), NOW) == {f"asset:{judged}"}
