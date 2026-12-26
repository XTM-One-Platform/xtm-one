# SPDX-License-Identifier: Apache-2.0

"""#5935: a device accepted as a risk for a CVE or fix never joins an open case of that CVE or fix."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services import ctem_accepted_device as accepted
from app.services import ctem_case_loop as loop
from app.services import ctem_case_opening as case_opening

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
ORG = uuid.uuid4()
DEVICE = "lapt-fili-0073"
CVE_A = "CVE-2023-38180"
CVE_B = "CVE-2023-36049"
CVE_C = "CVE-2024-21409"
RUNTIME_FIX = "Remove the end-of-life .NET 6 runtime"


def _signal(cve: str, fix: str = RUNTIME_FIX, device: str = DEVICE) -> CtemSignal:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="asset",
        subject_ref=device,
        subject_label=device,
        source_provider="defender",
        evidence={"cve": cve, "recommended_update": fix},
        state="confirmed",
        case_id=None,
        updated_at=None,
        observed_at=NOW,
        last_seen_at=NOW,
        dedupe_key=f"defender:{device}:{cve}",
        decision={"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": 72, "scope": {}},
    )
    return cast("CtemSignal", SimpleNamespace(**base))


def _accepted_case(until: datetime) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {DEVICE}",
        remediation_kind="patch",
        keys=[f"patch:asset/{DEVICE}"],
        pinned_issues=[],
        state="accepted_risk",
        state_since=NOW - timedelta(days=3),
        owner_user_id=uuid.uuid4(),
        accepted_reason="compensating control",
        accepted_until=until,
        demo=False,
    )


def _open_case() -> CtemCase:
    fix_key = loop.device_fix_of(_signal(CVE_A))
    assert fix_key is not None
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {CVE_A}",
        remediation_kind="patch",
        keys=[f"patch:vulnerability/{CVE_A.lower()}", fix_key.key],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW - timedelta(days=1),
        fixed_versions={},
        product_label=".NET",
        demo=False,
    )


class _Session:
    """Answers the accepted cases of the device for every select; records what is added."""

    def __init__(self, rows: list[CtemCase]) -> None:
        self.rows = rows
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        rows = list(self.rows)
        return SimpleNamespace(scalars=lambda: iter(rows), all=list, scalar=lambda: None)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    open_case = _open_case()
    state: dict[str, Any] = {"open": open_case, "cves": [CVE_A], "taken": 0, "retitled": 0}

    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        state["taken"] += 1
        return False

    async def no_lock(*_a: object, **_k: object) -> None:
        return None

    async def not_declared(*_a: object, **_k: object) -> bool:
        return False

    async def open_for_key(*_a: object, **_k: object) -> CtemCase:
        return cast("CtemCase", state["open"])

    async def reads(_db: object, cases: list[CtemCase]) -> tuple[dict[Any, list[str]], dict[Any, Any]]:
        fix = loop.device_fix_of(_signal(CVE_A))
        return {c.id: list(state["cves"]) for c in cases}, {c.id: fix for c in cases}

    async def owner(*_a: object, **_k: object) -> str:
        return "Owner"

    async def no_flag(*_a: object, **_k: object) -> list[Any]:
        return []

    async def retitle(*_a: object, **_k: object) -> None:
        state["retitled"] += 1

    from app.services import ctem_case_drift_declared as drift
    from app.services import ctem_patch_case_title as title

    monkeypatch.setattr(case_opening, "is_on", is_on)
    monkeypatch.setattr(case_opening, "take_opening_token", take)
    monkeypatch.setattr(loop, "hold_key_lock", no_lock)
    monkeypatch.setattr(loop, "_open_case_for_key", open_for_key)
    monkeypatch.setattr(loop, "_device_patch_case_reads", reads)
    monkeypatch.setattr(loop, "flag_decisions_on_join", no_flag)
    monkeypatch.setattr(drift, "drop_if_declared", not_declared)
    monkeypatch.setattr(title, "retitle_patch_case", retitle)
    monkeypatch.setattr(accepted, "owner_name", owner)
    return state


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


def _issues(session: _Session) -> list[CtemCaseIssue]:
    return [r for r in session.added if isinstance(r, CtemCaseIssue)]


def _held_on(session: _Session, signal: CtemSignal, case: CtemCase, world: dict[str, Any]) -> None:
    """The signal joined nothing, the open case gained no member, the sighting is on the accepted case."""
    assert signal.case_id is None
    assert signal.state == "watchlist"
    decision = signal.decision or {}
    assert decision["reason_code"] == accepted.ACCEPTED_RISK_CODE == "accepted_risk"
    assert decision["reason_params"] == {"owner": "Owner", "until": "2027-03-15", "case_id": str(case.id)}
    assert _issues(session) == []
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind, e.reason) for e in events] == [(case.id, "signal", accepted.SIGHTING_NOTE)]
    assert events[0].to_value == "held_accepted"
    assert case.state == "accepted_risk"
    # The open case is untouched: no member, no retitle (the device count), no new key.
    assert world["retitled"] == 0
    assert world["taken"] == 0


ACCEPTED_UNTIL = datetime(2027, 3, 15, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_signal_for_the_accepted_cve_joins_no_case(world: dict[str, Any]) -> None:
    case = _accepted_case(ACCEPTED_UNTIL)
    session = _Session([case])
    keys_before = list(world["open"].keys)
    signal = _signal(CVE_A)
    assert await loop.open_from_signal(_db(session), signal, now=NOW) is None
    _held_on(session, signal, case, world)
    assert world["open"].keys == keys_before


@pytest.mark.asyncio
async def test_a_signal_for_another_cve_of_the_accepted_fix_joins_no_case(world: dict[str, Any]) -> None:
    case = _accepted_case(ACCEPTED_UNTIL)
    session = _Session([case])
    signal = _signal(CVE_B)
    assert await loop.open_from_signal(_db(session), signal, now=NOW) is None
    _held_on(session, signal, case, world)


@pytest.mark.asyncio
async def test_an_expired_acceptance_joins_as_before(world: dict[str, Any]) -> None:
    session = _Session([_accepted_case(NOW - timedelta(days=1))])
    signal = _signal(CVE_A)
    joined = await loop.open_from_signal(_db(session), signal, now=NOW)
    assert joined is world["open"]
    assert signal.case_id == world["open"].id
    assert [i.case_id for i in _issues(session)] == [world["open"].id]


@pytest.mark.asyncio
async def test_an_unrelated_cve_and_fix_joins_as_before(world: dict[str, Any]) -> None:
    session = _Session([_accepted_case(ACCEPTED_UNTIL)])
    signal = _signal(CVE_C, fix="KB5034439")
    joined = await loop.open_from_signal(_db(session), signal, now=NOW)
    assert joined is world["open"]
    assert signal.case_id == world["open"].id


@pytest.mark.asyncio
async def test_another_device_joins_as_before(world: dict[str, Any]) -> None:
    session = _Session([])
    signal = _signal(CVE_A, device="lapt-fili-0074")
    joined = await loop.open_from_signal(_db(session), signal, now=NOW)
    assert joined is world["open"] and signal.case_id == world["open"].id


def _held_signal(cve: str) -> CtemSignal:
    signal = _signal(cve)
    signal.state = "watchlist"
    signal.decision = {"outcome": "watchlist", "state": "watchlist", "reason_code": "score_below_policy"}
    return signal


@pytest.fixture
def covering(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    async def cover(*_a: object, **_k: object) -> CtemCase:
        return cast("CtemCase", world["open"])

    async def no_scores(*_a: object, **_k: object) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(loop, "covering_case", cover)
    monkeypatch.setattr(loop, "case_scores", no_scores)
    return world


@pytest.mark.asyncio
async def test_a_held_signal_of_the_accepted_device_joins_no_covering_case(covering: dict[str, Any]) -> None:
    case = _accepted_case(ACCEPTED_UNTIL)
    session = _Session([case])
    keys_before = list(covering["open"].keys)
    signal = _held_signal(CVE_A)
    assert await loop.join_held_signal(_db(session), signal, now=NOW) is None
    _held_on(session, signal, case, covering)
    assert covering["open"].keys == keys_before


@pytest.mark.asyncio
async def test_a_held_signal_joins_the_covering_case_once_the_acceptance_ended(covering: dict[str, Any]) -> None:
    session = _Session([_accepted_case(NOW - timedelta(days=1))])
    signal = _held_signal(CVE_A)
    joined = await loop.join_held_signal(_db(session), signal, now=NOW)
    assert joined is covering["open"]
    assert (signal.decision or {})["reason_code"] == loop.JOINED_OPEN_CASE_CODE


# ── the rule, pure ──────────────────────────────────────────────────────


def test_the_device_key_is_the_per_device_case_key() -> None:
    assert accepted.device_key(_signal(CVE_A)) == f"patch:asset/{DEVICE}"
    assert loop.fix_of(_signal(CVE_A)).key != accepted.device_key(_signal(CVE_A))
    software = SimpleNamespace(subject_kind="software", subject_ref=".NET")
    assert accepted.device_key(software) == ""


def test_an_acceptance_holds_until_its_end_date_only() -> None:
    assert accepted.is_valid_acceptance(_accepted_case(NOW + timedelta(minutes=1)), NOW)
    assert not accepted.is_valid_acceptance(_accepted_case(NOW), NOW)
    resolved = _accepted_case(NOW + timedelta(days=9))
    resolved.state = "resolved"
    assert not accepted.is_valid_acceptance(resolved, NOW)


def test_the_overlap_is_the_cve_first_then_the_fix() -> None:
    assert accepted.accepted_overlap({CVE_A}, set(), {CVE_A}, set()) == f"CVE {CVE_A}"
    assert accepted.accepted_overlap({CVE_B}, {"patch:fix/-/x"}, {CVE_A}, {"patch:fix/-/x"}) == "fix patch:fix/-/x"
    assert accepted.accepted_overlap({CVE_C}, {"patch:fix/-/y"}, {CVE_A}, {"patch:fix/-/x"}) == ""
