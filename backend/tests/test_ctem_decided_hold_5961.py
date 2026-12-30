# SPDX-License-Identifier: Apache-2.0

"""#5961: a fix key a person closed by decision never reopens a case on a member's signal with no new fact."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.risks import case_keys, decision_subject
from app.services.ctem.scoping import (
    admission,
    fix_resolution,
    open_cases,
    opening_pause,
    pending_events,
    surface_source,
)
from app.services.ctem.scoping import decided_hold as decided
from app.services.ctem.scoping import resolved_sighting as sighting
from app.services.ctem.scoping import settled_relevance as settled

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)
ORG = uuid.uuid4()
CVE = "CVE-2007-4559"
KEY = f"patch:vulnerability/{CVE.lower()}"
DEVICE = "WKS-0042.corp.example"
OTHER_DEVICE = "wks-0099.corp.example"
CLOSED = NOW - timedelta(hours=5)
FIXED = "3.12.1"


def _signal(
    *,
    device: str = DEVICE,
    cvss: float = 6.8,
    epss: float = 0.02,
    fixed: str = FIXED,
    trigger_path: str = "vulnerable_software",
    **evidence: Any,
) -> CtemSignal:
    """An active (Defender) per-device vulnerability signal on *CVE*."""
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path=trigger_path,
        lens="inside",
        subject_kind="asset",
        subject_ref=device,
        subject_label=device,
        source_provider="defender",
        evidence={"cve_id": CVE, "cvss": cvss, "epss": epss, "fixed_version": fixed, **evidence},
        state="confirmed",
        case_id=None,
        updated_at=None,
        observed_at=NOW,
        last_seen_at=NOW,
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}},
    )
    return cast("CtemSignal", SimpleNamespace(**base))


def _signal_keys() -> list[str]:
    """The keys ``open_from_signal`` looks the signal's fix up under."""
    fix = fix_resolution.fix_of(_signal())
    return [fix.key, case_keys.canonical_key(fix.key), *fix.aliases]


def _resolved_case(kind: str = "closed_by_decision", keys: list[str] | None = None) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=keys if keys is not None else _signal_keys(),
        pinned_issues=[],
        state="resolved",
        state_since=CLOSED,
        resolution_kind=kind,
        validations=[],
        demo=False,
    )


def _members(**facts: Any) -> dict[str, Any]:
    return {
        "subjects": {decision_subject.subject_of("asset", DEVICE)},
        "facts": {"kev": False, "pir": False, "cvss": 6.8, "epss": 0.02, **facts},
        "fixed_versions": {FIXED},
    }


# ── the rule, pure ──────────────────────────────────────────────────────


def test_a_member_with_the_same_facts_brings_nothing_new() -> None:
    assert decided.new_decision_fact(_signal(), _members()) == ""
    # The subject is compared normalized, and a score rise under the step is no new fact.
    assert decided.new_decision_fact(_signal(device=DEVICE.lower(), cvss=7.5, epss=0.09), _members()) == ""


@pytest.mark.parametrize(
    ("signal", "word"),
    [
        (_signal(kev=True), "KEV"),
        (_signal(pir_floor_met=True), "PIR"),
        (_signal(cvss=7.8), "CVSS"),
        (_signal(epss=0.12), "EPSS"),
        (_signal(verdict="exploitable"), "exploitation"),
        (_signal(fixed="3.13.0"), "fixed version"),
        (_signal(device=OTHER_DEVICE), "not a member"),
    ],
)
def test_a_new_fact_or_a_new_subject_is_new(signal: CtemSignal, word: str) -> None:
    assert word in decided.new_decision_fact(signal, _members())


def test_a_signal_with_no_subject_is_never_held() -> None:
    signal = _signal()
    signal.subject_ref = ""
    assert decided.new_decision_fact(signal, _members()) == "not a member of the decided case"


