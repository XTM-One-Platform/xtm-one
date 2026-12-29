"""The device fold reads relevance; one fix spanning single-CVE cases becomes one case (#5606).

Before #5606 the #5409 fold re-keyed per-device cases on whichever single CVE their signals still
named, scored below the bar or not; the re-keyed survivor recorded no CVE; single-CVE cases one fix
closes stayed one case each; and the #5572 boot repair never re-folded such a survivor.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_fold, device_patch_folds, duplicate_merge
from app.services.ctem.scoping import case_fix, case_relevance, fix_resolution
from app.services.ctem.scoping import open_cases as ctem_open_cases

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
CVE_A = "CVE-2026-80001"  # scored not relevant
CVE_B = "CVE-2026-80002"  # relevant, KEV
CVE_C = "CVE-2026-80003"  # relevant, KEV
FIX = "Remove the end-of-life runtime"
PRODUCT = "legacy runtime 6"
BELOW = frozenset({CVE_A})


def _case(keys: list[str], created: datetime, **kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Patch laptop-a",
        remediation_kind="patch",
        keys=keys,
        pinned_issues=[],
        state="new",
        state_since=created,
        trigger_path="new_vulnerability",
        risk_scenario_ids=[],
        severity="P2",
        sla_due_at=created + timedelta(hours=72),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=False,
        resolution_kind=None,
        created_at=created,
        demo=False,
    )
    base.update(kw)
    return CtemCase(**base)


def _fix() -> case_fix.CaseFix:
    fix = fix_resolution.device_fix_of(
        SimpleNamespace(evidence={"cve": CVE_B, "software": [PRODUCT], "recommended_update": FIX}, subject_ref="x")
    )
    assert fix is not None
    return fix


# --- Pure rules ---------------------------------------------------------------------


def test_a_below_bar_cve_is_never_a_device_fold_target() -> None:
    devices = [_case([f"patch:asset/laptop-{n}"], NOW - timedelta(days=5 - n)) for n in range(5)]
    folds = device_patch_folds.device_patch_folds(devices, {d.id: [CVE_A] for d in devices}, BELOW)
    assert folds == []


def test_the_relevant_cve_wins_over_a_below_bar_one_kev_first() -> None:
    assert device_patch_folds.relevant_cves([CVE_A, CVE_C, CVE_B], BELOW, {CVE_B}) == [CVE_B, CVE_C]
    target = _case([f"patch:vulnerability/{CVE_B.lower()}"], NOW - timedelta(days=9))
    device = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2))
    folds = device_patch_folds.device_patch_folds([device, target], {device.id: [CVE_A, CVE_B]}, BELOW, {CVE_B})
    assert folds == [(target, [device], CVE_B)]


def test_a_survivor_rekeyed_on_a_below_bar_cve_is_a_fold_candidate_again() -> None:
    survivor = _case([f"patch:vulnerability/{CVE_A.lower()}", "patch:asset/laptop-a"], NOW, title=f"Patch {CVE_A}")
    assert device_patch_folds.is_below_bar_survivor(survivor, BELOW)
    assert device_patch_folds.fold_candidate(survivor, BELOW)
    assert not device_patch_folds.fold_candidate(survivor, frozenset())  # relevant CVE: a real CVE case, left alone
    relevant = _case([f"patch:vulnerability/{CVE_B.lower()}", "patch:asset/laptop-a"], NOW)
    assert not device_patch_folds.is_below_bar_survivor(relevant, BELOW)


def test_the_devices_join_the_fix_case_not_the_below_bar_cve() -> None:
    fix = _fix()
    target = _case([fix.key], NOW - timedelta(days=9), title=fix.title)
    devices = [_case([f"patch:asset/laptop-{n}"], NOW - timedelta(days=5 - n)) for n in range(5)]
    cves = {d.id: [CVE_A, CVE_B, CVE_C] for d in devices}
    fixes = {d.id: fix for d in devices}
    assert device_patch_folds.device_patch_folds([target, *devices], cves, BELOW, {CVE_B, CVE_C}) == []
    folds = device_patch_folds.device_fix_folds([target, *devices], cves, fixes, BELOW)
    assert folds == [(target, devices, fix)]


def test_below_bar_keys_are_dropped_on_a_rekey() -> None:
    keys = [f"patch:vulnerability/{CVE_A.lower()}", "patch:asset/laptop-a"]
    assert duplicate_merge.drop_below_bar_keys(keys, BELOW) == ["patch:asset/laptop-a"]


def test_single_cve_cases_of_one_fix_fold_into_one_case() -> None:
    fix = _fix()
    b = _case([f"patch:vulnerability/{CVE_B.lower()}"], NOW - timedelta(days=3), title=f"Patch {CVE_B}")
    c = _case([f"patch:vulnerability/{CVE_C.lower()}"], NOW - timedelta(days=2), title=f"Patch {CVE_C}")
    other = _case([f"patch:vulnerability/{CVE_A.lower()}"], NOW - timedelta(days=1))
    folds = device_patch_folds.cve_fix_folds([c, b, other], {b.id: fix, c.id: fix, other.id: fix}, BELOW)
    assert folds == [(b, [c], fix)]
    assert device_patch_folds.is_single_cve_case(b) == CVE_B


def test_cves_recorded_on_a_rekey_are_read_back() -> None:
    added: list[Any] = []
    survivor = _case(["patch:asset/laptop-a"], NOW)
    case_fold.note_rekeyed_cves(cast("Any", SimpleNamespace(add=added.append)), survivor, [CVE_B], {CVE_B}, NOW)
    assert len(added) == 1 and added[0].kind == case_relevance.CVE_RECORD_KIND
    assert json.loads(added[0].evidence) == {"cve_ids": [CVE_B], "kev_cve_ids": [CVE_B]}
    assert case_relevance.recorded_cves(added) == {"cve_ids": [CVE_B], "kev_cve_ids": [CVE_B]}


# --- The sweep --------------------------------------------------------------------


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _SweepSession:
    """The open cases, the closed not-relevant cases, no relevance records, then the signals."""

    def __init__(self, open_cases: list[CtemCase], closed: list[CtemCase], rows: list[tuple[Any, ...]]) -> None:
        self.open_cases, self.closed, self.rows = open_cases, closed, rows
        self.added: list[Any] = []

    async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        text = str(statement)
        if "ctem_signals" in text:
            rows = self.rows
            return SimpleNamespace(all=lambda: rows)
        if "ctem_case_events" in text:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
        if "state IN" not in text and "resolution_kind =" in text:
            closed = self.closed
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: closed))
        cases = self.open_cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    def add(self, row: Any) -> None:
        self.added.append(row)


def _stub(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], list[Any]]:
    from app.services.ctem.cases import case_merge

    merges: list[dict[str, Any]] = []
    superseded: list[Any] = []

    async def merge_cases(_session: object, **kw: Any) -> None:
        merges.append(kw)

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    async def supersede(_db: object, survivor: Any, *_a: object, **_k: object) -> int:
        superseded.append(survivor.id)
        return 1

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)
    monkeypatch.setattr(ctem_open_cases, "hold_key_lock", nothing)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    from app.services.ctem.cases import decision_titles

    monkeypatch.setattr(decision_titles, "refresh_open_decisions", nothing)
    return merges, superseded


@pytest.mark.asyncio
async def test_the_sweep_never_rekeys_on_the_not_relevant_cve_and_folds_into_the_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merges, superseded = _stub(monkeypatch)
    fix = _fix()
    closed = _case([f"patch:vulnerability/{CVE_A.lower()}"], NOW - timedelta(days=20), state="resolved")
    closed.resolution_kind = "not_relevant"
    b = _case([f"patch:vulnerability/{CVE_B.lower()}"], NOW - timedelta(days=9), title=f"Patch {CVE_B}", severity="P1")
    c = _case([f"patch:vulnerability/{CVE_C.lower()}"], NOW - timedelta(days=8), title=f"Patch {CVE_C}", severity="P1")
    devices = [_case([f"patch:asset/laptop-{n}"], NOW - timedelta(days=5 - n)) for n in range(5)]
    evidence_b = {"cve": CVE_B, "kev": True, "software": [PRODUCT], "recommended_update": FIX}
    evidence_c = {"cve": CVE_C, "kev": True, "software": [PRODUCT], "recommended_update": FIX}
    rows: list[tuple[Any, ...]] = [
        (b.id, evidence_b, "laptop-9", "laptop-9"),
        (c.id, evidence_c, "laptop-9", "laptop-9"),
    ]
    for n, d in enumerate(devices):
        rows.append((d.id, {"cve": CVE_A, "software": [PRODUCT]}, f"laptop-{n}", f"laptop-{n}"))
        rows.append((b.id, evidence_b, f"laptop-{n}", f"laptop-{n}"))
    session = _SweepSession([b, c, *devices], [closed], rows)

    merged = await duplicate_merge.merge_open_duplicates(cast("AsyncSession", session), vertical="cyber", events=None, now=NOW)

    assert all(f"patch:vulnerability/{CVE_A.lower()}" not in (case.keys or []) for case in [b, c, *devices])
    assert all(case.title != f"Patch {CVE_A}" for case in [b, c, *devices])
    # The devices join the relevant KEV CVE case (their other signals name CVE-B), then CVE-B and
    # CVE-C fold into one case of their shared fix: one case, never one keyed on CVE-A.
    by_reason = {m["reason"]: m for m in merges}
    assert set(by_reason[duplicate_merge.DEVICE_MERGE_REASON]["source_ids"]) == {d.id for d in devices}
    assert by_reason[duplicate_merge.CVE_FIX_MERGE_REASON]["source_ids"] == [c.id]
    assert all(m["target_id"] == b.id for m in merges)
    assert b.keys[0] == fix.key and b.title == fix.title
    assert merged == 6 and b.id in superseded


@pytest.mark.asyncio
async def test_boot_repair_refolds_a_survivor_rekeyed_on_a_below_bar_cve(monkeypatch: pytest.MonkeyPatch) -> None:
    merges, superseded = _stub(monkeypatch)
    fix = _fix()
    closed = _case([f"patch:vulnerability/{CVE_A.lower()}"], NOW - timedelta(days=20), state="resolved")
    closed.resolution_kind = "not_relevant"
    fix_case = _case([fix.key], NOW - timedelta(days=10), title=fix.title)
    survivor = _case(
        [f"patch:vulnerability/{CVE_A.lower()}", "patch:asset/laptop-0", "patch:asset/laptop-1"],
        NOW - timedelta(days=5),
        title=f"Patch {CVE_A}",
    )
    rows = [
        (
            survivor.id,
            {"cves": [CVE_A, CVE_B], "software": [PRODUCT], "recommended_update": FIX},
            "laptop-0",
            "laptop-0",
        ),
        (fix_case.id, {"cves": [CVE_B, CVE_C], "software": [PRODUCT], "recommended_update": FIX}, "x", "x"),
    ]
    session = _SweepSession([fix_case, survivor], [closed], rows)

    from app.services.ctem.repairs import device_case_fold_repair as repair

    async def flush() -> None:
        return None

    session.flush = flush  # type: ignore[attr-defined]

    async def accepted(*_a: object) -> int:
        return 0

    monkeypatch.setattr(repair, "note_accepted_devices", accepted)

    # The #5572c steps (stored signals, re-keyed survivors, same fix, stale cards) have their own tests;
    # this one reads the sweep the boot repair runs.
    async def no_signals(*_a: object) -> dict[str, int]:
        return {"signals_repaired": 0, "signals_split": 0}

    async def none(*_a: object) -> int:
        return 0

    monkeypatch.setattr(repair, "repair_signal_cves", no_signals)
    for step in ("repoint_orphan_signals", "refold_rekeyed_survivors", "fold_same_fix", "refresh_stale_cards"):
        monkeypatch.setattr(repair, step, none)
    out = await repair.repair_vertical(cast("AsyncSession", session), "cyber", now=NOW)

    assert out["merged"] == 1
    assert merges == [
        {
            "organization_id": ORG,
            "vertical": "cyber",
            "target_id": fix_case.id,
            "source_ids": [survivor.id],
            "actor": merges[0]["actor"],
            "reason": duplicate_merge.FIX_MERGE_REASON,
            "now": NOW,
        }
    ]
    assert superseded == [fix_case.id]
    # #5987 moved the version past 5606, so a deployment that ran 5606 runs the repair once more.
    assert repair.UPGRADE_REPAIR_VERSION == "5987"
