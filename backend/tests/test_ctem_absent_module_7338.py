# SPDX-License-Identifier: Apache-2.0

"""#7338: a module that is not connected is no outage: the recompute applies the others, and nothing waits for it."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_versions, public_scores
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_asset_table
from app.services.ctem.cases import cases_source as source
from app.services.ctem.core import module_account
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import signal_facts
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 12, 30)
CVE = "CVE-2026-7338"
READER = uuid.UUID("00000000-0000-0000-0000-000000007338")


class _Db:
    """A session holding only what the reads use: its cache and a savepoint."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {}

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        yield


@pytest.fixture(autouse=True)
def _fresh_feeds() -> Iterator[None]:
    public_scores.forget()
    yield
    public_scores.forget()


def _modules(monkeypatch: pytest.MonkeyPatch, *connected: str) -> None:
    async def module_connected(db: Any, module: str) -> bool:
        return module in connected

    monkeypatch.setattr(module_account, "module_connected", module_connected)


def _issue(provider: str) -> SourceIssue:
    return SourceIssue(source=provider, external_id="live", name=CVE, cve=CVE, product="Tomcat")


def _reads(monkeypatch: pytest.MonkeyPatch, *creds_for: str, failing: str | None = None) -> None:
    async def stack(db: Any) -> list[dict[str, str]]:
        return [{"name": "Tomcat", "vendor": "Apache", "version": "9.0.1"}]

    async def creds(db: Any, user_id: str, provider: str, **_kw: Any) -> tuple[str, dict[str, str]] | None:
        return (f"https://{provider}", {}) if provider in creds_for else None

    async def opencti(client: Any, base_url: str, headers: Any, stack: Any) -> source.OpenCtiRead | None:
        return None if failing == "opencti" else source.OpenCtiRead([_issue("opencti")])

    async def openaev(client: Any, base_url: str, headers: Any, now: Any) -> list[Any] | None:
        return None if failing == "openaev" else [_issue("openaev")]

    monkeypatch.setattr(source, "organization_software", stack)
    monkeypatch.setattr(source, "user_creds", creds)
    monkeypatch.setattr(source, "_read_opencti", opencti)
    monkeypatch.setattr(source, "_read_openaev", openaev)
    monkeypatch.setattr(source, "attach_probe", lambda headers, base_url: headers)


# ── The recompute ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "connected", [(), ("opencti",), ("openaev",), ("opencti", "openaev")], ids=["none", "opencti", "openaev", "both"]
)
async def test_every_combination_of_modules_reads_what_is_connected(
    monkeypatch: pytest.MonkeyPatch, connected: tuple[str, ...]
) -> None:
    _modules(monkeypatch, *connected)
    _reads(monkeypatch, *connected)
    read = await source.read_open_issues(_Db(), "u-1", "cyber")  # type: ignore[arg-type]
    assert read.missing == [] and read.reasons == {}
    assert sorted(read.absent) == sorted({"opencti", "openaev"} - set(connected))
    assert sorted({i.source for i in read.issues}) == sorted(connected)


@pytest.mark.asyncio
async def test_connected_with_no_access_for_this_reader_is_still_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    _modules(monkeypatch, "opencti", "openaev")
    _reads(monkeypatch, "openaev")
    read = await source.read_open_issues(_Db(), "u-1", "cyber")  # type: ignore[arg-type]
    assert read.absent == [] and read.reasons == {"opencti": source.REASON_NOT_CONNECTED}


@pytest.mark.asyncio
async def test_connected_and_not_answering_is_still_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    _modules(monkeypatch, "opencti", "openaev")
    _reads(monkeypatch, "opencti", "openaev", failing="opencti")
    read = await source.read_open_issues(_Db(), "u-1", "cyber")  # type: ignore[arg-type]
    assert read.missing == ["opencti"] and read.absent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["opencti", "openaev"])
