"""One patch case per fix across devices (#5558, point 4).

One vulnerability read produced one open case per laptop titled ``Patch <host>`` (no CVE, no fix
named), two of them on one host for two CVEs closed by the same fix (removing an end-of-life
runtime). A device signal naming two CVEs or more and one named fix now keys on that fix
(``patch:fix/<product>/<fix>``), titled with the fix, so the devices that need it are members of one
case; without a named fix the per-device case stays. The sweep folds the per-device cases already
open the same way, the #5409 single-CVE fold untouched.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import device_patch_folds, duplicate_merge
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import case_fix, fix_resolution, open_cases, pending_events

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
CVE_A = "CVE-2026-70001"
CVE_B = "CVE-2026-70002"
FIX = "Remove the end-of-life runtime"
PRODUCT = "legacy runtime 6"
FIX_EVIDENCE: dict[str, Any] = {"cves": [CVE_A, CVE_B], "software": [PRODUCT], "recommended_update": FIX}


def _signal(ref: str, **kw: Any) -> CtemSignal:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="asset",
        subject_ref=ref,
        subject_label=ref,
        evidence={},
        state="confirmed",
        case_id=None,
        updated_at=None,
        decision={"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": 72, "scope": {}},
    )
    base.update(kw)
    return cast("CtemSignal", SimpleNamespace(**base))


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


def _db(session: object) -> AsyncSession:
    return cast("AsyncSession", session)


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


# --- The key ----------------------------------------------------------------------


def test_one_fix_on_eight_hosts_is_one_key_and_one_title_naming_the_fix() -> None:
    fixes = [fix_resolution.fix_of(_signal(f"laptop-{n}", evidence=dict(FIX_EVIDENCE))) for n in range(8)]
    assert {f.key for f in fixes} == {f"patch:fix/{PRODUCT}/{FIX.lower()}"}
    assert {f.title for f in fixes} == {f"{FIX} ({PRODUCT})"}
    assert all(f.kind == "patch" and "laptop" not in f.title for f in fixes)


def test_two_cves_of_one_fix_on_one_host_are_one_key() -> None:
    both = fix_resolution.fix_of(_signal("laptop-a", evidence=dict(FIX_EVIDENCE)))
    again = fix_resolution.fix_of(
        _signal("laptop-a", evidence={**FIX_EVIDENCE, "cves": [CVE_B, CVE_A, "CVE-2026-70003"]})
    )
    assert both.key == again.key


def test_a_fixed_version_with_the_product_names_the_fix() -> None:
    evidence = {"cves": [CVE_A, CVE_B], "software": [PRODUCT], "fixed_version": "6.0.36"}
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence=evidence))
    assert fix.key == f"patch:fix/{PRODUCT}/6.0.36"
    assert fix.title == f"Apply 6.0.36 to {PRODUCT}"


def test_a_bare_update_id_reads_as_the_fix_to_apply() -> None:
    evidence = {"cves": [CVE_A, CVE_B], "software": [PRODUCT], "recommended_update": "KB5050001"}
    assert fix_resolution.fix_of(_signal("laptop-a", evidence=evidence)).title == f"Apply KB5050001 to {PRODUCT}"


def test_no_named_fix_keeps_the_per_device_case() -> None:
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence={"cves": [CVE_A, CVE_B], "software": [PRODUCT]}))
    assert fix.key == "patch:asset/laptop-a"
    assert fix.title == "Patch laptop-a"


def test_a_fixed_version_without_a_product_is_no_named_fix() -> None:
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence={"cves": [CVE_A, CVE_B], "fixed_version": "6.0.36"}))
    assert fix.key == "patch:asset/laptop-a"


def test_an_advisory_paragraph_is_no_named_fix() -> None:
    advisory = (
        "Update the runtime to the latest version. See https://vendor.example/advisory for the list of "
        f"affected releases ({CVE_A})."
    )
    evidence = {"cves": [CVE_A, CVE_B], "software": [PRODUCT], "recommended_update": advisory}
    assert fix_resolution.fix_of(_signal("laptop-a", evidence=evidence)).key == "patch:asset/laptop-a"


def test_a_device_signal_of_one_cve_still_keys_on_the_cve() -> None:
    # #5409 untouched: a named fix never takes a single-CVE device signal away from its CVE case.
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence={**FIX_EVIDENCE, "cves": [CVE_A]}))
    assert fix.key == f"patch:vulnerability/{CVE_A.lower()}"


# --- The sweep folds per-device cases of one fix -------------------------------------


def _fix() -> case_fix.CaseFix:
    found = fix_resolution.device_fix_of(_signal("laptop-a", evidence=dict(FIX_EVIDENCE)))
    assert found is not None
    return found


def test_per_device_cases_of_one_fix_fold_into_the_open_fix_case() -> None:
    fix = _fix()
    target = _case([fix.key], NOW - timedelta(days=3), title=fix.title)
    a = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2))
    b = _case(["patch:asset/laptop-b"], NOW - timedelta(days=1), title="Patch laptop-b")
    two = [CVE_A, CVE_B]
    folds = device_patch_folds.device_fix_folds([b, target, a], {a.id: two, b.id: two}, {a.id: fix, b.id: fix})
    assert folds == [(target, [a, b], fix)]


def test_per_device_cases_of_one_fix_with_no_fix_case_fold_into_the_oldest() -> None:
    fix = _fix()
    a = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2))
    b = _case(["patch:asset/laptop-b"], NOW - timedelta(days=1), title="Patch laptop-b")
    two = [CVE_A, CVE_B]
    assert device_patch_folds.device_fix_folds([b, a], {a.id: two, b.id: two}, {a.id: fix, b.id: fix}) == [
        (a, [b], fix)
    ]


def test_a_two_cve_device_case_without_a_fix_and_a_single_cve_case_stay() -> None:
    fix = _fix()
    target = _case([fix.key], NOW - timedelta(days=3), title=fix.title)
    no_fix = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2))
    one_cve = _case(["patch:asset/laptop-b"], NOW - timedelta(days=1), title="Patch laptop-b")
    folds = device_patch_folds.device_fix_folds(
        [target, no_fix, one_cve], {no_fix.id: [CVE_A, CVE_B], one_cve.id: [CVE_A]}, {one_cve.id: fix}
    )
    assert folds == []


class _SweepSession:
    """Answers the open cases, then the signals of the per-device cases."""

    def __init__(self, cases: list[CtemCase], rows: list[tuple[Any, ...]]) -> None:
        self.cases, self.rows = cases, rows

    def add(self, _row: object) -> None:
        """The history line of the SLA the fold moved (#6869)."""

    async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        if "ctem_signals" in str(statement):
            rows = self.rows
            return SimpleNamespace(all=lambda: rows)
        cases = self.cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()


@pytest.mark.asyncio
async def test_the_sweep_rekeys_the_oldest_per_device_case_on_the_fix_and_keeps_the_urgency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2), severity="P2", sla_due_at=NOW + timedelta(days=3))
    b = _case(
        ["patch:asset/laptop-b"],
        NOW - timedelta(days=1),
        title="Patch laptop-b",
        severity="P1",
        sla_due_at=NOW + timedelta(hours=10),
    )
    # A two-CVE device case whose signals name no fix stays apart.
    c = _case(["patch:asset/laptop-c"], NOW - timedelta(hours=5), title="Patch laptop-c")
    merges: list[dict[str, Any]] = []

    from app.services.ctem.cases import case_merge

    async def merge_cases(_session: object, **kw: Any) -> CtemCase:
        merges.append(kw)
        return a

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)
    monkeypatch.setattr(open_cases, "hold_key_lock", nothing)
    rows = [
        (a.id, dict(FIX_EVIDENCE), "laptop-a", "laptop-a"),
        (b.id, dict(FIX_EVIDENCE), "laptop-b", "laptop-b"),
        (c.id, {"cves": [CVE_A, CVE_B], "software": [PRODUCT]}, "laptop-c", "laptop-c"),
    ]
    events = pending_events.PendingEvents()
    merged = await duplicate_merge.merge_open_duplicates(
        _db(_SweepSession([a, b, c], rows)), vertical="cyber", events=events, now=NOW
    )
    assert merged == 1
    assert len(merges) == 1
    call = merges[0]
    assert call["target_id"] == a.id and call["source_ids"] == [b.id]
    assert call["actor"] == SYSTEM_ACTOR and call["reason"] == duplicate_merge.FIX_MERGE_REASON
    assert duplicate_merge.FIX_MERGE_REASON == "per-device patch case of the same fix (#5558)"
    fix = _fix()
    assert a.keys == [fix.key, "patch:asset/laptop-a"]
    assert a.title == fix.title
    assert a.severity == "P1"
    assert a.sla_due_at == NOW + timedelta(hours=10)
    assert c.keys == ["patch:asset/laptop-c"]
    assert "cyber" in events.verticals


@pytest.mark.asyncio
async def test_the_sweep_leaves_per_device_cases_naming_different_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _case(["patch:asset/laptop-a"], NOW - timedelta(days=2))
    b = _case(["patch:asset/laptop-b"], NOW - timedelta(days=1), title="Patch laptop-b")
    from app.services.ctem.cases import case_merge

    async def merge_cases(_session: object, **_kw: Any) -> CtemCase:
        raise AssertionError("no merge expected")

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)
    other = {**FIX_EVIDENCE, "recommended_update": "Upgrade to runtime 8"}
    rows = [
        (a.id, dict(FIX_EVIDENCE), "laptop-a", "laptop-a"),
        (a.id, other, "laptop-a", "laptop-a"),
        (b.id, dict(FIX_EVIDENCE), "laptop-b", "laptop-b"),
    ]
    session = _SweepSession([a, b], rows)
    assert await duplicate_merge.merge_open_duplicates(_db(session), vertical="cyber", events=None, now=NOW) == 0
