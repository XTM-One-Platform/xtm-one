# SPDX-License-Identifier: Apache-2.0

"""#5902: a fix key settled below the relevance bar never reopens a case on a signal with no new fact."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.services.ctem.cases import case_open, opening_budget
from app.services.ctem.risks import new_facts
from app.services.ctem.scoping import admission, open_cases, opening_pause, pending_events
from app.services.ctem.scoping import resolved_sighting as sighting
from app.services.ctem.scoping import settled_relevance as settled

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

NOW = datetime(2026, 12, 16, 12, 33, tzinfo=UTC)
ORG = uuid.uuid4()
CVE = "CVE-2007-4559"
KEY = f"patch:vulnerability/{CVE.lower()}"
DEVICE = "wks-0042.corp.example"
CLOSED = NOW - timedelta(hours=11)
RECORD = {"score": 27, "bar": 50, "relevant": False, "pir_score": None, "pir_bar": None}
KNOWN: dict[str, Any] = {"kev": False, "pir": False, "cvss": 6.8, "epss": 0.02}


def _signal(
    *, cvss: float = 6.8, epss: float = 0.02, trigger_path: str = "vulnerable_software", **evidence: Any
) -> CtemSignal:
    """An active (Defender) per-device vulnerability signal on *CVE*."""
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=ORG,
        trigger_path=trigger_path,
        lens="inside",
        subject_kind="asset",
        subject_ref=DEVICE,
        subject_label=DEVICE,
        source_provider="defender",
        evidence={"cve_id": CVE, "cvss": cvss, "epss": epss, "fixed_version": "3.12.1", **evidence},
        state="confirmed",
        case_id=None,
        updated_at=None,
        observed_at=NOW,
        last_seen_at=NOW,
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 168, "scope": {}},
    )
    return cast("CtemSignal", SimpleNamespace(**base))


def _settled_case(kind: str = "not_relevant") -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=[KEY],
        pinned_issues=[],
        state="resolved",
        state_since=CLOSED,
        resolution_kind=kind,
        validations=[],
        demo=False,
    )


# ── the rule, pure ──────────────────────────────────────────────────────


def test_the_same_facts_are_no_new_fact_active_or_passive() -> None:
    assert new_facts.new_relevance_fact(_signal(), KNOWN) == ""
    # A score rise under the step is no new fact.
    assert new_facts.new_relevance_fact(_signal(cvss=7.5, epss=0.09), KNOWN) == ""


@pytest.mark.parametrize(
    ("signal", "word"),
    [
        (_signal(kev=True), "KEV"),
        (_signal(cisa_kev="true"), "KEV"),
        (_signal(pir_floor_met=True), "PIR"),
        (_signal(pir=[{"pir_id": "pir-1", "score_at_delivery": 80}]), "PIR"),
        (_signal(cvss=7.8), "CVSS"),
        (_signal(epss=0.12), "EPSS"),
        (_signal(verdict="exploitable"), "exploitation"),
        (_signal(trigger_path="proven_exploitable"), "exploitation"),
    ],
)
def test_a_fact_that_could_change_relevance_is_new(signal: CtemSignal, word: str) -> None:
    assert word in new_facts.new_relevance_fact(signal, KNOWN)


def test_a_kev_or_pir_the_members_already_carried_is_not_new() -> None:
    known = {**KNOWN, "kev": True, "pir": True}
    assert new_facts.new_relevance_fact(_signal(kev=True, pir_floor_met=True), known) == ""


def test_a_score_the_members_never_held_is_new() -> None:
    assert "none recorded" in new_facts.new_relevance_fact(_signal(), {**KNOWN, "cvss": None})


def test_the_gate_s_score_checks_stand_in_for_missing_evidence_scores() -> None:
    signal = _signal()
    signal.evidence = {"cve_id": CVE}
    signal.decision = {
        **(signal.decision or {}),
        "policy_checks": [
            {"rule": "cvss_min", "value": 6.8, "source": "opencti"},
            {"rule": "epss_min", "value": 0.02, "source": "opencti"},
        ],
    }
    assert new_facts.new_relevance_fact(signal, KNOWN) == ""


def test_a_record_settles_on_its_verdict_else_its_score_under_its_bar() -> None:
    assert settled.settled_score(RECORD) == (True, 27, 50)
    assert settled.settled_score({"score": 23, "bar": 50, "relevant": None})[0] is True
    assert settled.settled_score({"score": 60, "bar": 50, "relevant": None})[0] is False
    assert settled.settled_score({"score": 20, "bar": 50, "relevant": True})[0] is False
    assert settled.settled_score(None)[0] is False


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
    state: dict[str, Any] = {"taken": 0, "case": _settled_case(), "record": dict(RECORD), "known": dict(KNOWN)}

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

    async def settled_case(*_a: object, **_k: object) -> Any:
        case = state["case"]
        return case if case is not None and case.resolution_kind == "not_relevant" else None

    async def record(*_a: object, **_k: object) -> Any:
        return state["record"]

    async def known(*_a: object, **_k: object) -> dict[str, Any]:
        return dict(state["known"])

    from app.services.ctem.cases import case_drift_declared as drift

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(opening_budget, "take_opening_token", take)
    monkeypatch.setattr(open_cases, "hold_key_lock", no_lock)
    monkeypatch.setattr(case_open, "_exposure_case", no_case)
    monkeypatch.setattr(drift, "drop_if_declared", not_declared)
    # #5618 holds passive sightings on not_exposed / fixed / closed_by_decision only: none here.
    monkeypatch.setattr(sighting, "resolved_case_for_key", no_case)
    monkeypatch.setattr(settled, "settled_case_for_key", settled_case)
    monkeypatch.setattr(settled, "settled_record", record)
    monkeypatch.setattr(settled, "member_facts", known)
    return state


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.mark.asyncio
async def test_an_active_signal_with_no_new_fact_opens_no_case(opening: dict[str, Any]) -> None:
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
    assert decision["reason_code"] == admission.SETTLED_NOT_RELEVANT_CODE == "settled_not_relevant"
    assert decision["reason_params"] == {
        "case_id": str(opening["case"].id),
        "score": 27,
        "bar": 50,
        "resolved": CLOSED.date().isoformat(),
        "cvss_step": 1.0,
        "epss_step": 0.1,
    }
    events = [r for r in session.added if isinstance(r, CtemCaseEvent)]
    assert [(e.case_id, e.kind, e.to_value) for e in events] == [(opening["case"].id, "signal", "held_closed")]
    assert events[0].issue == f"signal:{signal.id}"
    assert opening["case"].state == "resolved"
    assert not any(isinstance(r, CtemCase) for r in session.added)


@pytest.mark.asyncio
async def test_a_signal_observed_before_the_settled_close_is_held_too(opening: dict[str, Any]) -> None:
    # Partner evidence (ctem.one, 16 Dec 2026): a signal first seen before its case closed not_relevant, still
    # pending at the close, reaches the opening later: the settled verdict weighed it, so it opens no case.
    signal = _signal()
    signal.observed_at = CLOSED - timedelta(hours=6)
    signal.last_seen_at = NOW
    session = _Session()
    assert (
        await case_open.open_from_signal(_db(session), signal, events=pending_events.PendingEvents(), now=NOW) is None
    )
    assert opening["taken"] == 0
    assert signal.state == "watchlist" and signal.case_id is None
    assert (signal.decision or {})["reason_code"] == "settled_not_relevant"
    assert not any(isinstance(r, CtemCase) for r in session.added)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [{"kev": True}, {"epss": 0.25}, {"cvss": 9.1}, {"pir_floor_met": True}, {"verdict": "exploitable"}],
)
async def test_a_new_fact_goes_on_to_open_a_case(opening: dict[str, Any], evidence: dict[str, Any]) -> None:
    signal = _signal(**evidence)
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_case_closed_not_relevant_without_a_relevance_record_opens_as_before(opening: dict[str, Any]) -> None:
    opening["record"] = None
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_relevant_record_opens_as_before(opening: dict[str, Any]) -> None:
    opening["record"] = {**RECORD, "score": 70, "relevant": True}
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_a_key_whose_newest_resolution_is_not_not_relevant_opens_as_before(opening: dict[str, Any]) -> None:
    opening["case"] = _settled_case("fixed")
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert opening["taken"] == 1 and signal.state == "confirmed"


@pytest.mark.asyncio
async def test_the_5618_passive_hold_still_answers_first(
    opening: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _settled_case("not_exposed")

    async def held(_db: object, signal: Any, **_k: object) -> Any:
        signal.state = "watchlist"
        signal.decision = {**signal.decision, "reason_code": admission.RESOLVED_NO_NEW_FACT_CODE}
        return resolved

    monkeypatch.setattr(sighting, "hold_on_resolved", held)
    signal = _signal()
    await case_open.open_from_signal(_db(_Session()), signal, now=NOW)
    assert (signal.decision or {})["reason_code"] == "resolved_no_new_fact"
    assert opening["taken"] == 0


# ── the store reads ─────────────────────────────────────────────────────


class _Rows:
    def __init__(self, cases: list[CtemCase]) -> None:
        self.cases = cases

    async def execute(self, _statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        return SimpleNamespace(scalars=lambda: iter(self.cases))


@pytest.mark.asyncio
async def test_only_a_newest_not_relevant_resolution_settles_the_key() -> None:
    newest = _settled_case("fixed")
    older = _settled_case()
    db = cast("AsyncSession", _Rows([newest, older]))
    assert await settled.settled_case_for_key(db, ORG, "cyber", (KEY,)) is None
    db = cast("AsyncSession", _Rows([older]))
    assert await settled.settled_case_for_key(db, ORG, "cyber", (KEY,)) is older
    assert await settled.settled_case_for_key(db, ORG, "cyber", ("patch:vulnerability/cve-2026-1",)) is None
