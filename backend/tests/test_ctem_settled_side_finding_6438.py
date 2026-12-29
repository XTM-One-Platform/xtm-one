# SPDX-License-Identifier: Apache-2.0

"""#6438: a device side finding on flaws already settled not relevant is held, not opened as a new case."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.scoping import settled_relevance as settled

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=UTC)
ORG = uuid.uuid4()
FIRST, SECOND = "CVE-2025-2760", "CVE-2025-5473"
DEVICE = "host-a.corp.example"


def _key(cve: str) -> str:
    return f"patch:vulnerability/{cve.lower()}"


def _signal(*cves: str, gate_cvss: float | None = None, provider: str = "xtm_one", **evidence: Any) -> CtemSignal:
    """A side finding on a device, recorded from another case, with the running version the gate asks for."""
    checks = [] if gate_cvss is None else [{"rule": "cvss_min", "value": gate_cvss, "source": "opencti"}]
    return cast(
        "CtemSignal",
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=ORG,
            trigger_path="new_vulnerability",
            subject_kind="asset",
            subject_ref=DEVICE,
            subject_label=DEVICE,
            source_provider=provider,
            evidence={"cves": list(cves), "running_version": "2.10.36", "found_on_case": "c-1", **evidence},
            decision={"outcome": "case", "state": "confirmed", "policy_checks": checks},
            state="confirmed",
            case_id=None,
            updated_at=None,
        ),
    )


def _case(*keys: str, kind: str = "not_relevant", state: str = "resolved", age: int = 1) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        keys=list(keys),
        state=state,
        state_since=NOW - timedelta(days=age),
        resolution_kind=kind,
        demo=False,
    )


def _member(cve: str, *, cvss: float | None = 7.8, provider: str = "defender", **evidence: Any) -> SimpleNamespace:
    scores = {} if cvss is None else {"cvss": cvss}
    return SimpleNamespace(
        evidence={"cve_id": cve, **scores, **evidence}, provider=provider, subject_ref="host-z", subject_label="host-z"
    )


class _Store:
    """The resolved cases, their members and the open cases, answered per statement read."""

    def __init__(self, *cases: tuple[CtemCase, list[SimpleNamespace]], opened: tuple[CtemCase, ...] = ()) -> None:
        self.cases = sorted((case for case, _ in cases), key=lambda c: c.state_since, reverse=True)
        self.members = {case.id: members for case, members in cases}
        self.opened = list(opened)
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def execute(self, statement: Any, *_a: object, **_k: object) -> SimpleNamespace:
        columns = [c["name"] for c in statement.column_descriptions]
        params = list(statement.compile().params.values())
        if columns == ["CtemCase"]:
            rows = self.cases if "resolved" in params else self.opened
            return SimpleNamespace(scalars=lambda: iter(rows))
        members = next(self.members[v] for v in params if isinstance(v, uuid.UUID) and v in self.members)
        if "source_provider" in columns:
            facts: list[tuple[Any, ...]] = [(m.evidence, {}, "new_vulnerability", m.provider) for m in members]
            return SimpleNamespace(all=lambda: facts)
        return SimpleNamespace(all=lambda: members)


@pytest.fixture(autouse=True)
def _below_the_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    async def record(*_a: object, **_k: object) -> dict[str, Any]:
        return {"score": 33, "bar": 50, "relevant": False}

    monkeypatch.setattr(settled, "settled_record", record)


async def _hold(store: _Store, signal: CtemSignal) -> Any:
    fix = fix_resolution.fix_of(signal)
    keys = (fix.key, case_keys.canonical_key(fix.key), *fix.aliases)
    return await settled.hold_on_settled(cast("AsyncSession", store), signal, vertical="cyber", keys=keys, now=NOW)


def _events(store: _Store) -> list[Any]:
    return [row.case_id for row in store.added if isinstance(row, CtemCaseEvent) and row.kind == "signal"]


def test_a_device_signal_naming_several_cves_is_keyed_on_its_device() -> None:
    assert fix_resolution.fix_of(_signal(FIRST, SECOND)).key == f"patch:asset/{DEVICE}"


@pytest.mark.asyncio
async def test_two_cves_one_case_settled_are_held() -> None:
    case = _case(_key(FIRST), _key(SECOND))
    store = _Store((case, [_member(FIRST), _member(SECOND)]))
    signal = _signal(FIRST, SECOND, gate_cvss=8.8)
    assert await _hold(store, signal) is case
    assert signal.state == "watchlist"
    decision = signal.decision or {}
    assert decision["outcome"] == "watchlist"
    assert decision["reason_code"] == "settled_not_relevant"
    assert decision["reason_params"]["case_id"] == str(case.id)
    assert _events(store) == [case.id]


@pytest.mark.asyncio
async def test_two_cves_settled_on_two_cases_are_held_and_recorded_on_both() -> None:
    first, second = _case(_key(FIRST)), _case(_key(SECOND), age=2)
    store = _Store((first, [_member(FIRST)]), (second, [_member(SECOND)]))
    signal = _signal(FIRST, SECOND)
    assert await _hold(store, signal) is first
    assert _events(store) == [first.id, second.id]
    assert str(second.id) in (signal.decision or {})["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["", "fixed", "closed_by_decision"])
async def test_one_cve_not_settled_opens(kind: str) -> None:
    """The second CVE has no resolved case, or its newest one closed another way."""
    cases = [(_case(_key(FIRST)), [_member(FIRST)])]
    if kind:
        cases.append((_case(_key(SECOND), kind=kind), [_member(SECOND)]))
    store = _Store(*cases)
    signal = _signal(FIRST, SECOND)
    assert await _hold(store, signal) is None
    assert signal.state == "confirmed" and store.added == []


@pytest.mark.asyncio
async def test_a_cve_an_open_case_works_is_not_settled() -> None:
    settled_case = _case(_key(FIRST), _key(SECOND))
    store = _Store((settled_case, [_member(FIRST)]), opened=(_case(_key(SECOND), state="scoping"),))
    assert await _hold(store, _signal(FIRST, SECOND)) is None


@pytest.mark.asyncio
async def test_a_new_fact_on_one_of_the_cases_opens() -> None:
    """KEV was carried by the first case only: the signal may bring it for the second."""
    first, second = _case(_key(FIRST)), _case(_key(SECOND), age=2)
    store = _Store((first, [_member(FIRST, kev=True)]), (second, [_member(SECOND)]))
    signal = _signal(FIRST, SECOND, kev=True)
    assert await _hold(store, signal) is None
    assert signal.state == "confirmed" and store.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("named", "held"), [((FIRST, SECOND), True), ((FIRST, SECOND, "CVE-2026-10001"), False)])
async def test_a_settled_device_case_holds_only_the_cves_its_members_name(named: tuple[str, ...], held: bool) -> None:
    """Closed on the device key alone, never folded into a CVE case: the same flaws again, or one more."""
    case = _case(f"patch:asset/{DEVICE}")
    store = _Store((case, [_member(FIRST), _member(SECOND)]))
    assert (await _hold(store, _signal(*named)) is case) is held


@pytest.mark.asyncio
async def test_a_shared_fix_never_settles_a_cve_its_case_did_not_weigh() -> None:
    signal = _signal(FIRST, SECOND, recommended_update="KB5000001")
    key = fix_resolution.fix_of(signal).key
    assert key.startswith(fix_resolution.FIX_KEY_PREFIX)
    assert await _hold(_Store((_case(key), [_member(FIRST)])), signal) is None
    case = _case(key)
    assert await _hold(_Store((case, [_member(FIRST), _member(SECOND)])), signal) is case


@pytest.mark.asyncio
async def test_another_source_s_higher_score_is_no_new_fact() -> None:
    """The member held 7.8 from Defender; the gate read 8.8 in OpenCTI for the side finding."""
    case = _case(_key(SECOND))
    store = _Store((case, [_member(SECOND)]))
    signal = _signal(SECOND, gate_cvss=8.8)
    assert await _hold(store, signal) is case
    assert (signal.decision or {})["reason_code"] == "settled_not_relevant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signal",
    [
        _signal(SECOND, provider="defender", cvss=8.8),
        _signal(SECOND, gate_cvss=8.8, kev=True),
        _signal(SECOND, gate_cvss=8.8, pir_floor_met=True),
        _signal(SECOND, gate_cvss=8.8, verdict="exploitable"),
    ],
)
async def test_a_same_source_rise_or_another_new_fact_opens(signal: CtemSignal) -> None:
    store = _Store((_case(_key(SECOND)), [_member(SECOND)]))
    assert await _hold(store, signal) is None
    assert signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_gate_score_rises_over_the_same_gate_source() -> None:
    """A member whose own score is OpenCTI's is the baseline of the next OpenCTI score, whatever Defender said."""
    store = _Store((_case(_key(SECOND)), [_member(SECOND, provider="opencti"), _member(SECOND, cvss=9.8)]))
    assert await _hold(store, _signal(SECOND, gate_cvss=8.8)) is None


@pytest.mark.asyncio
async def test_a_score_when_the_members_held_none_is_still_new() -> None:
    store = _Store((_case(_key(SECOND)), [_member(SECOND, cvss=None)]))
    assert await _hold(store, _signal(SECOND, gate_cvss=8.8)) is None
