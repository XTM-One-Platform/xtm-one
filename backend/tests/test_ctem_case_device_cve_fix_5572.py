"""A device signal naming a CVE joins the CVE or fix case; folded device keys stop joining (#5572, S2).

One end-of-life runtime removal lived in eight cases: two single-CVE cases on one device (the same
plain fix, #5573 carried over) and six ``Patch <device>`` cases whose side findings named the CVE in
prose only. A single-CVE device signal naming a plain fix now keys on its CVE case and leaves the fix
key there, so the next CVE of that fix joins it; the sweep reads the CVE from the evidence text of a
per-device case's signals; a case holding a CVE or fix key is no longer joined through the
``patch:asset/<device>`` keys it took in a fold.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import case_cves, duplicate_merge
from app.services.ctem.scoping import fix_resolution, join_keys
from app.services.ctem.scoping import open_cases as ctem_open_cases

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
CVE_A = "CVE-2026-71001"
CVE_B = "CVE-2026-71002"
FIX = "Remove the end-of-life runtime"
PRODUCT = "legacy runtime 6"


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


def _fix_key() -> str:
    return f"patch:fix/{PRODUCT}/{FIX.lower()}"


# --- The key of a single-CVE device signal naming a fix -------------------------------


def test_a_single_cve_device_signal_naming_a_fix_keys_on_the_cve_and_carries_the_fix() -> None:
    fix = fix_resolution.fix_of(
        _signal("laptop-a", evidence={"cves": [CVE_A], "software": [PRODUCT], "recommended_update": FIX})
    )
    assert fix.key == f"patch:vulnerability/{CVE_A.lower()}"
    assert fix.title == f"Patch {CVE_A}"
    assert fix.aliases == (_fix_key(),)
    assert fix.extra_keys == (_fix_key(),)


def test_a_single_cve_device_signal_without_a_fix_is_unchanged() -> None:
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence={"cves": [CVE_A], "software": [PRODUCT]}))
    assert fix.key == f"patch:vulnerability/{CVE_A.lower()}"
    assert fix.aliases == () and fix.extra_keys == ()


def test_a_device_signal_naming_no_cve_keeps_its_device_key() -> None:
    fix = fix_resolution.fix_of(_signal("laptop-a", evidence={"software": [PRODUCT], "recommended_update": FIX}))
    assert fix.key == "patch:asset/laptop-a"


# --- Joining --------------------------------------------------------------------------


class _Cases:
    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases

    async def get(self, _model: object, case_id: object, **_options: object) -> CtemCase | None:
        return next((c for c in self.cases if c.id == case_id), None)

    async def execute(self, *_a: object, **_k: object) -> SimpleNamespace:
        cases = self.cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))


@pytest.mark.asyncio
async def test_the_second_cve_of_one_fix_on_one_device_joins_the_first_cve_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first CVE's case holds the fix key it was given (extra_keys); the second CVE's signal meets it by alias.
    first = _case([f"patch:vulnerability/{CVE_A.lower()}", _fix_key()], NOW - timedelta(days=1), title=f"Patch {CVE_A}")
    second = fix_resolution.fix_of(
        _signal("laptop-a", evidence={"cves": [CVE_B], "software": [PRODUCT], "recommended_update": FIX})
    )

    async def open_cases(*_a: object, **_k: object) -> list[CtemCase]:
        return [first]

    monkeypatch.setattr(ctem_open_cases, "read_open_cases", open_cases)
    db = cast("AsyncSession", _Cases([first]))
    found = await ctem_open_cases.open_case_for_key(db, ORG, "cyber", second.key, second.aliases)
    assert found is first
    assert f"patch:vulnerability/{CVE_B.lower()}" in (first.keys or [])


@pytest.mark.asyncio
async def test_a_two_cve_device_signal_joins_the_cve_case_holding_its_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _case([f"patch:vulnerability/{CVE_A.lower()}", _fix_key()], NOW - timedelta(days=1), title=f"Patch {CVE_A}")
    both = fix_resolution.fix_of(
        _signal("laptop-b", evidence={"cves": [CVE_A, CVE_B], "software": [PRODUCT], "recommended_update": FIX})
    )
    assert both.key == _fix_key()

    async def open_cases(*_a: object, **_k: object) -> list[CtemCase]:
        return [first]

    monkeypatch.setattr(ctem_open_cases, "read_open_cases", open_cases)
    assert (
        await ctem_open_cases.open_case_for_key(cast("AsyncSession", _Cases([first])), ORG, "cyber", both.key) is first
    )


@pytest.mark.asyncio
async def test_a_folded_device_key_no_longer_joins_a_cve_case(monkeypatch: pytest.MonkeyPatch) -> None:
    # Addendum point 3: after a fold the CVE case holds patch:asset/laptop-c; a CVE-less device signal on
    # laptop-c about another product opens its own case instead of joining it.
    survivor = _case([f"patch:vulnerability/{CVE_A.lower()}", "patch:asset/laptop-c"], NOW - timedelta(days=1))

    async def open_cases(*_a: object, **_k: object) -> list[CtemCase]:
        return [survivor]

    monkeypatch.setattr(ctem_open_cases, "read_open_cases", open_cases)
    db = cast("AsyncSession", _Cases([survivor]))
    assert await ctem_open_cases.open_case_for_key(db, ORG, "cyber", "patch:asset/laptop-c") is None


@pytest.mark.asyncio
async def test_a_case_keyed_on_devices_alone_is_still_joined_by_its_device(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _case(["patch:asset/laptop-d"], NOW - timedelta(days=1))

    async def open_cases(*_a: object, **_k: object) -> list[CtemCase]:
        return [device]

    monkeypatch.setattr(ctem_open_cases, "read_open_cases", open_cases)
    db = cast("AsyncSession", _Cases([device]))
    assert await ctem_open_cases.open_case_for_key(db, ORG, "cyber", "patch:asset/laptop-d") is device


def test_join_keys_drop_device_keys_only_beside_a_cve_or_fix_key() -> None:
    assert join_keys.join_keys(SimpleNamespace(keys=["patch:vulnerability/cve-1", "patch:asset/x"])) == [
        "patch:vulnerability/cve-1"
    ]
    assert join_keys.join_keys(SimpleNamespace(keys=["patch:asset/x", "patch:asset/y"])) == [
        "patch:asset/x",
        "patch:asset/y",
    ]


# --- The sweep reads the CVE a side finding wrote in prose ----------------------------


def test_text_cves_reads_nested_evidence_text() -> None:
    evidence = {"summary": f"Same exposure as the open case of {CVE_A.lower()}", "notes": [{"text": f"see {CVE_A}"}]}
    assert case_cves.text_cves(evidence) == [CVE_A]


class _SweepSession:
    def __init__(self, cases: list[CtemCase], rows: list[tuple[Any, ...]]) -> None:
        self.cases, self.rows = cases, rows

    async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        if "ctem_signals" in str(statement):
            rows = self.rows
            return SimpleNamespace(all=lambda: rows)
        cases = self.cases
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()


class _Savepoint:
    async def __aenter__(self) -> _Savepoint:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_the_sweep_folds_per_device_cases_whose_side_findings_name_the_cve_in_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _case([f"patch:vulnerability/{CVE_A.lower()}"], NOW - timedelta(days=3), title=f"Patch {CVE_A}")
    devices = [_case([f"patch:asset/laptop-{n}"], NOW - timedelta(days=2, hours=-n)) for n in range(6)]
    merges: list[dict[str, Any]] = []

    from app.services.ctem.cases import case_merge

    async def merge_cases(_session: object, **kw: Any) -> CtemCase:
        merges.append(kw)
        return target

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)
    monkeypatch.setattr(ctem_open_cases, "hold_key_lock", nothing)
    rows = [
        (d.id, {"summary": f"{PRODUCT} end of life, same exposure as {CVE_A}"}, f"laptop-{n}", f"laptop-{n}")
        for n, d in enumerate(devices)
    ]
    merged = await duplicate_merge.merge_open_duplicates(
        cast("AsyncSession", _SweepSession([target, *devices], rows)), vertical="cyber", events=None, now=NOW
    )
    assert merged == 6
    assert len(merges) == 1
    assert merges[0]["target_id"] == target.id
    assert merges[0]["source_ids"] == [d.id for d in devices]
