# SPDX-License-Identifier: Apache-2.0

"""#2966: the scope gate reads a score OpenCTI lacks from the recorder's OpenCRQ CVE knowledge base."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc
from tests.opencrq_stub import stub_trpc

TODAY = date(2026, 11, 29)
READER = uuid.UUID("00000000-0000-0000-0000-000000002966")
Scores = tuple[tuple[float | None, float | None], str]


def _profile(**policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile({"software": [{"product": "Java SE", "vendor": "oracle"}], "prioritization_policy": policy})


def _cve(**evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-21932",
        source_provider="manual",
        evidence={"software": "Java SE", **evidence},
    )


def _epss_check(decision: gate.Decision) -> dict[str, Any]:
    return next(c for c in decision.record["policy_checks"] if c["rule"] == "epss_min")


def test_an_opencrq_epss_fills_what_opencti_lacks_and_passes_with_its_source() -> None:
    opencti = replace(_cve(), cve_cvss=8.1, cve_cvss_source="opencti", cve_epss_source="opencti")
    facts = store.with_opencrq_scores(opencti, (9.0, 0.7), gate.LOOKUP_READ)
    assert (facts.cve_cvss, facts.cve_cvss_source) == (8.1, "opencti")  # OpenCTI's score is kept
    assert (facts.cve_epss, facts.cve_epss_source) == (0.7, "opencrq")
    decision = gate.decide(_profile(epss_min=0.05), facts, today=TODAY)
    assert decision.record.get("reason_code") != "score_missing"
    check = _epss_check(decision)
    assert check["value"] == 0.7 and check["source"] == "opencrq" and check["passed"] is True
    assert decision.record["reconcile"]["score_lookup_opencrq"] == gate.LOOKUP_READ


def test_an_opencrq_epss_below_the_minimum_is_named() -> None:
    facts = store.with_opencrq_scores(replace(_cve(), cve_cvss=8.1), (None, 0.01), gate.LOOKUP_READ)
    decision = gate.decide(_profile(epss_min=0.05), facts, today=TODAY)
    assert decision.outcome == "watchlist"
    assert decision.reason == "EPSS 0.01 below the policy minimum 0.05"
    assert _epss_check(decision)["source"] == "opencrq"


def test_no_epss_anywhere_stays_held_on_score_missing() -> None:
    facts = store.with_opencrq_scores(replace(_cve(), cve_cvss=8.1), (None, None), gate.LOOKUP_READ)
    decision = gate.decide(_profile(epss_min=0.05), facts, today=TODAY)
    assert decision.outcome == "watchlist" and decision.record["reason_code"] == "score_missing"


def test_opencrq_unreachable_leaves_the_decision_unchanged_and_notes_the_read() -> None:
    facts = store.with_opencrq_scores(replace(_cve(), cve_cvss=8.1), (None, None), "OpenCRQ not read: no connection")
    decision = gate.decide(_profile(epss_min=0.05), facts, today=TODAY)
    assert decision.record["reason_code"] == "score_missing"
    assert decision.record["reconcile"]["score_lookup_opencrq"] == "OpenCRQ not read: no connection"


def test_scores_missing_is_judged_against_the_policy_minimums() -> None:
    full = replace(_cve(), cve_cvss=8.1, cve_epss=0.2)
    assert store._scores_missing(_profile(epss_min=0.05), full) is False
    assert store._scores_missing(_profile(epss_min=0.05), replace(_cve(), cve_cvss=8.1)) is True
    assert store._scores_missing(_profile(cvss_min=7.0), replace(_cve(), cve_cvss=8.1)) is False
    assert store._scores_missing(_profile(), _cve()) is False


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}

    def begin_nested(self) -> _Nested:
        return _Nested()


def _row() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), recorded_by=str(READER))


@pytest.fixture(autouse=True)
def _no_fallback_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(db: Any) -> None:
        return None

    monkeypatch.setattr(store, "default_scenario_reader", none)


def _opencti(found: tuple[float | None, float | None, bool]) -> Any:
    async def read(
        db: Any, reader: Any, cves: list[str], *, release: bool = False
    ) -> tuple[tuple[float | None, float | None, bool], str]:
        return found, gate.LOOKUP_READ

    return read


@pytest.mark.asyncio
async def test_with_cve_scores_reads_opencrq_once_only_when_opencti_leaves_a_score_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def opencrq(db: Any, *, user_id: uuid.UUID | None, cves: list[str]) -> Scores:
        assert user_id == READER
        calls.append(list(cves))
        return (None, 0.7), gate.LOOKUP_READ

    monkeypatch.setattr(ctem_cve_software, "cve_scores", _opencti((8.1, None, False)))
    monkeypatch.setattr(store, "read_opencrq_scores", opencrq)
    db: Any = _Db()
    profile = _profile(epss_min=0.05)
    facts = await store._with_cve_scores(db, _row(), _cve(), profile)
    assert (facts.cve_epss, facts.cve_epss_source, facts.opencrq_score_lookup) == (0.7, "opencrq", gate.LOOKUP_READ)
    again = await store._with_cve_scores(db, _row(), _cve(), profile)
    assert again.cve_epss == 0.7 and calls == [["CVE-2026-21932"]]  # cached for the session
    offline = await store._with_cve_scores(db, _row(), _cve(), profile, remote=False)
    assert offline.cve_epss == 0.7 and len(calls) == 1


@pytest.mark.asyncio
async def test_with_cve_scores_skips_opencrq_when_opencti_holds_every_needed_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def opencrq(db: Any, *, user_id: uuid.UUID | None, cves: list[str]) -> Scores:
        raise AssertionError("OpenCRQ read although OpenCTI held the scores")

    monkeypatch.setattr(ctem_cve_software, "cve_scores", _opencti((8.1, 0.3, False)))
    monkeypatch.setattr(store, "read_opencrq_scores", opencrq)
    db: Any = _Db()
    facts = await store._with_cve_scores(db, _row(), _cve(), _profile(epss_min=0.05))
    assert (facts.cve_epss, facts.cve_epss_source, facts.opencrq_score_lookup) == (0.3, "opencti", "")


@pytest.mark.asyncio
async def test_with_cve_scores_never_raises_when_the_opencrq_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def opencrq(db: Any, *, user_id: uuid.UUID | None, cves: list[str]) -> Scores:
        raise RuntimeError("boom")

    monkeypatch.setattr(ctem_cve_software, "cve_scores", _opencti((8.1, None, False)))
    monkeypatch.setattr(store, "read_opencrq_scores", opencrq)
    db: Any = _Db()
    facts = await store._with_cve_scores(db, _row(), _cve(), _profile(epss_min=0.05))
    assert facts.cve_epss is None and facts.opencrq_score_lookup == store.OPENCRQ_SCORES_FAILED


@pytest.mark.asyncio
async def test_read_opencrq_scores_keeps_the_highest_and_answers_without_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.integrations.providers.opencrq import risk_scenarios
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    rows: dict[str, dict[str, Any]] = {"CVE-1": {"cvss": 7.5, "epss": "0.2"}, "CVE-2": {"cvss": None, "epss": 0.6}}

    async def connection(db: Any, user_id: str) -> tuple[str, dict[str, str]] | str:
        return "https://crq.example", {}

    async def tenants(base_url: str, headers: Any, **kw: Any) -> tuple[list[dict[str, str]], None]:
        return [{"id": "t1", "name": "T"}], None

    async def trpc(
        base_url: str, headers: Any, procedure: str, action: str, *, input: Any = None, tenant_id: str = "", **kw: Any
    ) -> tuple[Any, str | None]:
        assert procedure == "cve.getInfo"
        cve = input["cveId"]
        return (rows[cve], None) if cve in rows else (None, "not found")

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", connection)
    monkeypatch.setattr(risk_scenarios, "tenants", tenants)
    stub_trpc(monkeypatch, trpc)
    db: Any = object()
    found, how = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1", "CVE-2", "CVE-3"])
    assert found == (7.5, 0.6) and how == gate.LOOKUP_READ

    async def no_connection(db: Any, user_id: str) -> str:
        return "no OpenCRQ integration"

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", no_connection)
    found, how = await store.read_opencrq_scores(db, user_id=READER, cves=["CVE-1"])
    assert found == (None, None) and how == "OpenCRQ not read: no OpenCRQ integration"
    assert await store.read_opencrq_scores(db, user_id=None, cves=["CVE-1"]) == (
        (None, None),
        "OpenCRQ not read: no reader",
    )
