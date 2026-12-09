# SPDX-License-Identifier: Apache-2.0

"""#4162: an inventory read runs the upgrade probes once per window and per process, never per read."""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from app.services import organization_asset_records as records
from app.services import organization_asset_store as store


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_CLEAN_SINCE", {})


def _wire(monkeypatch: pytest.MonkeyPatch, org: uuid.UUID, *, stale: bool) -> dict[str, int]:
    calls = {"probes": 0, "scheduled": 0}

    async def ensure_records(db: Any, organization_id: Any = None) -> uuid.UUID:
        return org

    async def needs(db: Any, organization_id: uuid.UUID) -> bool:
        calls["probes"] += 1
        return stale

    def schedule(organization_id: uuid.UUID) -> None:
        calls["scheduled"] += 1

    monkeypatch.setattr(records, "ensure_records", ensure_records)
    monkeypatch.setattr(store, "needs_upgrade_rebuild", needs)
    monkeypatch.setattr(store, "schedule_upgrade_rebuild", schedule)
    return calls


async def test_a_clean_store_is_probed_once_for_many_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    calls = _wire(monkeypatch, org, stale=False)
    for _ in range(50):  # a page load reads the list, the facets and a detail, again and again
        assert await store.ensure_built(None, org) == org  # type: ignore[arg-type]
    assert calls == {"probes": 1, "scheduled": 0}


async def test_a_stale_store_is_probed_until_its_rebuild_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    calls = _wire(monkeypatch, org, stale=True)
    for _ in range(3):
        await store.ensure_built(None, org)  # type: ignore[arg-type]
    assert calls == {"probes": 3, "scheduled": 3}
    store._mark_clean(org)  # what the background rebuild does once it commits
    await store.ensure_built(None, org)  # type: ignore[arg-type]
    assert calls["probes"] == 3


async def test_the_probes_run_again_after_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    org = uuid.uuid4()
    calls = _wire(monkeypatch, org, stale=False)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    await store.ensure_built(None, org)  # type: ignore[arg-type]
    now[0] += store.CLEAN_PROBE_SECONDS - 1
    await store.ensure_built(None, org)  # type: ignore[arg-type]
    assert calls["probes"] == 1
    now[0] += 2
    await store.ensure_built(None, org)  # type: ignore[arg-type]
    assert calls["probes"] == 2
