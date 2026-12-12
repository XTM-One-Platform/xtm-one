"""PIR desk hits on a threat join the threat's open case even when no asset resolves (#5178).

The desk records the hits of a hunt rule as a ``relevant_threat`` signal keyed ``pir-desk:hits:<rule id>``
on the threat's OpenCTI id. Hits naming only accounts and IPs resolved no asset, so the gate left them
``to_validate`` / ``subject_unresolved`` and they never reached the case the loop works, while the desk
still reported that case under ``cases_updated``. They now join the threat's open case as evidence; with
no open case they open none and wait with an honest reason.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents import opencti_pir_desk as desk
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services import ctem_case_loop as loop
from app.services import ctem_scope_gate as gate
from app.services import organization_context as oc
from tests.test_ctem_case_upgrade_family_3197 import NOW, ORG, _db, _opening_on, _Session  # noqa: F401 (fixture)

THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
RULE = "c0ffee00-1111-4222-8333-bbbbbbbbbbbb"
HITS_KEY = f"pir-desk:hits:{RULE}"
THREAT_CASE_KEY = f"manual:threat/opencti:{THREAT}"
IDENTITY_ONLY = {"rule": "Impossible travel", "hit_count": 3, "accounts": ["jdoe"], "ips": ["203.0.113.7"]}


def _facts(dedupe: str, **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="inside",
        subject_kind="threat",
        subject_ref=THREAT,
        source_provider="opencti",
        source_external_id=None,
        evidence=dict(evidence),
        dedupe_key=dedupe,
    )


def _profile() -> Any:
    return oc.parse_profile({"prioritization_policy": {}})


def _hits_signal(decision: dict[str, Any], *, dedupe: str = HITS_KEY, state: str | None = None) -> Any:
    return cast(
        "Any",
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=ORG,
            trigger_path="relevant_threat",
            lens="inside",
            source_provider="opencti",
            source_external_id=None,
            subject_kind="threat",
            subject_ref=THREAT,
            subject_label=THREAT,
            dedupe_key=dedupe,
            evidence=dict(IDENTITY_ONLY),
            state=state or decision.get("state") or "to_validate",
            case_id=None,
            updated_at=None,
            decision=dict(decision),
        ),
    )


def _threat_case(session: _Session, *, state: str = "new") -> CtemCase:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title="Respond to APT-X",
        remediation_kind="manual",
        keys=[THREAT_CASE_KEY],
        state=state,
        demo=False,
    )
    session.add(case)
    return case


@pytest.fixture(autouse=True)
def _no_decision_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*_a: object, **_k: object) -> list[Any]:
        return []

    monkeypatch.setattr(loop, "flag_decisions_on_join", none)


# -- the gate (pure) -------------------------------------------------------------------------------


def test_identity_only_hits_wait_with_an_honest_reason_never_subject_unresolved() -> None:
    decision = gate.decide(_profile(), _facts(HITS_KEY, **IDENTITY_ONLY), today=NOW.date())
    assert decision.outcome == "to_validate"
    assert decision.record["reason_code"] == gate.PIR_DESK_HITS_NO_CASE_CODE
    assert decision.record["reconcile"]["reach"] == "unproven"
    assert "hits alone open no case" in decision.record["reason"]


def test_the_hunt_package_rule_of_4968_is_unchanged() -> None:
    decision = gate.decide(_profile(), _facts(f"pir-desk:hunt:{THREAT}", pir="PIR-1"), today=NOW.date())
    assert decision.outcome == "case" and decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE


def test_other_unresolved_threats_still_wait_subject_unresolved() -> None:
    for dedupe in ("", "pir-desk:hits:", f"listener:{THREAT}"):
        decision = gate.decide(_profile(), _facts(dedupe), today=NOW.date())
        assert decision.record["reason_code"] == "subject_unresolved", dedupe
    assert gate.pir_desk_hits("opencti", "threat", HITS_KEY)
    assert not gate.pir_desk_hits("github", "threat", HITS_KEY)
    assert not gate.pir_desk_hits("opencti", "asset", HITS_KEY)
    assert not gate.pir_desk_hits("opencti", "threat", f"pir-desk:hunt:{THREAT}")


def test_hits_key_on_the_threat_case_by_its_opencti_id() -> None:
    signal = _hits_signal({})
    assert loop.opencti_threat_key(signal, "manual") == THREAT_CASE_KEY
    assert loop.fix_of(signal).key == THREAT_CASE_KEY


# -- the join --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identity_only_hits_join_the_open_threat_case() -> None:
    session = _Session()
    case = _threat_case(session)
    waiting = {"outcome": "to_validate", "state": "to_validate", "reason_code": gate.PIR_DESK_HITS_NO_CASE_CODE}
    signal = _hits_signal(waiting)
    joined = await loop.join_threat_hits(_db(session), signal, events=loop.PendingEvents(), now=NOW)
    assert joined is case
    assert signal.case_id == case.id and signal.state == "case_opened"
    assert signal.decision["outcome"] == "case"
    assert signal.decision["reason_code"] == loop.JOINED_OPEN_CASE_CODE
    assert signal.decision["reason_params"] == {
        "case_key": THREAT_CASE_KEY,
        "held_on": gate.PIR_DESK_HITS_NO_CASE_CODE,
    }
    # The accounts and IPs stay the signal's evidence; the case lists the signal as an issue.
    assert signal.evidence["accounts"] == ["jdoe"] and signal.evidence["ips"] == ["203.0.113.7"]
    assert any(getattr(r, "external_id", None) == str(signal.id) for r in session.added)
    assert len(session.cases) == 1


@pytest.mark.asyncio
async def test_hits_with_no_open_case_open_nothing() -> None:
    session = _Session()
    _threat_case(session, state="resolved")
    waiting = {"outcome": "to_validate", "state": "to_validate", "reason_code": gate.PIR_DESK_HITS_NO_CASE_CODE}
    signal = _hits_signal(waiting)
    before = dict(signal.decision)
    # A closed case is no open case: _open_cases filters by state in SQL, the fake answers every case.
    session.execute = _only_open(session)  # type: ignore[method-assign]
    assert await loop.join_threat_hits(_db(session), signal, now=NOW) is None
    assert signal.case_id is None and signal.decision == before and len(session.cases) == 1


@pytest.mark.asyncio
async def test_discarded_or_other_signals_never_join() -> None:
    session = _Session()
    _threat_case(session)
    discarded = _hits_signal({"outcome": "discarded", "state": "discarded", "reason_code": "account_disabled"})
    assert await loop.join_threat_hits(_db(session), discarded, now=NOW) is None
    hunt = _hits_signal({"outcome": "to_validate", "state": "to_validate"}, dedupe=f"listener:{THREAT}")
    assert await loop.join_threat_hits(_db(session), hunt, now=NOW) is None


@pytest.mark.asyncio
async def test_hits_resolving_an_asset_join_the_threat_case_and_never_open_one() -> None:
    confirmed = {"outcome": "case", "state": "confirmed", "severity": "P2", "sla_hours": 72, "scope": {}}
    session = _Session()
    case = _threat_case(session)
    signal = _hits_signal(confirmed)
    assert await loop.open_from_signal(_db(session), signal, events=loop.PendingEvents(), now=NOW) is case
    assert signal.case_id == case.id

    empty = _Session()
    alone = _hits_signal(confirmed)
    assert await loop.open_from_signal(_db(empty), alone, events=loop.PendingEvents(), now=NOW) is None
    assert empty.cases == [] and alone.case_id is None
    assert alone.state == "to_validate"
    assert alone.decision["reason_code"] == gate.PIR_DESK_HITS_NO_CASE_CODE


def _only_open(session: _Session) -> Any:
    async def execute(_statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        cases = [c for c in session.cases if c.state in OPEN_STATES]
        return SimpleNamespace(scalars=lambda: iter(cases))

    return execute


# -- the desk's wording ----------------------------------------------------------------------------


def test_the_desk_counts_a_case_only_when_the_signal_joined_it() -> None:
    assert "matched to assets" not in desk._HITS
    assert "pir_desk_hits_no_case" in desk._HITS
    assert "cases_updated only when" in desk._HITS
    assert "cases_updated only when a record_ctem_signal answer of this run names its case_id" in desk._CASE_JOIN
