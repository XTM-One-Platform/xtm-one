# SPDX-License-Identifier: Apache-2.0

"""#5971: a case accepted as a risk on its CVE key holds a member's signal that brings no new fact."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.assets import settled_devices
from app.services.ctem.assets.settled_devices import Devices
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.risks import accepted_device as accepted
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks import case_keys, decision_subject
from app.services.ctem.risks.decision_subject import Member
from app.services.ctem.scoping import admission, fix_resolution, open_cases, opening_pause, pending_events
from app.services.ctem.scoping import decided_hold as decided
from app.services.ctem.scoping import resolved_sighting as sighting
from app.services.ctem.scoping import settled_relevance as settled

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 16, 17, 30, tzinfo=UTC)
ORG = uuid.uuid4()
CVE = "CVE-2007-4559"
DEVICE = "WKS-0042.corp.example"
OTHER_DEVICE = "wks-0099.corp.example"
FIXED = "3.12.1"
UNTIL = datetime(2027, 3, 16, tzinfo=UTC)


def _signal(
    *,
    device: str = DEVICE,
    cvss: float = 6.8,
    epss: float = 0.02,
    fixed: str = FIXED,
    **evidence: Any,
) -> CtemSignal:
    """An active (Defender) per-device vulnerability signal on *CVE*."""
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path="new_vulnerability",
        lens="inside",
        subject_kind="asset",
        subject_ref=device,
        subject_label=device,
        source_provider="defender",
        evidence={"cve": CVE, "cvss": cvss, "epss": epss, "fixed_version": fixed, **evidence},
        state="confirmed",
        case_id=None,
        updated_at=None,
        observed_at=NOW,
        last_seen_at=NOW,
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}},
    )
    return cast("CtemSignal", SimpleNamespace(**base))


def _cve_keys() -> list[str]:
    fix = fix_resolution.fix_of(_signal())
    return list(dict.fromkeys([fix.key, case_keys.canonical_key(fix.key), *fix.aliases]))


def _accepted_case(until: datetime = UNTIL, keys: list[str] | None = None, demo: bool = False) -> CtemCase:
    """A patch case keyed by its CVE, accepted as a risk for its whole set of devices."""
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=keys if keys is not None else [case_keys.canonical_key(_cve_keys()[0])],
        pinned_issues=[],
        state="accepted_risk",
        state_since=NOW - timedelta(days=2),
        owner_user_id=uuid.uuid4(),
        accepted_reason="compensating control",
        accepted_until=until,
        demo=demo,
    )


def _entry(case: CtemCase, members: list[tuple[Member, str]], **facts: Any) -> ledger.Entry:
    """The ledger entry (#6744) *case* gets when it is accepted holding *members*."""
    keys = [str(key) for key in case.keys]
    known = {"kev": False, "pir": False, "cvss": 6.8, "epss": 0.02, **facts}
    return ledger.Entry(
        id=uuid.uuid4(),
        origin="case",
        case_id=case.id,
        title=case.title,
        keys=frozenset(keys),
        items=tuple(ledger.case_items(keys, members, [])),
        facts=known,
        owner_user_id=case.owner_user_id,
        owner_group_id=None,
        owner_name="",
        expires_at=case.accepted_until,
    )


def _members(**facts: Any) -> dict[str, Any]:
    return {
        "members": [
            Member(decision_subject.subject_of("asset", DEVICE), frozenset({CVE}), Devices((DEVICE.lower(),)), {})
        ],
        "subjects": {decision_subject.subject_of("asset", DEVICE)},
        "facts": {"kev": False, "pir": False, "cvss": 6.8, "epss": 0.02, **facts},
        "fixed_versions": {FIXED},
    }


class _Session:
    """No row for any read; records what is added."""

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
    held = [(member, "") for member in _members()["members"]]
    state: dict[str, Any] = {"taken": 0, "cases": [_accepted_case()], "held": held, "facts": {}}

    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        state["taken"] += 1
        return False  # stop before the insert: a taken token means the loop went on to open a case

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    async def not_declared(*_a: object, **_k: object) -> bool:
        return False

    async def in_force(_db: object, _org: object, _vertical: str, *, now: datetime) -> tuple[ledger.Entry, ...]:
        return tuple(_entry(c, state["held"], **state["facts"]) for c in state["cases"] if c.accepted_until > now)

    async def nothing_owed(*_a: object, **_k: object) -> bool:
        return False

    async def no_inventory_hit(*_a: object, **_k: object) -> dict[str, tuple[str, ...]]:
        return {}

    async def owner(*_a: object, **_k: object) -> str:
        return "Owner"

    from app.services.ctem.cases import case_drift_declared as drift

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", nothing)
    monkeypatch.setattr(case_open, "_exposure_case", nothing)
    monkeypatch.setattr(drift, "drop_if_declared", not_declared)
    monkeypatch.setattr(settled, "settled_case_for_key", nothing)
    monkeypatch.setattr(decided, "decided_case_for_key", nothing)
    monkeypatch.setattr(ledger, "entries_in_force", in_force)
    monkeypatch.setattr(ledger, "fill_owed", nothing_owed)
    monkeypatch.setattr(settled_devices, "_candidates", no_inventory_hit)
    monkeypatch.setattr(ledger, "owner_name", owner)
    return state


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.mark.asyncio
async def test_a_member_signal_with_no_new_fact_is_held_on_the_accepted_cve_case(opening: dict[str, Any]) -> None:
    case = opening["cases"][0]
    assert fix_resolution.fix_of(_signal()).kind == "patch"
    assert not any(k.startswith(case_keys.DEVICE_KEY_PREFIX) for k in case.keys)
    session = _Session()
    signal = _signal()
    assert (
        await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=NOW) is None
    )
    assert opening["taken"] == 0  # no case opened, so no gate and no SLA
    assert signal.state == "watchlist" and signal.case_id is None
    decision = signal.decision or {}
    assert decision["outcome"] == "watchlist"
    assert decision["reason_code"] == accepted.ACCEPTED_SAME_DEVICES_CODE == "accepted_same_devices"
    held = {"owner": "Owner", "until": "2027-03-16", "case_id": str(case.id)}
    params = dict(decision["reason_params"])
    assert params.pop("entry_id")
    assert params == {**held, "cvss_step": 1.0, "epss_step": 0.1}
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind, e.reason) for e in events] == [(case.id, "signal", accepted.SIGHTING_NOTE)]
    assert events[0].to_value == "held_accepted"
    assert events[0].issue == f"signal:{signal.id}"
    # No state change, no member added, no case written.
    assert case.state == "accepted_risk"
    assert [r for r in session.added if isinstance(r, (CtemCaseIssue, CtemCase))] == []


