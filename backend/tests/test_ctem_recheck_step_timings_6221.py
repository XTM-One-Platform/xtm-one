"""The new-signal recheck names where a row's seconds go, and the gate's CPU per row stays bounded (#6221).

A production pass prepared 40-76 rows in a ~40 s prefetch while the bulk reads took ~4 s: the rest was the
sequential prepare loop, and the pass log did not say which read of it. The loop now adds each step's seconds
(``prepare_<step>``) and the decision step every row's seconds by step (``decide_<step>``, the open-case joins
included) to the pass phases. The CPU of the pure gate on a capped profile is held under a ceiling, so a change
that makes it the cost again fails here before it ships.
"""

from __future__ import annotations

import time
import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization.profile import PROFILE_ASSET_CAP, AssetEntry, OrganizationProfile

TODAY = date(2026, 12, 18)


def _facts(i: int, **extra: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref=f"CVE-2026-{i}",
        source_provider="defender",
        source_external_id=f"defender-alert-{i}",
        evidence={"assets": [f"h-{i}", f"ws-past-{i}"], "cve": f"CVE-2026-{i}"},
        **extra,
    )


def _capped() -> OrganizationProfile:
    return OrganizationProfile(
        assets_exposure=[
            AssetEntry(name=f"h-{i}", hostname=f"h-{i}.corp", source="defender", external_id=f"d-{i}")
            for i in range(PROFILE_ASSET_CAP)
        ]
    )


#: The pure gate (resolve and decide) of one row on a capped profile measured 0.5-2.2 ms in the sandbox; the
#: ceiling leaves a slow CI runner 20x room and still fails a change that makes it the cost of a pass again.
GATE_SECONDS_PER_ROW_CEILING = 0.05


def test_the_gate_cpu_of_a_25_row_batch_on_a_capped_profile_stays_under_its_ceiling() -> None:
    profile = _capped()
    rows = [_facts(i) for i in range(25)] + [
        _facts(i, evidence_inventory=(AssetEntry(name=f"ws-past-{i}", source="intune"),)) for i in range(25)
    ]
    gate.decide(profile, rows[0], today=TODAY)  # the profile index is built once per profile, as in a pass
    started = time.perf_counter()
    for facts in rows:
        gate.decide(profile, facts, today=TODAY)
    per_row = (time.perf_counter() - started) / len(rows)
    assert per_row < GATE_SECONDS_PER_ROW_CEILING, f"{per_row * 1000:.1f} ms a row"


async def test_the_prepare_loop_names_the_seconds_of_each_read(monkeypatch: Any) -> None:
    async def inventory(_db: Any, _row: Any, facts: Any, _profile: Any) -> Any:
        time.sleep(0.02)
        return facts

    async def software(_db: Any, _row: Any, facts: Any, *_a: Any, **_k: Any) -> Any:
        return facts

    async def scores(_db: Any, _row: Any, facts: Any, _profile: Any, **_k: Any) -> Any:
        time.sleep(0.01)
        return facts

    monkeypatch.setattr(store, "_with_evidence_inventory", inventory)
    monkeypatch.setattr(store, "_with_cve_software", software)
    monkeypatch.setattr(store, "_with_threat_software", software)
    monkeypatch.setattr(store, "_with_cve_fixes", software)
    monkeypatch.setattr(store, "_with_cve_scores", scores)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(0))
    org = uuid.uuid4()
    rows = [SimpleNamespace(id=uuid.uuid4(), organization_id=org, state="new") for _ in range(3)]
    stats: dict[str, float] = {}
    done = await store._prepare_each(
        cast(AsyncSession, SimpleNamespace(info={})),
        cast(Any, rows),
        0,
        profiles={org: object()},
        links={org: None},
        release=False,
        deadline=None,
        head_by=None,
        states=("new",),
        row_seconds=None,
        stats=stats,
    )
    assert done == 3
    assert stats["prepare_rows"] == 3
    assert stats["prepare_inventory_records"] >= 0.05
    assert stats["prepare_cve_scores"] >= 0.025
    assert {"prepare_cve_software", "prepare_threat_software", "prepare_cve_fixes"} <= set(stats)
    # Outside the loop nothing is collected.
    assert store._PREPARE_TIMINGS.get() is None


async def test_without_stats_the_prepare_loop_reads_as_before(monkeypatch: Any) -> None:
    async def same(_db: Any, _row: Any, facts: Any, *_a: Any, **_k: Any) -> Any:
        return facts

    for name in ("_with_cve_software", "_with_threat_software", "_with_cve_fixes"):
        monkeypatch.setattr(store, name, same)
    monkeypatch.setattr(store, "_with_evidence_inventory", lambda _db, _row, facts, _p: same(None, None, facts))
    monkeypatch.setattr(store, "_with_cve_scores", same)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(0))
    org = uuid.uuid4()
    rows = [SimpleNamespace(id=uuid.uuid4(), organization_id=org, state="new")]
    done = await store._prepare_each(
        cast(AsyncSession, SimpleNamespace(info={})),
        cast(Any, rows),
        0,
        profiles={org: object()},
        links={org: None},
        release=False,
        deadline=None,
        head_by=None,
        states=("new",),
        row_seconds=None,
    )
    assert done == 1


def test_the_open_case_joins_are_a_named_step_of_a_decision() -> None:
    assert "join" in store._EVALUATE_STEPS