async def test_members_of_a_disconnected_module_are_never_answered_closed(
    monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    """A module disconnected by accident closes nothing: its members are neither closed nor read as gone."""
    present = {"opencti": "openaev", "openaev": "opencti"}[gone]
    _modules(monkeypatch, present)
    _reads(monkeypatch, present)
    read = source.SourceRead()
    await source._read_case_members(_Db(), "u-1", read, {gone: ["x1", "x2"]})  # type: ignore[arg-type]
    assert read.absent == [gone] and read.missing == []
    assert read.closed == [] and list(read.gone) == [] and read.issues == []


@pytest.mark.asyncio
async def test_the_recompute_applies_the_modules_present_and_names_the_absent_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAEV not connected: an issue fixed in OpenCTI is closed, and OpenAEV's members are named unseen."""
    applied: dict[str, Any] = {}

    async def read(db: Any, user_id: str, vertical: str, **_kw: Any) -> source.SourceRead:
        fixed = SourceIssue(source="opencti", external_id="fixed", name=CVE)
        return source.SourceRead(issues=[_issue("opencti")], closed=[fixed], absent=["openaev"])

    async def apply(db: Any, **kw: Any) -> dict[str, int]:
        applied.update(kw)
        return {"created": 0, "updated": 0, "resolved": 1, "reopened": 0, "no_known_fix": 0}

    async def members(db: Any, *, organization_id: Any, vertical: str) -> list[str]:
        return ["opencti:fixed", "openaev:f-1"]

    async def forget(user_id: str, vertical: str) -> None:
        return None

    from tests.test_ctem_cases_source import _write_db

    monkeypatch.setattr(source, "read_open_issues", read)
    monkeypatch.setattr(source.store, "apply_recompute", apply)
    monkeypatch.setattr(source.store, "member_ids", members)
    monkeypatch.setattr("app.services.ctem.cases.view_generation.forget_view", forget)
    answer = await source.recompute_for_user(
        _write_db(),
        organization_id=uuid.uuid4(),
        user_id="u-1",
        vertical="cyber",
    )
    assert answer["applied"] is True and answer["not_connected"] == ["openaev"] and answer["missing"] == []
    assert list(applied["closed"]) == ["opencti:fixed"] and list(applied["absent"]) == ["openaev"]


# ── What the viewer is told ─────────────────────────────────────────────────


def _case() -> CtemCase:
    now = datetime.now(UTC)
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade Tomcat",
        remediation_kind="upgrade",
        keys=["upgrade:apache/tomcat@latest"],
        pinned_issues=[],
        state="new",
        state_since=now,
        severity="P2",
    )


def test_a_case_names_its_disconnected_source_and_keeps_its_issue_open() -> None:
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source="openaev", external_id="f-1", open=True)]
    view = view_of.ViewerView(absent=["openaev"], unavailable={"openaev:f-1"})
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    assert rendered["sources_disconnected"] == ["openaev"] and rendered["details_unavailable"] == []
    assert rendered["open_issue_count"] == 1
    assert rendered["aggregates_reason"] == view_of.AGGREGATES_DISCONNECTED_REASON


def test_a_case_of_a_module_that_did_not_answer_still_says_so() -> None:
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source="openaev", external_id="f-1", open=True)]
    view = view_of.ViewerView(missing=["openaev"], reasons={"openaev": "timeout"}, unavailable={"openaev:f-1"})
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    assert rendered["details_unavailable"] == ["openaev"] and rendered["sources_disconnected"] == []


def test_the_view_keeps_the_absent_modules_and_reads_a_cache_written_before_them() -> None:
    view = view_of.ViewerView(absent=["opencti"])
    assert view_of.ViewerView.from_json(view.to_json()).absent == ["opencti"]
    old = json.dumps({"issues": [], "missing": [], "complete": True})
    assert view_of.ViewerView.from_json(old).absent == []


# ── The scores ──────────────────────────────────────────────────────────────


