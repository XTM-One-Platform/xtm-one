# SPDX-License-Identifier: Apache-2.0

"""#7373 on PostgreSQL: a score drop cut around its case is recorded by the next attempt, on one case.

The delivery goes through the real inbox table, listener, scope gate and case opening; OpenAEV is a
double. An attempt is cut once the case was opened, before or after the recording commits; the next one
finds the facts on the stored row, reads nothing in OpenAEV and leaves one signal on one case.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import database
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.ctem_signal_inbox import CtemSignalInbox
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services import platform_events
from app.services.ctem.cases import case_open, case_publish, inbox_drain
from app.services.ctem.cases import openaev_events as events
from app.services.ctem.core import loop_stream
from app.services.ctem.signals import signal_inbox as inbox
from app.services.inventory import asset_store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SCENARIO = "scenario-1"
ANSWERS: dict[str, Any] = {
    f"/api/scenarios/{SCENARIO}": {"scenario_reachability_assertion": False},
    f"/api/scenarios/{SCENARIO}/injects": [{"inject_assets": ["asset-1"]}],
    "/api/endpoints/asset-1": {"asset_id": "asset-1", "asset_name": "web-01", "asset_hostname": "web-01"},
}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The OpenAEV reads made; no live frame and no event bus."""
    from app.core.config import settings

    reads: list[str] = []

    async def read(_integration_id: str, path: str, **_kw: Any) -> Any:
        reads.append(path)
        return ANSWERS[path]

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(events, "_read_object", read)
    monkeypatch.setattr(loop_stream, "publish_case_updates", nothing)
    monkeypatch.setattr(loop_stream, "publish_signal_update", nothing)
    monkeypatch.setattr(platform_events, "publish", nothing)
    return reads


def _cut_after(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> None:
    """The first recording is cut by its time limit just after its call of *module.name* returned."""
    real_step, real_record = getattr(module, name), inbox_drain.record
    reached = asyncio.Event()

    async def step(*args: Any, **kwargs: Any) -> Any:
        await real_step(*args, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    async def cut(*args: Any, **kwargs: Any) -> bool:
        task = asyncio.ensure_future(real_record(*args, **kwargs))
        waiter = asyncio.ensure_future(reached.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        assert reached.is_set(), "the recording ended before the step it is cut at"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        monkeypatch.setattr(module, name, real_step)
        monkeypatch.setattr(inbox_drain, "record", real_record)
        raise TimeoutError

    monkeypatch.setattr(module, name, step)
    monkeypatch.setattr(inbox_drain, "record", cut)


@pytest.mark.parametrize(
    ("module", "step", "committed"),
    [(case_open, "open_from_signal", 0), (case_publish, "publish_pending", 1)],
    ids=["before the commit", "after the commit"],
)
async def test_an_attempt_cut_after_its_case_opened_leaves_one_signal_on_one_case(
    module: Any, step: str, committed: int, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The limit is under test in test_ctem_openaev_score_drop_7373: here the cut is placed, not timed.
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 120.0)
    async with scratch_database("ctemscoredrop7373", tables=ALL_TABLES, extensions=("vector",)) as db:
        monkeypatch.setattr(database, "intake_session", db.sessions)
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary")
            session.add(org)
            await session.flush()
            host = {"name": "web-01", "category": "host", "source": "intune", "criticality": "very_high"}
            session.add(
                OrganizationProfileRecord(
                    organization_id=org.id, revision=1, profile={"assets_exposure": [host]}, source="api"
                )
            )
            await session.flush()
            assert await asset_store.ensure_built(session) == org.id
            row = CtemSignalInbox(
                provider="openaev",
                integration_id=str(uuid.uuid4()),
                event_key="scenario_score_degraded",
                payload={
                    "_openaev_event": {
                        "event_type": "scenario_score_degraded",
                        "resource_type": "SCENARIO",
                        "resource_id": SCENARIO,
                        "message": "Score degraded",
                    }
                },
                verified=True,
            )
            session.add(row)
            await session.commit()

        _cut_after(monkeypatch, module, step)
        assert (await inbox_drain.drain(10))["retried"] == 1
        async with db.sessions() as session:
            stored = (await session.execute(select(CtemSignalInbox))).scalar_one()
            assert stored.attempts == 1
            assert stored.payload["_openaev_event"]["scenario_target_asset_ids"] == ["asset-1"]
            assert len((await session.execute(select(CtemCase))).scalars().all()) == committed
            # The backoff of the retry is over.
            await session.execute(update(CtemSignalInbox).values(claimed_until=None))
            await session.commit()

        asked.clear()
        assert (await inbox_drain.drain(10))["recorded"] == 1
        assert asked == []
        async with db.sessions() as session:
            signal = (await session.execute(select(CtemSignal))).scalar_one()
            case = (await session.execute(select(CtemCase))).scalar_one()
            assert signal.trigger_path == "mitigation_regression" and signal.case_id == case.id
            assert (await session.execute(select(CtemSignalInbox))).first() is None
