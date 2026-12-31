# SPDX-License-Identifier: Apache-2.0
"""A re-sighting never drops the fix a verdict was taken with (#6609).

Inside ``local_record_time_gate`` a re-sighting takes no remote read. With the fix not cached the gate decided as if
none was known: a ``score_below_policy`` or ``version_not_affected`` signal went back to ``version_not_verified`` with
no fix, complete, so no pass read it again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_signal import SCORES_DUE_KEY as DUE
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets import product_rows
from app.services.ctem.assets.device_versions import DeviceCheck
from app.services.ctem.cases import signal_admission
from app.services.ctem.scoping import case_join, opening_pause
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

CVE = "CVE-2024-11477"
READER = uuid.UUID("00000000-0000-0000-0000-000000006609")
FIX_KEY = ("cve_fixes", READER, (CVE,))
FIX = (("24.09",), "opencti_remediates", (("7-Zip", "24.09"),))


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _db() -> Any:
    return SimpleNamespace(info={}, begin_nested=lambda: _Nested())


def _row(kind: str) -> Any:
    """The CVE's signal from an OpenCTI ``has`` relationship naming its software, or from the vulnerability."""
    relationship = {"opencti_type": "relationship", "relationship_type": "has"} if kind == "relationship:has" else {}
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id="org",
        state="new",
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=None,
        source_provider="opencti",
        source_external_id=None,
        evidence={"cvss": 5.5, "software": ["7-Zip"], **relationship},
        decision=None,
        case_id=None,
        updated_at=None,
        gate_attempted_at=None,
        recorded_by=str(READER),
    )