def _profile(**policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile({"software": [{"product": "Tomcat", "vendor": "apache"}], "prioritization_policy": policy})


def _facts(**evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="manual",
        evidence={"software": "Tomcat", **evidence},
    )


def _absent(facts: gate.SignalFacts) -> gate.SignalFacts:
    return replace(facts, score_lookup=gate.LOOKUP_NOT_CONNECTED, opencrq_score_lookup=gate.LOOKUP_NOT_CONNECTED)


def _check(decision: gate.Decision, rule: str) -> dict[str, Any]:
    return next(c for c in decision.record["policy_checks"] if c["rule"] == rule)


def _feeds(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    @asynccontextmanager
    async def client(**_kw: Any) -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            yield http

    monkeypatch.setattr(public_scores, "egress_client", client)


def _public(request: httpx.Request) -> httpx.Response:
    if "cisa.gov" in request.url.host:
        return httpx.Response(200, json={"vulnerabilities": [{"cveID": CVE}]})
    return httpx.Response(200, json={"data": [{"cve": CVE, "epss": "0.42"}]})


@pytest.mark.asyncio
async def test_with_no_module_the_scores_are_read_from_the_public_data(monkeypatch: pytest.MonkeyPatch) -> None:
    _modules(monkeypatch)
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return _public(request)

    async def not_connected(*_a: Any, **_kw: Any) -> Any:
        return (None, None, False), gate.LOOKUP_NOT_CONNECTED

    async def no_reader(db: Any) -> None:
        return None

    _feeds(monkeypatch, handler)
    monkeypatch.setattr(ctem_cve_software, "cve_scores", not_connected)
    monkeypatch.setattr(store, "default_scenario_reader", no_reader)
    db: Any = _Db()
    row: Any = SimpleNamespace(id=uuid.uuid4(), recorded_by="system")
    profile = _profile(epss_min=0.1)
    facts = await store._with_cve_scores(db, row, _facts(), profile)
    assert facts.opencrq_score_lookup == gate.LOOKUP_NOT_CONNECTED
    assert (facts.cve_epss, facts.cve_epss_source, facts.cve_kev) == (0.42, "public", True)
    decision = gate.decide(profile, facts, today=TODAY)
    assert decision.record.get("reason_code") != "score_missing"
    assert decision.record["reconcile"]["score_lookup_public"] == "read"
    again = await store._with_cve_scores(db, row, _facts(), profile, remote=False)
    assert again.cve_epss == 0.42 and len(asked) == 2  # one read of each feed, held for the session


@pytest.mark.asyncio
async def test_a_platform_with_no_internet_access_gets_no_score_and_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        raise httpx.ConnectError("no route to host")

    _feeds(monkeypatch, handler)
    assert await public_scores.public_scores([CVE], timeout=1) == ((None, False), public_scores.LOOKUP_FAILED)
    # A feed that did not answer rests: the next signal does not spend a timeout on it.
    assert await public_scores.public_scores([CVE], timeout=1) == ((None, False), public_scores.LOOKUP_FAILED)
    assert len(asked) == 2
    facts = store.with_public_scores(_absent(_facts()), (None, False), public_scores.LOOKUP_FAILED)
    held = gate.decide(_profile(epss_min=0.1), facts, today=TODAY)
    assert held.outcome == "watchlist" and held.record["reason_code"] == "score_missing"


@pytest.mark.parametrize(("severity", "passes"), [("critical", True), ("high", True), ("medium", False)])
def test_a_cvss_no_module_holds_is_weighed_on_the_severity_of_the_source(severity: str, passes: bool) -> None:
    decision = gate.decide(_profile(cvss_min=7.0), _absent(_facts(severity=severity)), today=TODAY)
    check = _check(decision, "cvss_min")
    assert check["source"] == "severity" and check["value"] == severity and check["passed"] is passes
    assert (decision.record.get("reason_code") == "score_below_policy") is not passes


def test_no_score_and_no_severity_follows_missing_score() -> None:
    decision = gate.decide(_profile(cvss_min=7.0), _absent(_facts()), today=TODAY)
    assert decision.record["reason_code"] == "score_missing"


def test_a_module_that_did_not_answer_is_waited_for_and_no_severity_replaces_its_score() -> None:
    facts = replace(_absent(_facts(severity="critical")), score_lookup="OpenCTI did not answer")
    assert gate.scores_settled(facts) is False
    decision = gate.decide(_profile(cvss_min=7.0), facts, today=TODAY)
    assert decision.record["reason_code"] == "score_missing"


def test_a_score_a_module_holds_is_never_replaced_by_the_public_one() -> None:
    held = replace(_facts(), cve_epss=0.02, cve_epss_source="opencti")
    facts = store.with_public_scores(held, (0.9, False), "read")
    assert (facts.cve_epss, facts.cve_epss_source) == (0.02, "opencti")


def test_a_public_score_reaches_the_case_member_with_its_source() -> None:
    checks = [{"rule": "epss_min", "value": 0.42, "source": "public"}]
    out = signal_facts.decision_opencrq_scores({"policy_checks": checks})
    assert (out["epss"], out["epss_source"]) == (0.42, "public")


# ── Known exploited, not read ───────────────────────────────────────────────


def _member(name: str, kev: bool | None, *assets: str) -> dict[str, Any]:
    return {"source": "signal", "external_id": name, "open": True, "cve": name, "kev": kev, "assets": list(assets)}


@pytest.mark.parametrize(
    ("read", "shown"),
    [
        ((None,), None),
        ((False, None), None),
        ((None, False), None),
        ((None, True), True),
        ((True, None), True),
        ((False, False), False),
    ],
)
def test_an_asset_says_no_only_when_every_issue_naming_it_was_read(
    read: tuple[bool | None, ...], shown: bool | None
) -> None:
    issues = [_member(f"CVE-2026-{n}", kev, "fw-01") for n, kev in enumerate(read)]
    affected = case_versions.affected_assets(issues)
    (row,) = case_asset_table.fold(affected=affected, findings=[])["rows"]
    assert affected["assets"][0]["kev"] is shown and row["kev"] is shown


def test_with_opencti_absent_a_signal_leaves_the_kev_of_its_asset_unknown() -> None:
    signal = SourceIssue(source="signal", external_id="s-1", name=CVE, assets=("fw-01",))
    (issue,) = source.enrich_signal_issues([signal], {signal.member_id: [CVE]}, [])
    affected = case_versions.affected_assets([_member(CVE, issue.kev, *issue.assets)])
    assert issue.kev is None and affected["assets"][0]["kev"] is None


@pytest.mark.parametrize(("read", "shown"), [(None, None), (False, False), (True, True), ("no other issue", None)])
def test_an_openaev_finding_takes_the_reading_of_its_cve_and_never_says_no_itself(
    read: Any, shown: bool | None
) -> None:
    finding = {**_member(CVE, False, "fw-02"), "source": "openaev"}
    others = [] if read == "no other issue" else [_member(CVE, read, "fw-01")]
    rows = {a["name"]: a["kev"] for a in case_versions.affected_assets([finding, *others])["assets"]}
    assert rows["fw-02"] is shown


def test_an_issue_without_its_details_leaves_the_kev_of_its_asset_unknown() -> None:
    issue = {"source": "opencti", "external_id": "v-1", "open": True, "details_unavailable": True, "assets": ["fw-01"]}
    assert case_versions.affected_assets([issue])["assets"][0]["kev"] is None


def test_known_exploited_comes_first_then_unknown_then_no() -> None:
    issues = [_member("CVE-1", False, "a"), _member("CVE-2", None, "b"), _member("CVE-3", True, "c")]
    affected = case_versions.affected_assets(issues)
    assert [a["name"] for a in affected["assets"]] == ["c", "b", "a"]
    assert [r["name"] for r in case_asset_table.fold(affected=affected, findings=[])["rows"]] == ["c", "b", "a"]


@pytest.mark.parametrize(("read", "shown"), [(None, None), (False, False), (True, False)])
def test_an_asset_the_inventory_adds_is_unknown_while_a_named_one_is(read: bool | None, shown: bool | None) -> None:
    answer = case_versions.affected_assets([_member(CVE, read, "fw-01")])
    joined = case_versions.join_patch_assets(answer, {"fw-02": {"status": "below_fixed"}})
    assert {a["name"]: a["kev"] for a in joined["assets"]} == {"fw-01": read, "fw-02": shown}


# ── OpenCRQ ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [None, READER], ids=["no reader", "reader"])
async def test_no_opencrq_is_never_noted_as_a_read_to_take_again(
    monkeypatch: pytest.MonkeyPatch, reader: uuid.UUID | None
) -> None:
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    async def no_connection(db: Any, user_id: str) -> str:
        return "no OpenCRQ integration"

    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", no_connection)
    _modules(monkeypatch)
    index = await store.read_scenarios(_Db(), user_id=reader)  # type: ignore[arg-type]
    assert index.absent is True and index.unanswered is False and index.note == "OpenCRQ is not connected"
    _modules(monkeypatch, "opencrq")
    index = await store.read_scenarios(_Db(), user_id=reader)  # type: ignore[arg-type]
    assert index.absent is False and index.note.startswith("OpenCRQ not read")