def test_a_signal_with_no_fixed_version_is_not_a_new_version() -> None:
    assert decided.new_decision_fact(_signal(fixed=""), _members()) == ""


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
    state: dict[str, Any] = {"taken": 0, "case": _resolved_case(), "members": _members()}

    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def take(_vertical: str) -> bool:
        state["taken"] += 1
        return False  # stop before the insert: a taken token means the loop went on to open a case

    async def no_lock(*_a: object, **_k: object) -> None:
        return None

    async def not_declared(*_a: object, **_k: object) -> bool:
        return False

    async def no_case(*_a: object, **_k: object) -> None:
        return None

    async def decided_case(_db: object, _org: object, _vertical: str, keys: tuple[str, ...]) -> Any:
        case = state["case"]
        if case is None or case.resolution_kind != "closed_by_decision":
            return None
        return case if any(k in (case.keys or []) for k in keys) else None

    async def members(*_a: object, **_k: object) -> dict[str, Any]:
        return dict(state["members"])

    from app.services.ctem.cases import case_drift_declared as drift

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", no_lock)
    monkeypatch.setattr(case_open, "_exposure_case", no_case)
    monkeypatch.setattr(drift, "drop_if_declared", not_declared)
    monkeypatch.setattr(settled, "settled_case_for_key", no_case)
    monkeypatch.setattr(decided, "decided_case_for_key", decided_case)
    monkeypatch.setattr(decided, "decided_members", members)
    return state


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.mark.asyncio
async def test_an_active_member_signal_with_the_same_facts_opens_no_case(opening: dict[str, Any]) -> None:
    # The #5618 hold reads passive sightings only: this active Defender read reaches the #5961 hold.
    assert not surface_source.is_passive(_signal())
    session = _Session()
    signal = _signal()
    assert (
        await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=NOW) is None
    )
    assert opening["taken"] == 0  # no case, so no gate and no SLA
    assert signal.state == "watchlist"
    assert signal.case_id is None
    decision = signal.decision or {}
    assert decision["outcome"] == "watchlist"
    assert decision["reason_code"] == admission.DECIDED_NO_NEW_FACT_CODE == "decided_no_new_fact"
    assert decision["reason_params"] == {
        "case_id": str(opening["case"].id),
        "resolved": CLOSED.date().isoformat(),
        "cvss_step": 1.0,
        "epss_step": 0.1,
    }
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind, e.to_value) for e in events] == [(opening["case"].id, "signal", "held_closed")]
    assert events[0].issue == f"signal:{signal.id}"
    assert opening["case"].state == "resolved"
    assert opening["case"].resolution_kind == "closed_by_decision"
    assert not any(isinstance(r, CtemCase) for r in session.added)


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", [{"kev": True}, {"cvss": 7.8}, {"epss": 0.25}, {"fixed": "3.13.0"}])
async def test_a_kev_a_score_rise_or_a_new_fixed_version_opens_a_case(
    opening: dict[str, Any], evidence: dict[str, Any]
) -> None:
    signal = _signal(**evidence)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_device_that_is_not_a_member_of_the_decided_case_opens_a_case(opening: dict[str, Any]) -> None:
    signal = _signal(device=OTHER_DEVICE)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_cve_the_decided_case_does_not_hold_is_decided_as_today(opening: dict[str, Any]) -> None:
    opening["case"] = _resolved_case(keys=["patch:vulnerability/cve-2026-0001"])
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["fixed", "not_exposed", "not_relevant"])
async def test_a_key_whose_newest_resolution_is_not_a_decision_opens_as_before(
    opening: dict[str, Any], kind: str
) -> None:
    opening["case"] = _resolved_case(kind)
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_the_5618_passive_hold_still_answers_first(
    opening: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _resolved_case()

    async def held(_db: object, signal: Any, **_k: object) -> Any:
        signal.state = "watchlist"
        signal.decision = {**signal.decision, "reason_code": admission.RESOLVED_NO_NEW_FACT_CODE}
        return resolved

    async def never(*_a: object, **_k: object) -> Any:
        raise AssertionError("the #5961 hold is read only when #5618 did not hold")

    monkeypatch.setattr(sighting, "hold_on_resolved", held)
    monkeypatch.setattr(decided, "decided_case_for_key", never)
    signal = _signal(passive=True)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert (signal.decision or {})["reason_code"] == "resolved_no_new_fact"
    assert opening["taken"] == 0


# ── the store reads ─────────────────────────────────────────────────────


class _Rows:
    """Answers *rows* to the first ``all()`` read, nothing to the next ones."""

    def __init__(self, cases: list[CtemCase] | None = None, rows: list[Any] | None = None) -> None:
        self.cases = cases or []
        self.rows = rows or []

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        rows, self.rows = self.rows, []
        return SimpleNamespace(scalars=lambda: iter(self.cases), all=lambda: rows)


@pytest.mark.asyncio
async def test_only_a_newest_closed_by_decision_resolution_decides_the_key() -> None:
    newest = _resolved_case("fixed")
    older = _resolved_case()
    db = cast("AsyncSession", _Rows([newest, older]))
    keys = tuple(_signal_keys())
    assert await decided.decided_case_for_key(db, ORG, "cyber", keys) is None
    db = cast("AsyncSession", _Rows([older]))
    assert await decided.decided_case_for_key(db, ORG, "cyber", keys) is older
    assert await decided.decided_case_for_key(db, ORG, "cyber", ("patch:vulnerability/cve-2026-1",)) is None


@pytest.mark.asyncio
async def test_the_members_read_names_subjects_facts_and_fixed_versions() -> None:
    case = _resolved_case()
    rows = [_signal(fixed="3.12.1"), _signal(device=OTHER_DEVICE, cvss=7.1, kev=True, fixed="")]
    for row in rows:
        row.case_id = case.id
    db = cast("AsyncSession", _Rows(rows=rows))
    members = await decided.decided_members(db, case)
    assert [m.devices.names for m in members["members"]] == [(DEVICE.lower(),), (OTHER_DEVICE,)]
    assert members["subjects"] == {
        decision_subject.subject_of("asset", DEVICE),
        decision_subject.subject_of("asset", OTHER_DEVICE),
    }
    assert members["fixed_versions"] == {"3.12.1"}
    assert members["facts"]["kev"] is True
    assert members["facts"]["cvss"] == 7.1
