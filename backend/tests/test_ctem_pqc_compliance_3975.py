# SPDX-License-Identifier: Apache-2.0

"""Post-quantum compliance (#3975): the readiness groups of #3939 mapped to their dated
requirements, the status per requirement, the measured verdicts, and the audit export."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from app.services import ctem_pqc_compliance as compliance
from app.services import ctem_pqc_readiness as readiness
from app.services import ctem_surface_crypto as crypto
from app.services.ctem_surface_crypto import TlsPosture

NOW = datetime(2026, 12, 6, 0, 30, tzinfo=UTC)
GROUP_NAMES = ("x25519", "X25519MLKEM768")
CLASSICAL = TlsPosture(versions=("TLS 1.2", "TLS 1.3"), key_exchange=GROUP_NAMES[0], pqc_probed=True)
P256_CA = TlsPosture(versions=("TLS 1.3",), key_exchange=GROUP_NAMES[1], chain_ca_keys=(crypto.CA_P256,))
LEGACY = TlsPosture(versions=("TLS 1.0", "TLS 1.3"), key_exchange=GROUP_NAMES[1])


def _state(
    evidence: dict, *, case_state: str | None = "remediating", case_id: str | None = "c1"
) -> compliance.GroupState:
    state = compliance.group_of_signal("s1", evidence, NOW)
    assert state is not None
    state.case_id = case_id if case_state else None
    state.case_state = case_state
    return state


def _rows(body: dict) -> dict[str, dict]:
    return {r["key"]: r for r in body["requirements"]}


def test_the_rollup_counts_p256_authorities_apart() -> None:
    group = readiness.rollup({"a.corp.example": {"443/tcp": P256_CA}}, {"a.corp.example": "g"})["g"]
    data = group.evidence()["pqc_readiness"]
    assert data["cert_debt"] == 1
    assert data["ca_p256"] == 1
    assert data["endpoints"][0]["ca_p256"] is True


def test_requirements_are_dated_and_cover_known_issues() -> None:
    known = {readiness.CLASSICAL_KEX, readiness.LEGACY_TLS, readiness.CERT_DEBT, compliance.CA_P256}
    keys = [r.key for r in compliance.REQUIREMENTS]
    assert len(keys) == len(set(keys))
    for r in compliance.REQUIREMENTS:
        assert set(r.covers) <= known
        assert r.reference.startswith("https://")
    chrome = next(r for r in compliance.REQUIREMENTS if r.key == "chrome-ecdsa-p256-ca")
    assert chrome.deadline == date(2027, 3, 15)


def test_status_rules() -> None:
    r = compliance.Requirement("k", "a", "t", date(2027, 3, 15), (readiness.CLASSICAL_KEX,), "https://x")
    today = NOW.date()
    assert compliance.status_of(r, 0, read_any=False, today=today) == "no_data"
    assert compliance.status_of(r, 0, read_any=True, today=today) == "ready"
    assert compliance.status_of(r, 3, read_any=True, today=today) == "at_risk"
    assert compliance.status_of(r, 3, read_any=True, today=date(2027, 4, 1)) == "overdue"
    assert compliance.status_of(r, 3, read_any=True, today=date(2025, 1, 1)) == "migrating"


def test_an_open_group_counts_against_each_requirement_it_owes() -> None:
    postures = {"a.corp.example": {"443/tcp": CLASSICAL}, "b.corp.example": {"443/tcp": P256_CA}}
    evidence = readiness.rollup(postures, dict.fromkeys(postures, "Web shop"))["Web shop"].evidence()
    body = compliance.build([_state(evidence)], {}, now=NOW)
    rows = _rows(body)
    assert rows["chrome-ecdsa-p256-ca"]["status"] == "at_risk"
    assert rows["chrome-ecdsa-p256-ca"]["open_endpoints"] == 1
    assert rows["cnsa-2-0-web-cloud"]["status"] == "migrating"
    assert rows["cnsa-2-0-web-cloud"]["open_endpoints"] == 1
    assert rows["nist-ir-8547-deprecated"]["open_endpoints"] == 2
    assert rows["nist-sp-800-52r2-tls"]["status"] == "ready"
    assert rows["chrome-ecdsa-p256-ca"]["case_ids"] == ["c1"]
    assert body["requirements"][0]["status"] == "at_risk"
    assert body["counts"]["at_risk"] == 1


def test_a_requirement_covering_two_issues_counts_distinct_endpoints() -> None:
    # One endpoint with a classical key exchange, another with a P-256 authority (cert_debt): two endpoints.
    postures = {"a.corp.example": {"443/tcp": CLASSICAL}, "b.corp.example": {"443/tcp": P256_CA}}
    evidence = readiness.rollup(postures, dict.fromkeys(postures, "g"))["g"].evidence()
    assert evidence["pqc_readiness"]["issue_sets"] == {"ca_p256,cert_debt": 1, "classical_kex": 1}
    rows = _rows(compliance.build([_state(evidence)], {}, now=NOW))
    assert rows["nist-ir-8547-deprecated"]["open_endpoints"] == 2
    assert rows["nist-ir-8547-disallowed"]["open_endpoints"] == 2
    assert rows["cnsa-2-0-web-cloud"]["open_endpoints"] == 1
    # Evidence recorded before the issue sets keeps the largest single count.
    del evidence["pqc_readiness"]["issue_sets"]
    rows = _rows(compliance.build([_state(evidence)], {}, now=NOW))
    assert rows["nist-ir-8547-deprecated"]["open_endpoints"] == 1


def test_legacy_tls_is_overdue_against_sp_800_52() -> None:
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": LEGACY}}, {"a.corp.example": "g"})["g"].evidence()
    rows = _rows(compliance.build([_state(evidence)], {}, now=NOW))
    assert rows["nist-sp-800-52r2-tls"]["status"] == "overdue"
    assert rows["nist-sp-800-52r2-tls"]["days_left"] < 0


def test_a_resolved_case_clears_and_an_accepted_risk_counts_apart() -> None:
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": CLASSICAL}}, {"a.corp.example": "g"})["g"].evidence()
    resolved = _rows(compliance.build([_state(evidence, case_state="resolved")], {}, now=NOW))
    assert resolved["cnsa-2-0-web-cloud"]["status"] == "ready"
    assert resolved["cnsa-2-0-web-cloud"]["cleared_endpoints"] == 1
    accepted = _rows(compliance.build([_state(evidence, case_state="accepted_risk")], {}, now=NOW))
    assert accepted["cnsa-2-0-web-cloud"]["status"] == "ready"
    assert accepted["cnsa-2-0-web-cloud"]["accepted_endpoints"] == 1


def test_a_signal_with_no_case_yet_is_open_debt() -> None:
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": CLASSICAL}}, {"a.corp.example": "g"})["g"].evidence()
    rows = _rows(compliance.build([_state(evidence, case_state=None)], {}, now=NOW))
    assert rows["cnsa-2-0-web-cloud"]["open_endpoints"] == 1
    assert rows["cnsa-2-0-web-cloud"]["case_ids"] == []


def test_no_reading_is_no_data_and_a_measured_verdict_alone_is_a_reading() -> None:
    empty = compliance.build([], {}, now=NOW)
    assert {r["status"] for r in empty["requirements"]} == {"no_data"}
    measured = compliance.build([], {crypto.KEX_PQC: 2}, now=NOW)
    assert {r["status"] for r in measured["requirements"]} == {"ready"}
    assert measured["measured"] == {crypto.KEX_PQC: 2}


def test_evidence_recorded_before_the_split_marks_the_chrome_row_partial() -> None:
    old = {"pqc_readiness": {"group": "g", "cert_debt": 2, "endpoints_total": 2, "endpoints": []}}
    rows = _rows(compliance.build([_state(old)], {}, now=NOW))
    assert rows["chrome-ecdsa-p256-ca"]["partial"] is True
    assert rows["nist-ir-8547-deprecated"]["open_endpoints"] == 2
    assert rows["nist-ir-8547-deprecated"]["partial"] is False


def test_the_fingerprint_moves_once_for_a_p256_group_recorded_before_the_split() -> None:
    group = readiness.rollup({"a.corp.example": {"443/tcp": P256_CA}}, {"a.corp.example": "g"})["g"]
    old_text = "a.corp.example:443/tcp=cert_debt"
    import hashlib

    assert group.fingerprint != hashlib.sha256(old_text.encode()).hexdigest()[:16]


def test_group_of_signal_refuses_evidence_without_a_group() -> None:
    assert compliance.group_of_signal("s", {}, NOW) is None
    assert compliance.group_of_signal("s", {"pqc_readiness": {"cert_debt": 1}}, NOW) is None


def test_measured_verdicts_keep_the_latest_per_endpoint() -> None:
    newer = SimpleNamespace(
        id="n",
        evidence={readiness.MEASURED_EVIDENCE: {"host": "a.corp.example", "port": 443, "kex_class": crypto.KEX_PQC}},
        last_seen_at=NOW,
        source_provider="openaev",
        source_external_id="inject-1",
    )
    older = SimpleNamespace(
        id="o",
        evidence={
            readiness.MEASURED_EVIDENCE: {"host": "a.corp.example", "port": 443, "kex_class": crypto.KEX_CLASSICAL}
        },
        last_seen_at=datetime(2026, 11, 1, tzinfo=UTC),
        source_provider="openaev",
        source_external_id="inject-0",
    )
    out = compliance.measured_verdicts([newer, older])
    assert out == [
        {
            "endpoint": "a.corp.example:443/tcp",
            "kex_class": crypto.KEX_PQC,
            "observed_at": NOW.isoformat(),
            "source": "openaev",
            "source_ref": "inject-1",
            "signal_id": "n",
        }
    ]


def test_public_drops_internal_keys() -> None:
    assert compliance.public({"a": 1, "_groups": []}) == {"a": 1}


# ── S3: a deadline at risk raises a decision ──


def test_risks_name_each_open_case_and_the_requirement_at_risk() -> None:
    postures = {"a.corp.example": {"443/tcp": CLASSICAL}, "b.corp.example": {"443/tcp": P256_CA}}
    evidence = readiness.rollup(postures, dict.fromkeys(postures, "Web shop"))["Web shop"].evidence()
    risks = compliance.risks_of(compliance.build([_state(evidence)], {}, now=NOW))
    assert list(risks) == ["c1"]
    assert [(r["requirement"], r["requirement_status"]) for r in risks["c1"]] == [("chrome-ecdsa-p256-ca", "at_risk")]
    reason = compliance.risk_reason(risks["c1"][0])
    assert "2027-03-15" in reason and "at_risk" in reason and "1 endpoint" in reason


def test_no_risk_for_a_closed_case_a_group_with_no_case_or_a_distant_deadline() -> None:
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": P256_CA}}, {"a.corp.example": "g"})["g"].evidence()
    assert compliance.risks_of(compliance.build([_state(evidence, case_state="resolved")], {}, now=NOW)) == {}
    assert compliance.risks_of(compliance.build([_state(evidence, case_state="accepted_risk")], {}, now=NOW)) == {}
    assert compliance.risks_of(compliance.build([_state(evidence, case_state=None)], {}, now=NOW)) == {}
    early = datetime(2025, 1, 1, tzinfo=UTC)
    assert compliance.risks_of(compliance.build([_state(evidence)], {}, now=early)) == {}


def test_an_overdue_requirement_is_a_new_marker() -> None:
    assert compliance.risk_marker("chrome-ecdsa-p256-ca", "at_risk") != compliance.risk_marker(
        "chrome-ecdsa-p256-ca", "overdue"
    )
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": LEGACY}}, {"a.corp.example": "g"})["g"].evidence()
    risks = compliance.risks_of(compliance.build([_state(evidence)], {}, now=NOW))
    overdue = next(r for r in risks["c1"] if r["requirement"] == "nist-sp-800-52r2-tls")
    assert overdue["requirement_status"] == "overdue"
    assert "days past the deadline" in compliance.risk_reason(overdue)


class _Result:
    def __init__(self, rows: list) -> None:
        self.rows = rows

    def scalars(self):
        return self

    def all(self) -> list:
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class _Session:
    """The sweep's reads in order: the organizations, the open cases, the deadline_risk events already written."""

    def __init__(self, *reads: list) -> None:
        self.reads = [list(r) for r in reads]
        self.added: list = []

    async def execute(self, _statement):
        return _Result(self.reads.pop(0) if self.reads else [])

    def add(self, row) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_the_sweep_writes_one_event_per_case_requirement_and_status(monkeypatch) -> None:
    import uuid

    from app.services import ctem_case_loop as loop

    case_id = uuid.uuid4()
    org = uuid.uuid4()
    case = SimpleNamespace(
        id=case_id,
        organization_id=org,
        vertical="cyber",
        state="remediating",
        trigger_path="new_exposure",
        demo=False,
        created_at=NOW,
    )
    evidence = readiness.rollup({"a.corp.example": {"443/tcp": P256_CA}}, {"a.corp.example": "g"})["g"].evidence()

    async def fake_read(_db, organization_id, *, recorded_by, now):
        assert organization_id == org and recorded_by is None
        return compliance.build([_state(evidence, case_id=str(case_id))], {}, now=now)

    monkeypatch.setattr(compliance, "read", fake_read)
    events = loop.PendingEvents()
    db = _Session([org], [case], [])
    assert await compliance.sweep_deadline_risks(db, events=events, now=NOW) == 1
    assert [e.kind for e in db.added] == [compliance.DEADLINE_RISK]
    assert db.added[0].to_value == "chrome-ecdsa-p256-ca:at_risk"
    ((name, data, event_id),) = events.items
    assert name == compliance.CASE_DEADLINE_AT_RISK == loop.CASE_DEADLINE_AT_RISK
    assert data["requirement"] == "chrome-ecdsa-p256-ca" and data["requirement_status"] == "at_risk"
    assert data["case_id"] == str(case_id)
    assert event_id == loop._event_id(name, case, "chrome-ecdsa-p256-ca:at_risk")
    # A replayed sweep reads the event already on the case and raises nothing.
    replay = _Session([org], [case], [(case_id, "chrome-ecdsa-p256-ca:at_risk")])
    assert await compliance.sweep_deadline_risks(replay, events=loop.PendingEvents(), now=NOW) == 0
    assert replay.added == []


def test_the_event_is_registered_heard_by_the_case_listeners_and_labelled() -> None:
    from app.agents.builtin_agents import (CTEM_F1_CASE_ASSIGNMENT,
                                           CTEM_F2_CASE_ASSIGNMENT)
    from app.services import ctem_case_loop as loop
    from app.services.platform_events import (PLATFORM_EVENTS,
                                              PLATFORM_WIDE_EVENTS,
                                              VIEWER_CHECKED_EVENTS)

    name = compliance.CASE_DEADLINE_AT_RISK
    assert name in loop.CASE_EVENTS
    assert name in PLATFORM_EVENTS and name in VIEWER_CHECKED_EVENTS and name not in PLATFORM_WIDE_EVENTS
    for assignment in (CTEM_F1_CASE_ASSIGNMENT, CTEM_F2_CASE_ASSIGNMENT):
        assert name in assignment["trigger_config"]["event"]
        on = assignment["prompt"].split("On ctem_case.deadline_at_risk", 1)[1]
        assert "needs_human decision keyed `ctem:remediation:`" in on and "recommendation" in on
