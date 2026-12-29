"""A CVE signal on a device joins the CVE's patch case (#5409).

ctem.one showed one KEV CVE in two open patch cases: ``Patch CVE-...`` (three laptops, P1) and
``Patch <laptop>`` (a fourth laptop exposed through a bundled component, P3), each with its own
ticket. A device signal that names exactly one CVE now keys on ``patch:vulnerability/<cve>``, its
former per-device key never joined (a per-device case may hold other CVEs), and the sweep folds an open
single-CVE per-device patch case into the CVE case.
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
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import fix_resolution, open_cases, pending_events

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime.now(UTC).replace(microsecond=0)
ORG = uuid.uuid4()
CVE = "CVE-2026-96951"


def _signal(kind: str, ref: str, **kw: Any) -> CtemSignal:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind=kind,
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
        title=f"Patch {CVE}",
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


def test_a_device_signal_naming_one_cve_keys_on_the_cve_without_its_device_key() -> None:
    fix = fix_resolution.fix_of(_signal("asset", "laptop-d", evidence={"cve": CVE}))
    assert fix.key == "patch:vulnerability/cve-2026-96951"
    assert fix.title == f"Patch {CVE}"
    assert fix.aliases == ()


def test_the_device_signal_and_the_cve_signal_take_one_key() -> None:
    by_cve = fix_resolution.fix_of(_signal("vulnerability", CVE))
    by_device = fix_resolution.fix_of(_signal("asset", "laptop-d", evidence={"cves": [CVE.lower()]}))
    assert by_cve.key == by_device.key


def test_a_device_signal_naming_two_cves_is_unchanged() -> None:
    fix = fix_resolution.fix_of(_signal("asset", "laptop-d", evidence={"cves": [CVE, "CVE-2026-11111"]}))
    assert fix.key == "patch:asset/laptop-d"
    assert fix.title == "Patch laptop-d"
    assert fix.aliases == ()


def test_a_device_signal_naming_no_cve_is_unchanged() -> None:
    fix = fix_resolution.fix_of(_signal("asset", "laptop-d"))
    assert fix.key == "patch:asset/laptop-d"


def test_signal_cves_reads_every_spelling_once_in_order() -> None:
    signal = _signal("asset", "laptop-d", evidence={"cve": CVE, "cve_id": CVE.lower(), "cves": ["CVE-2026-22222"]})
    assert case_keys.signal_cves(signal) == [CVE, "CVE-2026-22222"]


# --- Two signals, one case ------------------------------------------------------


class _LookupSession:
    """Answers the open cases for the key lookup."""

    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        cases = self.cases
        return SimpleNamespace(scalars=lambda: iter(cases))


@pytest.mark.asyncio
async def test_the_device_signal_joins_the_open_case_the_cve_signal_opened() -> None:
    cve_case = _case([fix_resolution.fix_of(_signal("vulnerability", CVE)).key], NOW - timedelta(hours=1))
    fix = fix_resolution.fix_of(_signal("asset", "laptop-d", evidence={"cve": CVE}))
    found = await open_cases.open_case_for_key(_db(_LookupSession([cve_case])), ORG, "cyber", fix.key, fix.aliases)
    assert found is cve_case


@pytest.mark.asyncio
async def test_an_open_per_device_case_is_never_joined_through_its_former_key() -> None:
    # The per-device case may hold signals of other CVEs: it must not become keyed on this CVE.
    device_case = _case(["patch:asset/laptop-d"], NOW - timedelta(hours=1), title="Patch laptop-d")
    fix = fix_resolution.fix_of(_signal("asset", "laptop-d", evidence={"cve": CVE}))
    found = await open_cases.open_case_for_key(_db(_LookupSession([device_case])), ORG, "cyber", fix.key, fix.aliases)
    assert found is None
    assert device_case.keys == ["patch:asset/laptop-d"]
    assert device_patch_folds.is_device_patch_case(device_case)


# --- The sweep folds a per-device case ---------------------------------------


def test_a_per_device_case_of_one_cve_folds_into_the_cve_case() -> None:
    cve_case = _case(["patch:vulnerability/cve-2026-96951"], NOW - timedelta(days=2))
    device = _case(["patch:asset/laptop-d"], NOW - timedelta(days=1), title="Patch laptop-d", severity="P3")
    other = _case(["patch:asset/laptop-e"], NOW - timedelta(days=1), title="Patch laptop-e")
    folds = device_patch_folds.device_patch_folds(
        [device, cve_case, other], {device.id: [CVE], other.id: [CVE, "CVE-2026-2"]}
    )
    assert folds == [(cve_case, [device], CVE)]


def test_per_device_cases_of_one_cve_with_no_cve_case_fold_into_the_oldest() -> None:
    first = _case(["patch:asset/laptop-a"], NOW - timedelta(days=3), title="Patch laptop-a")
    second = _case(["patch:asset/laptop-b"], NOW - timedelta(days=1), title="Patch laptop-b")
    folds = device_patch_folds.device_patch_folds([second, first], {first.id: [CVE], second.id: [CVE]})
    assert folds == [(first, [second], CVE)]


def test_a_lone_per_device_case_with_no_cve_case_stays() -> None:
    device = _case(["patch:asset/laptop-d"], NOW, title="Patch laptop-d")
    assert device_patch_folds.device_patch_folds([device], {device.id: [CVE]}) == []


def test_only_patch_cases_on_device_keys_alone_are_per_device_cases() -> None:
    assert device_patch_folds.is_device_patch_case(_case(["patch:asset/x"], NOW))
    assert not device_patch_folds.is_device_patch_case(_case(["patch:asset/x", "patch:vulnerability/cve-1-2"], NOW))
    assert not device_patch_folds.is_device_patch_case(
        _case(["close_exposure:asset/x"], NOW, remediation_kind="close_exposure")
    )


@pytest.mark.asyncio
async def test_the_sweep_folds_a_pre_existing_per_device_case_keeping_the_earliest_sla_and_most_urgent_severity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cve_case = _case(
        ["patch:vulnerability/cve-2026-96951"],
        NOW - timedelta(days=2),
        severity="P2",
        sla_due_at=NOW + timedelta(days=3),
    )
    # A per-device case opened before the fix: its row records no CVE, only its signal's evidence does.
    device = _case(
        ["patch:asset/laptop-d"],
        NOW - timedelta(days=1),
        title="Patch laptop-d",
        severity="P1",
        sla_due_at=NOW + timedelta(hours=10),
    )
    merges: list[dict[str, Any]] = []

    from app.services.ctem.cases import case_merge

    async def merge_cases(_session: object, **kw: Any) -> CtemCase:
        merges.append(kw)
        return cve_case

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)
    monkeypatch.setattr(open_cases, "hold_key_lock", nothing)

    class _SweepSession:
        def add(self, _row: object) -> None:
            """The history line of the SLA the fold moved (#6869)."""

        async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
            if "ctem_signals" in str(statement):
                rows = [(device.id, {"cve": CVE}, "laptop-d", "laptop-d")]
                return SimpleNamespace(all=lambda: rows)
            cases = [device, cve_case]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

        def begin_nested(self) -> _Savepoint:
            return _Savepoint()

    events = pending_events.PendingEvents()
    merged = await duplicate_merge.merge_open_duplicates(_db(_SweepSession()), vertical="cyber", events=events, now=NOW)
    assert merged == 1
    assert len(merges) == 1
    call = merges[0]
    assert call["target_id"] == cve_case.id and call["source_ids"] == [device.id]
    assert call["actor"] == SYSTEM_ACTOR and call["reason"] == duplicate_merge.DEVICE_MERGE_REASON
    assert cve_case.severity == "P1"
    assert cve_case.sla_due_at == NOW + timedelta(hours=10)
    assert "cyber" in events.verticals


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_per_device_case_naming_two_cves(monkeypatch: pytest.MonkeyPatch) -> None:
    cve_case = _case(["patch:vulnerability/cve-2026-96951"], NOW - timedelta(days=2))
    device = _case(["patch:asset/laptop-d"], NOW - timedelta(days=1), title="Patch laptop-d")
    from app.services.ctem.cases import case_merge

    async def merge_cases(_session: object, **_kw: Any) -> CtemCase:
        raise AssertionError("no merge expected")

    monkeypatch.setattr(case_merge, "merge_cases", merge_cases)

    class _SweepSession:
        async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
            if "ctem_signals" in str(statement):
                rows = [(device.id, {"cves": [CVE, "CVE-2026-11111"]}, "laptop-d", "laptop-d")]
                return SimpleNamespace(all=lambda: rows)
            cases = [device, cve_case]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))

        def begin_nested(self) -> _Savepoint:
            return _Savepoint()

    assert (
        await duplicate_merge.merge_open_duplicates(_db(_SweepSession()), vertical="cyber", events=None, now=NOW) == 0
    )