@pytest.mark.asyncio
async def test_an_expired_acceptance_opens_a_case(opening: dict[str, Any]) -> None:
    opening["cases"] = [_accepted_case(until=NOW - timedelta(days=1))]
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_device_that_is_not_a_member_is_decided_as_today(opening: dict[str, Any]) -> None:
    signal = _signal(device=OTHER_DEVICE)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [{"kev": True}, {"cvss": 7.8}, {"epss": 0.12}, {"pir": ["pir-1"]}, {"verdict": "proven"}],
)
async def test_a_kev_a_pir_a_proof_or_a_score_rise_opens_a_case(
    opening: dict[str, Any], evidence: dict[str, Any]
) -> None:
    signal = _signal(**evidence)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


# ── #6407: a fixed version is not a new fact for an acceptance ─────────────


def _edr_members() -> dict[str, Any]:
    """EDR members record no fixed version; one other member (OpenCTI) recorded 6.23."""
    return {**_members(), "fixed_versions": {"6.23"}}


@pytest.mark.asyncio
async def test_a_member_signal_naming_a_fixed_version_no_member_recorded_is_held(opening: dict[str, Any]) -> None:
    case = opening["cases"][0]
    session = _Session()
    signal = _signal(fixed="7.13")
    assert (
        await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=NOW) is None
    )
    assert opening["taken"] == 0  # no twin case
    assert signal.state == "watchlist" and signal.case_id is None
    assert (signal.decision or {})["reason_code"] == accepted.ACCEPTED_SAME_DEVICES_CODE
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind) for e in events] == [(case.id, "signal")]
    assert [r for r in session.added if isinstance(r, (CtemCaseIssue, CtemCase))] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", [{"pir": ["pir-1"]}, {"verdict": "proven"}, {"cvss": 7.8}])
async def test_a_new_fixed_version_with_a_new_fact_still_opens_a_case(
    opening: dict[str, Any], evidence: dict[str, Any]
) -> None:
    signal = _signal(fixed="7.13", **evidence)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_new_fixed_version_after_the_acceptance_ends_opens_a_case(opening: dict[str, Any]) -> None:
    opening["cases"] = [_accepted_case(until=NOW - timedelta(days=1))]
    signal = _signal(fixed="7.13")
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


def test_a_case_closed_by_decision_still_weighs_a_new_fixed_version() -> None:
    """#5961 keeps its rule: the decided hold calls new_decision_fact with the fixed version weighed."""
    signal = _signal(fixed="7.13")
    assert decided.new_decision_fact(signal, _edr_members()) == "fixed version 7.13, none recorded on the decided case"
    assert decided.new_decision_fact(signal, _edr_members(), weigh_fixed_version=False) == ""


@pytest.mark.asyncio
async def test_an_accepted_case_of_another_cve_holds_nothing(opening: dict[str, Any]) -> None:
    opening["cases"] = [_accepted_case(keys=["patch:vulnerability/cve-2026-0001"])]
    opening["held"] = []
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_the_5618_passive_hold_still_answers_when_no_acceptance_holds(
    opening: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    opening["cases"] = []
    resolved = _accepted_case()

    async def held(_db: object, signal: Any, **_k: object) -> Any:
        signal.state = "watchlist"
        signal.decision = {**signal.decision, "reason_code": admission.RESOLVED_NO_NEW_FACT_CODE}
        return resolved

    monkeypatch.setattr(sighting, "hold_on_resolved", held)
    signal = _signal(passive=True)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert (signal.decision or {})["reason_code"] == "resolved_no_new_fact"
    assert opening["taken"] == 0