def _device(version: str) -> pa.PrimaryAssetIndex:
    reacher = pa.Reacher(name="ws-1", keys={"ws-1"}, products={"7-zip": "7-Zip"}, versioned={"7-Zip"})
    reacher.versions = {"7-Zip": {version}}
    reacher.links.append((pa.Link(pa.primary_asset_key("Laptops"), "rule", ("used_by",)), "asset_group", "All"))
    return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"installed": "23.01", "reads": [], "fix": (FIX, gate.LOOKUP_READ)}

    async def profile(_db: Any, _org: Any) -> Any:
        return oc.parse_profile(
            {
                "primary_assets": [{"name": "Laptops", "criticality": "high"}],
                "prioritization_policy": {"min_primary_asset_criticality": "medium", "cvss_min": 7.0},
            }
        )

    async def index(*_a: Any, **_kw: Any) -> pa.PrimaryAssetIndex:
        return _device(state["installed"])

    async def none(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_related(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def scenarios(*_a: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def off(*_a: Any, **_kw: Any) -> bool:
        return False

    async def scores(*_a: Any, **_kw: Any) -> Any:
        return (5.5, 0.01, False), gate.LOOKUP_READ

    async def software(*_a: Any, **_kw: Any) -> Any:
        return ("7-Zip",), gate.LOOKUP_READ

    async def fixes(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("fixes")
        return state["fix"]

    async def every_device_fixed(_db: Any, _row: Any, facts: Any, resolution: Any, *_a: Any, **_kw: Any) -> Any:
        fixed = DeviceCheck(compared=1) if gate.closes_not_affected(facts, resolution) else None
        return resolution, fixed

    async def no_identity(*_a: Any, **_kw: Any) -> tuple[Any, ...]:
        return ()

    monkeypatch.setattr(product_rows, "identified_rows", no_identity)
    monkeypatch.setattr(store, "with_every_device", every_device_fixed)
    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "default_scenario_reader", none)
    monkeypatch.setattr(store, "related_signals", no_related)
    monkeypatch.setattr(store, "read_scenarios", scenarios)
    monkeypatch.setattr(store, "_drop_inventory_held", none)
    monkeypatch.setattr(ctem_cve_software, "cve_scores", scores)
    monkeypatch.setattr(ctem_cve_software, "cve_software", software)
    monkeypatch.setattr(ctem_cve_software, "cve_fixes", fixes)
    monkeypatch.setattr(case_join, "join_held_signal", none)
    monkeypatch.setattr(case_join, "join_threat_hits", none)
    monkeypatch.setattr(opening_pause, "is_on", off)
    return state


async def _sighted(row: Any, *, db: Any = None, changed: bool = False) -> None:
    row.gate_fields_changed = changed
    with store.local_record_time_gate():
        await signal_admission.evaluate_after_record(db or _db(), row, created=False)


KINDS = pytest.mark.parametrize("kind", ["relationship:has", "vulnerability"])


@KINDS
@pytest.mark.parametrize(
    ("installed", "state", "code"),
    [("23.01", "watchlist", "score_below_policy"), ("24.09", "discarded", "version_not_affected")],
)
async def test_a_verdict_taken_with_its_fix_survives_a_sighting_with_nothing_cached(
    world: dict[str, Any], kind: str, installed: str, state: str, code: str
) -> None:
    world["installed"] = installed
    row = _row(kind)
    await store.evaluate(_db(), row, now=datetime.now(UTC) - timedelta(hours=1))
    assert (row.state, row.decision["reason_code"]) == (state, code)
    before = row.decision
    world["reads"].clear()
    await _sighted(row)
    assert (row.state, row.decision) == (state, before) and row.decision is before
    assert world["reads"] == []
    # With the fix cached the sighting decides again, on the same fix.
    db = _db()
    store._session_put(db, FIX_KEY, (FIX, gate.LOOKUP_READ))
    await _sighted(row, db=db)
    assert (row.state, row.decision["reason_code"]) == (state, code)
    assert row.decision["reconcile"]["fixed_versions"] == ["24.09"]


@KINDS
async def test_a_sighting_that_changed_a_gate_field_is_due_for_its_reads(world: dict[str, Any], kind: str) -> None:
    world["installed"] = "24.09"
    row = _row(kind)
    await store.evaluate(_db(), row, now=datetime.now(UTC) - timedelta(hours=1))
    await _sighted(row, changed=True)
    assert row.decision["reason_code"] == "version_not_affected" and row.decision[DUE]
    assert row.gate_attempted_at <= datetime.now(UTC) - store.SCORE_MISSING_RECHECK_AFTER


@KINDS
async def test_a_fix_not_read_is_never_a_complete_decision(world: dict[str, Any], kind: str) -> None:
    """A signal with no verdict yet waits for the read instead of being parked with no fix."""
    row = _row(kind)
    await store.evaluate(_db(), row, remote_reads=False)
    assert row.state == "new" and row.decision["waiting_for"] == store.WAITING_FOR_OPENCTI
    assert row.decision["reconcile"]["fix_lookup"] == gate.LOOKUP_NOT_READ


@KINDS
async def test_the_recheck_never_counts_a_row_prepared_without_its_fix(world: dict[str, Any], kind: str) -> None:
    row, db = _row(kind), _db()
    profile, index = await store._profile(db, "org"), _device("23.01")  # type: ignore[arg-type]
    store._session_put(db, ("cve_software", READER, (CVE,)), (("7-Zip",), gate.LOOKUP_READ))
    store._session_put(db, ("cve_scores", READER, (CVE,)), ((5.5, 0.01, False), gate.LOOKUP_READ))
    facts = store.facts_of(row)
    assert store._reads_answered(db, row, facts, profile, index) is False
    store._session_put(db, FIX_KEY, (FIX, gate.LOOKUP_READ))
    assert store._reads_answered(db, row, facts, profile, index) is True


@KINDS
async def test_a_stored_decision_with_no_fix_is_decided_again_with_the_read(world: dict[str, Any], kind: str) -> None:
    """What a re-sighting of an older build left: the raised rule selects it, and the read decides it."""
    row = _row(kind)
    row.state = "to_validate"
    row.decision = {
        "reason_code": "version_not_verified",
        "incomplete": False,
        "version_rule": 6558,
        "reconcile": {"fixed_versions": [], "fixed_version_source": "none", "fix_lookup": None},
    }
    assert row.decision["version_rule"] < gate.VERSION_RULE
    db = _db()
    assert await store._decide_again(db, [row]) == {"watchlist": 1}
    assert row.decision["reason_code"] == "score_below_policy" and world["reads"] == ["fixes"]


async def test_a_retry_whose_fix_read_fails_goes_to_the_back(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world["fix"] = (((), "none"), ctem_cve_software.LOOKUP_FAILED)
    row = _row("vulnerability")
    old = datetime.now(UTC) - timedelta(days=1)
    kept = {"reason_code": "version_not_verified", "incomplete": False, "version_rule": 6558, "reconcile": {}}
    row.state, row.decision, row.updated_at = "to_validate", kept, old
    db = _db()

    async def execute(_statement: Any) -> Any:
        return SimpleNamespace(scalars=lambda: [row])

    async def commit() -> None:
        return None

    db.execute, db.commit = execute, commit
    await store.recheck_lookup_failed(db)
    assert (row.state, row.decision) == ("to_validate", kept)
    assert row.updated_at > old
