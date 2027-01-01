# SPDX-License-Identifier: Apache-2.0
"""A re-sighting decided on local reads keeps the verdict that weighed the scores (#6539).

Inside ``local_record_time_gate`` a re-sighting takes no remote read. With the scores not cached the gate answered
"no score read" and replaced a verdict taken with them, so signals of one CVE read ``score_below_policy`` and
``score_missing`` side by side. The verdict is now kept, and the scores are read again by the score recheck when the
sighting changed a field the gate reads, or once the verdict is a day old.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.score_sources import CveScores
from app.models.ctem_signal import SCORES_DUE_KEY as DUE
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import score_enrichment
from app.services.ctem.cases import signal_admission
from app.services.ctem.scoping import case_join, opening_pause
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

CVE = "CVE-2026-21932"
READER = uuid.UUID("00000000-0000-0000-0000-000000006539")


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _db() -> Any:
    """A session with an empty read cache."""
    return SimpleNamespace(info={}, begin_nested=lambda: _Nested())


def _row(**evidence: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id="org",
        state="new",
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        subject_label=None,
        source_provider="microsoft_defender",
        source_external_id=None,
        evidence={"software": "Java SE", "cvss": 8.1, **evidence},
        decision=None,
        case_id=None,
        updated_at=None,
        gate_attempted_at=None,
        recorded_by=str(READER),
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What OpenCTI, OpenCRQ and the scoring integration hold on the CVE, every remote read taken, and the joins tried."""
    state: dict[str, Any] = {
        "policy": {"epss_min": 0.05},
        "opencti": (None, None, False),
        "opencrq": (None, 0.00412),
        "enrichment": CveScores(),
        "reads": [],
        "joins": [],
    }

    async def profile(_db: Any, _org: Any) -> Any:
        return oc.parse_profile(
            {"software": [{"product": "Java SE", "vendor": "oracle"}], "prioritization_policy": state["policy"]}
        )

    async def none(*_a: Any, **_kw: Any) -> None:
        return None

    async def no_related(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def scenarios(*_a: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def off(*_a: Any, **_kw: Any) -> bool:
        return False

    async def opencti(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("opencti")
        return state["opencti"], gate.LOOKUP_READ

    async def opencrq(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("opencrq")
        return state["opencrq"], gate.LOOKUP_READ

    async def enrichment(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("enrichment")
        return ("vuln_intel", state["enrichment"]), gate.LOOKUP_READ

    async def software(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("software")
        return ("Java SE",), gate.LOOKUP_READ

    async def fixes(*_a: Any, **_kw: Any) -> Any:
        state["reads"].append("fixes")
        return ((), ""), gate.LOOKUP_READ

    async def join(_db: Any, row: Any, **_kw: Any) -> None:
        state["joins"].append(row.decision["reason_code"])

    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", none)
    monkeypatch.setattr(store, "default_scenario_reader", none)
    monkeypatch.setattr(store, "related_signals", no_related)
    monkeypatch.setattr(store, "read_scenarios", scenarios)
    monkeypatch.setattr(store, "read_opencrq_scores", opencrq)
    monkeypatch.setattr(score_enrichment, "read", enrichment)
    monkeypatch.setattr(ctem_cve_software, "cve_scores", opencti)
    monkeypatch.setattr(ctem_cve_software, "cve_software", software)
    monkeypatch.setattr(ctem_cve_software, "cve_fixes", fixes)
    monkeypatch.setattr(case_join, "join_held_signal", join)
    monkeypatch.setattr(case_join, "join_threat_hits", none)
    monkeypatch.setattr(opening_pause, "is_on", off)
    return state


async def _decided(world: dict[str, Any], *, ago: timedelta = timedelta(hours=1), **evidence: Any) -> Any:
    """A signal decided *ago* with its reads taken, as the new-signal recheck leaves it."""
    row = _row(**evidence)
    await store.evaluate(_db(), row, now=datetime.now(UTC) - ago)
    world["reads"].clear()
    world["joins"].clear()
    return row


async def _sighted(row: Any, *, db: Any = None, changed: bool = False) -> None:
    """*row* sighted again by a source sync: recorded, then decided inside the record-time gate."""
    row.updated_at = datetime.now(UTC)
    row.gate_fields_changed = changed
    with store.local_record_time_gate():
        await signal_admission.evaluate_after_record(db or _db(), row, created=False)


def _epss(row: Any) -> dict[str, Any]:
    return next(c for c in row.decision["policy_checks"] if c["rule"] == "epss_min")


async def test_a_scored_verdict_survives_a_sighting_with_nothing_cached(world: dict[str, Any]) -> None:
    row = await _decided(world)
    assert row.decision["reason_code"] == "score_below_policy"
    before, clock = row.decision, row.gate_attempted_at
    await _sighted(row)
    assert (row.state, row.decision) == ("watchlist", before)
    assert (_epss(row)["value"], _epss(row)["source"]) == (0.00412, "opencrq")
    assert row.gate_attempted_at == clock and DUE not in row.decision
    assert world["reads"] == []
    # A held signal still looks for the open case that covers it, as at every sighting (#4840).
    assert world["joins"] == ["score_below_policy"]


async def test_opencti_cached_alone_does_not_say_no_source_holds_the_score(world: dict[str, Any]) -> None:
    row = await _decided(world)
    db = _db()
    store._session_put(db, ("cve_scores", READER, (CVE,)), ((None, None, False), gate.LOOKUP_READ))
    await _sighted(row, db=db)
    assert row.decision["reason_code"] == "score_below_policy"


async def test_a_sighting_with_the_scores_cached_is_decided_on_them(world: dict[str, Any]) -> None:
    row = await _decided(world)
    db = _db()
    store._session_put(db, ("cve_scores", READER, (CVE,)), ((None, 0.4, False), gate.LOOKUP_READ))
    await _sighted(row, db=db)
    assert row.decision["reason_code"] != "score_below_policy"
    assert (_epss(row)["value"], _epss(row)["source"], _epss(row)["passed"]) == (0.4, "opencti", True)
    assert world["reads"] == []


async def test_scores_read_and_held_by_no_source_still_read_score_missing(world: dict[str, Any]) -> None:
    world["opencrq"] = (None, None)
    row = await _decided(world)
    assert row.decision["reason_code"] == "score_missing"
    assert row.decision["reconcile"]["score_lookup"] == gate.LOOKUP_READ
    assert row.decision["reconcile"]["score_lookup_enrichment"] == gate.LOOKUP_READ
    await _sighted(row)
    assert row.decision["reason_code"] == "score_missing"
    assert row.decision["reconcile"]["score_lookup_opencrq"] == gate.LOOKUP_READ
    # A verdict taken with its reads that finds no score any more is written too.
    world["opencrq"] = (None, 0.00412)
    scored = await _decided(world)
    assert scored.decision["reason_code"] == "score_below_policy"
    world["opencrq"] = (None, None)
    await store.evaluate(_db(), scored)
    assert scored.decision["reason_code"] == "score_missing"


async def test_a_score_only_the_scoring_integration_holds_is_weighed_and_kept(world: dict[str, Any]) -> None:
    """#7563: the integration's EPSS decides the signal no module scores, and a re-sighting keeps that verdict."""
    world.update(opencrq=(None, None), enrichment=CveScores(epss=0.00412))
    row = await _decided(world)
    assert row.decision["reason_code"] == "score_below_policy"
    assert (_epss(row)["value"], _epss(row)["source"]) == (0.00412, "vuln_intel")
    before = row.decision
    await _sighted(row)
    assert row.decision == before and world["reads"] == []


async def test_a_changed_gate_field_makes_the_scores_due_at_once(world: dict[str, Any]) -> None:
    row = await _decided(world)
    row.evidence = {**row.evidence, "fixed_version": "21.0.9"}
    started = datetime.now(UTC)
    await _sighted(row, changed=True)
    assert row.decision["reason_code"] == "score_below_policy" and row.decision[DUE]
    assert row.gate_attempted_at <= datetime.now(UTC) - store.SCORE_MISSING_RECHECK_AFTER
    assert row.gate_attempted_at >= started - store.SCORE_MISSING_RECHECK_AFTER
    # Due once: the next sightings leave its place in the queue as it is.
    marked, clock = row.decision, row.gate_attempted_at
    await _sighted(row, changed=True)
    assert (row.decision, row.gate_attempted_at) == (marked, clock)
    # The recheck decides it with its reads, on the evidence as it is now, and the mark goes.
    world["opencrq"] = (None, 0.4)
    await store.evaluate(_db(), row)
    assert row.decision["reason_code"] != "score_below_policy" and DUE not in row.decision
    assert _epss(row)["value"] == 0.4


async def test_a_new_kev_flag_in_the_evidence_is_taken_at_once(world: dict[str, Any]) -> None:
    row = await _decided(world)
    row.evidence = {**row.evidence, "kev": True}
    await _sighted(row, changed=True)
    assert row.decision["reason_code"] != "score_below_policy" and DUE not in row.decision
    assert row.decision["policy_checks"][0]["rule"] == "kev_always_in"


async def test_an_unread_score_never_passes_a_scored_verdict_when_missing_scores_pass(world: dict[str, Any]) -> None:
    world["policy"] = {"epss_min": 0.05, "missing_score": "pass"}
    row = await _decided(world)
    assert row.decision["reason_code"] == "score_below_policy"
    await _sighted(row)
    assert (row.state, row.decision["reason_code"]) == ("watchlist", "score_below_policy")


async def test_a_day_old_verdict_is_read_again_when_seen(world: dict[str, Any]) -> None:
    """A rising EPSS still confirms a signal that keeps being seen (#2581), with its score read."""
    row = await _decided(world, ago=timedelta(hours=25))
    clock = row.gate_attempted_at
    await _sighted(row)
    assert row.decision["reason_code"] == "score_below_policy" and row.decision[DUE]
    assert row.gate_attempted_at == clock


async def test_a_new_signal_is_recorded_new_with_no_remote_read(world: dict[str, Any]) -> None:
    row = _row()
    with store.local_record_time_gate():
        await signal_admission.evaluate_after_record(_db(), row, created=True)
    assert row.state == "new" and row.decision is None and world["reads"] == []


def test_a_verdict_that_never_weighed_a_score_is_not_kept() -> None:
    """A signal of an asset now in the inventory leaves "not in your inventory", score read or not."""
    profile = oc.parse_profile({"software": [], "prioritization_policy": {"epss_min": 0.05}})
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="microsoft_defender",
        evidence={"cvss": 8.1},
    )
    record = {"reason_code": "score_missing", "reconcile": {"score_lookup": gate.LOOKUP_NOT_READ}}
    unmatched = SimpleNamespace(state="to_validate", decision={"reason_code": "subject_unresolved", "reconcile": {}})
    scored = SimpleNamespace(state="watchlist", decision={"reconcile": {"score_lookup": gate.LOOKUP_READ}})
    assert store.keeps_scored_verdict(unmatched, record, profile, facts) is False
    assert store.keeps_scored_verdict(scored, record, profile, facts) is True
    # A decision settled before the thresholds is written as it is.
    assert store.keeps_scored_verdict(scored, {"reconcile": {}}, profile, facts) is False
