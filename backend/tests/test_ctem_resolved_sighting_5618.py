# SPDX-License-Identifier: Apache-2.0

"""#5618: a passive sighting with no new fact never reopens a resolved case on its key."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.scoping import admission, open_cases, opening_pause, pending_events, surface_source
from app.services.ctem.scoping import resolved_sighting as sighting
from app.services.organization.profile import AttackSurfacePass

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
ORG = uuid.uuid4()
HOST = "vpn.corp.example"
PROVEN = NOW - timedelta(days=4)


def _signal(*, ports: list[str] | None = None, passive: bool = True, **evidence: Any) -> CtemSignal:
    ev: dict[str, Any] = {"ports": ports if ports is not None else ["443/tcp", "8443/tcp"], **evidence}
    if passive:
        ev.update({"source": "attack_surface", "provider": "shodan"})
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref=HOST,
        subject_label=HOST,
        source_provider="shodan" if passive else "nmap",
        evidence=ev,
        state="confirmed",
        case_id=None,
        updated_at=None,
        observed_at=NOW,
        last_seen_at=NOW,
        decision={"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": 72, "scope": {}},
    )
    return cast("CtemSignal", SimpleNamespace(**base))


def _resolved(kind: str = "not_exposed", **kw: Any) -> CtemCase:
    validations = [{"provider": "nmap", "ref": "scan-1", "result": "not_exposed", "at": PROVEN.isoformat()}]
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Close the exposure of {HOST}",
        remediation_kind="manual",
        keys=[f"close_exposure:asset/{HOST}"],
        pinned_issues=[],
        state="resolved",
        state_since=PROVEN + timedelta(hours=1),
        resolution_kind=kind,
        validations=validations if kind == "not_exposed" else [],
        demo=False,
    )
    base.update(kw)
    return CtemCase(**base)


KNOWN = ["443/tcp", "8443/tcp"]


# ── the rule, pure ──────────────────────────────────────────────────────


def test_the_window_is_one_exposure_policy_field_of_90_days() -> None:
    assert AttackSurfacePass().resolved_sighting_window_days == 90 == sighting.DEFAULT_WINDOW_DAYS
    with pytest.raises(ValueError):
        AttackSurfacePass(resolved_sighting_window_days=0)


def test_a_passive_sighting_of_the_same_ports_is_no_new_fact() -> None:
    assert sighting.new_fact(_signal(), _resolved(), known=KNOWN, now=NOW) == ""
    # Closed on the owner's answer: the close is the proof.
    assert sighting.new_fact(_signal(), _resolved("closed_by_decision"), known=KNOWN, now=NOW) == ""


def test_a_port_not_in_the_resolved_evidence_is_a_new_fact() -> None:
    why = sighting.new_fact(_signal(ports=["443/tcp", "22/tcp"]), _resolved(), known=KNOWN, now=NOW)
    assert "22/tcp" in why


def test_an_active_read_is_a_new_fact() -> None:
    assert sighting.new_fact(_signal(passive=False), _resolved(), known=KNOWN, now=NOW) == "active read"


def test_a_passive_sighting_past_the_window_is_a_new_fact() -> None:
    late = PROVEN + timedelta(days=91)
    signal = _signal(last_seen=late.isoformat())
    assert "window" in sighting.new_fact(signal, _resolved(), known=KNOWN, now=late)
    # Within the window it is not.
    assert sighting.new_fact(signal, _resolved(), known=KNOWN, now=late, window_days=120) == ""


def test_a_provider_date_before_the_proof_is_never_a_new_fact() -> None:
    old = _signal(last_seen=(PROVEN - timedelta(days=20)).isoformat())
    # Whatever the window and the recording time.
    assert sighting.new_fact(old, _resolved(), known=KNOWN, now=NOW + timedelta(days=400), window_days=1) == ""


def test_without_a_provider_date_the_recording_time_counts_past_the_window_only() -> None:
    signal = _signal()
    signal.last_seen_at = PROVEN + timedelta(days=10)
    assert sighting.new_fact(signal, _resolved(), known=KNOWN, now=NOW) == ""
    signal.last_seen_at = PROVEN + timedelta(days=100)
    assert sighting.new_fact(signal, _resolved(), known=KNOWN, now=NOW) != ""


def test_the_passive_class_is_read_from_the_pass_provenance() -> None:
    assert surface_source.is_passive(_signal())
    assert not surface_source.is_passive(_signal(passive=False))
    openaev = _signal(passive=False, finding_observation="PASSIVE")
    assert surface_source.is_passive(openaev)


# ── at opening ──────────────────────────────────────────────────────────


class _Session:
    """No open case for any lookup; records what is added."""

    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        return SimpleNamespace(scalars=lambda: iter([]), all=list, scalar=lambda: None)


@pytest.fixture
def opening(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"taken": 0, "resolved": _resolved(), "known": KNOWN}

    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        state["taken"] += 1
        return False  # stop before the insert: a taken token means the loop went on to open a case

    async def no_lock(*_a: object, **_k: object) -> None:
        return None

    async def not_declared(*_a: object, **_k: object) -> bool:
        return False

    async def resolved(*_a: object, **_k: object) -> Any:
        return state["resolved"]

    async def known(*_a: object, **_k: object) -> list[str]:
        return list(state["known"])

    async def window(*_a: object, **_k: object) -> int:
        return 90

    async def no_exposure_case(*_a: object, **_k: object) -> None:
        return None

    from app.services.ctem.cases import case_drift_declared as drift

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", no_lock)
    monkeypatch.setattr(case_open, "_exposure_case", no_exposure_case)
    monkeypatch.setattr(drift, "drop_if_declared", not_declared)
    monkeypatch.setattr(sighting, "resolved_case_for_key", resolved)
    monkeypatch.setattr(sighting, "known_exposure", known)
    monkeypatch.setattr(sighting, "window_days", window)
    return state


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.mark.asyncio
async def test_no_new_fact_opens_no_case_and_records_the_sighting(opening: dict[str, Any]) -> None:
    session = _Session()
    signal = _signal(last_seen=(PROVEN - timedelta(days=20)).isoformat())
    assert (
        await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=NOW) is None
    )
    assert opening["taken"] == 0  # no case, so no gate and no SLA
    assert signal.state == "watchlist"
    assert signal.case_id is None
    decision = signal.decision or {}
    assert decision["reason_code"] == admission.RESOLVED_NO_NEW_FACT_CODE == "resolved_no_new_fact"
    assert decision["reason_params"]["case_id"] == str(opening["resolved"].id)
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind, e.to_value) for e in events] == [(opening["resolved"].id, "signal", "held_closed")]
    assert opening["resolved"].state == "resolved"
    assert not any(isinstance(r, CtemCase) for r in session.added)


@pytest.mark.asyncio
async def test_a_new_port_goes_on_to_open_a_case(opening: dict[str, Any]) -> None:
    signal = _signal(ports=["443/tcp", "3389/tcp"])
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_an_active_read_goes_on_to_open_a_case(opening: dict[str, Any]) -> None:
    signal = _signal(passive=False)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_sighting_past_the_window_goes_on_to_open_a_case(opening: dict[str, Any]) -> None:
    late = PROVEN + timedelta(days=95)
    signal = _signal(last_seen=late.isoformat())
    await case_open.open_from_signal(_db(_Session()), signal, now=late)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_no_resolved_case_on_the_key_opens_as_before(opening: dict[str, Any]) -> None:
    opening["resolved"] = None
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"
