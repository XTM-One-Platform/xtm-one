# SPDX-License-Identifier: Apache-2.0

"""#7563: the platform sends no request to a third-party service nobody configured.

The "no request" tests record what the HTTP client is asked to send: every call is refused, and the list of
the hosts asked must be empty.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.core import security_options
from app.core.config import Settings, settings
from app.integrations import score_sources
from app.integrations.providers import vuln_intel
from app.integrations.score_sources import CveScores
from app.llm import model_catalog
from app.services import investigation_packs as packs
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import score_enrichment
from app.services.ctem.core import evidence_scores, module_account
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals as ctem_signals
from app.services.health import platform_checks
from app.services.investigation_continuation import ContinuableStep, pack_from_steps
from app.services.investigation_public_lookups import PUBLIC_LOOKUPS
from app.services.organization import profile as oc
from app.services.stix_extraction import knowledge

TODAY = date(2027, 1, 1)
CVE = "CVE-2026-7563"
OFF = gate.LOOKUP_NOT_CONNECTED
READ_AT = "2026-12-20T10:00:00+00:00"


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The hosts the HTTP client was asked to reach; each call fails, as with no internet access."""
    hosts: list[str] = []

    async def send(_self: httpx.AsyncClient, request: httpx.Request, **_kw: Any) -> httpx.Response:
        hosts.append(request.url.host)
        raise httpx.ConnectError("no network in this test", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return hosts


class _Db:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {}

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        yield


def _profile(**policy: Any) -> oc.OrganizationProfile:
    software = [{"product": "Tomcat", "vendor": "apache"}]
    return oc.parse_profile({"software": software, "prioritization_policy": policy})


DEFAULT = {"cvss_min": 7.0, "epss_min": 0.1}


def _facts(**evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="manual",
        evidence={"software": "Tomcat", **evidence},
    )


def _with(facts: gate.SignalFacts, opencti: str = OFF, opencrq: str = OFF, enrichment: str = OFF) -> gate.SignalFacts:
    return replace(facts, score_lookup=opencti, opencrq_score_lookup=opencrq, enrichment_score_lookup=enrichment)


def _check(decision: gate.Decision, rule: str) -> dict[str, Any]:
    checks: list[dict[str, Any]] = decision.record["policy_checks"]
    return next(c for c in checks if c["rule"] == rule)


def _platform(
    monkeypatch: pytest.MonkeyPatch, *, opencti: tuple[Any, str] | None = None, scoring: bool = False
) -> list[tuple[str, ...]]:
    """A platform with OpenCTI answering *opencti* (``None``: not connected), no OpenCRQ, and the scoring
    integration turned on or not. Returns the scores asked of that integration."""
    needed: list[tuple[str, ...]] = []

    async def module_connected(_db: Any, module: str) -> bool:
        return module == "opencti" and opencti is not None

    async def cve_scores(*_a: Any, **_kw: Any) -> Any:
        return opencti if opencti is not None else ((None, None, False), OFF)

    async def nobody(_db: Any) -> None:
        return None

    async def connection(_db: Any) -> Any:
        row = SimpleNamespace(api_key_enc=None, relay_group_id=None)
        return score_enrichment.ScoringConnection("vuln_intel", row) if scoring else None

    async def direct(_db: Any, _row: Any) -> None:
        return None

    async def signal_scores(_token: str, _cves: Any, *, needs: Any, timeout: float) -> tuple[CveScores, bool]:
        needed.append(tuple(needs))
        return CveScores(cvss=9.8, cvss_version="3", epss=0.7, kev=True), True

    monkeypatch.setattr(module_account, "module_connected", module_connected)
    monkeypatch.setattr(ctem_cve_software, "cve_scores", cve_scores)
    monkeypatch.setattr(store, "default_scenario_reader", nobody)
    monkeypatch.setattr(score_enrichment, "scoring_connection", connection)
    monkeypatch.setattr("app.services.relays.integration_egress_route", direct)
    if scoring:
        monkeypatch.setattr(vuln_intel, "signal_scores", signal_scores)
    return needed


async def _read(facts: gate.SignalFacts, *, decision: Any = None, **policy: Any) -> gate.SignalFacts:
    db: Any = _Db()
    row: Any = SimpleNamespace(id=uuid.UUID(int=7563), recorded_by="system", decision=decision)
    return await store._with_cve_scores(db, row, facts, _profile(**(policy or DEFAULT)))


# ── Nothing is asked ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_signal_is_scored_with_no_request_when_nothing_is_connected(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    _platform(monkeypatch)
    facts = await _read(_facts(severity="high"))
    decision = gate.decide(_profile(**DEFAULT), facts, today=TODAY)
    assert asked == []
    assert decision.record.get("reason_code") not in ("score_missing", "score_below_policy")
    assert _check(decision, "epss_min")["evaluated"] is False
    assert _check(decision, "cvss_min")["source"] == "severity"


@pytest.mark.asyncio
async def test_attack_is_not_downloaded_without_its_integration(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    async def none() -> None:
        return None

    monkeypatch.setattr(knowledge, "_configured_source", none)
    assert await knowledge.attack_knowledge(["mimikatz"]) is None
    assert await knowledge.attack_catalogue() is None
    assert await knowledge.attack_connected() is False
    assert asked == []


@pytest.mark.asyncio
async def test_the_version_is_not_checked_until_it_is_turned_on(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    async def closed(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(platform_checks, "close_out", closed)
    (result,) = await platform_checks.version_behind(None, datetime.now(UTC))  # type: ignore[arg-type]
    assert asked == []
    assert result.not_read is True and result.failing is False

    monkeypatch.setattr(settings, "version_check_enabled", True)
    monkeypatch.setattr("app.services.xtm_hub_registration.registration_platform_version", lambda: "1.261231.0")
    await platform_checks.version_behind(None, datetime.now(UTC))  # type: ignore[arg-type]
    assert asked == ["api.github.com"]


@pytest.mark.parametrize(("url", "sync", "row", "read"), [("", False, None, False), ("x", False, None, True)])
@pytest.mark.asyncio
async def test_the_model_catalog_is_read_on_the_schedule_only_once_a_source_is_named(
    monkeypatch: pytest.MonkeyPatch, url: str, sync: bool, row: Any, read: bool
) -> None:
    async def load_row(_db: Any) -> Any:
        return row

    @asynccontextmanager
    async def session() -> Any:
        yield None

    monkeypatch.setattr("app.core.database.async_session", session)
    monkeypatch.setattr(model_catalog, "load_row", load_row)
    monkeypatch.setattr(settings, "model_prices_git_sync_url", url)
    monkeypatch.setattr(settings, "model_prices_git_sync_enabled", sync)
    assert await model_catalog.source_configured() is read
    row = SimpleNamespace(source_url=model_catalog.DEFAULT_SOURCE_URL)
    assert await model_catalog.source_configured() is True


def test_an_investigation_queries_no_public_service_until_it_is_turned_on(monkeypatch: pytest.MonkeyPatch) -> None:
    pack = packs.WEB_GENERAL
    names = {lookup.name for lookup in PUBLIC_LOOKUPS}
    assert not {s.name for s in pack.sources_for("domain")} & names
    assert set(pack.public_lookups_off("domain")) <= names and pack.public_lookups_off("domain")
    monkeypatch.setattr(packs, "public_lookups_enabled", lambda: True)
    assert {s.name for s in pack.sources_for("domain")} & names
    assert pack.public_lookups_off("domain") == ()


def test_a_continued_investigation_does_not_bring_a_public_lookup_back(monkeypatch: pytest.MonkeyPatch) -> None:
    (source, *_) = [s for s in packs.WEB_GENERAL.sources if s.is_public_lookup]
    rebuilt = packs.SourceDefinition.from_ref(source.to_ref(), subject_types=("domain",))
    step = ContinuableStep(
        step_id=uuid.uuid4(), source_name=rebuilt.name, source_pack_slug=None, position=0, source=rebuilt
    )
    pack = pack_from_steps((step,), subject_type="domain", allowance=1)
    assert rebuilt.is_switched_off and pack.sources_for("domain") == ()
    monkeypatch.setattr(packs, "public_lookups_enabled", lambda: True)
    assert pack.sources_for("domain") == (rebuilt,)


def test_every_switch_is_off_by_default() -> None:
    for name in ("investigation_public_lookups_enabled", "version_check_enabled"):
        assert Settings.model_fields[name].default is False
        assert security_options.security_option(name) is False
    # A connection made before the option holds nothing under its name.
    assert not any(score_sources.turned_on(extra) for extra in (None, {}, {"use_for_signal_scoring": "off"}, "on"))
    assert score_sources.turned_on({"use_for_signal_scoring": "on"}) is True


# ── What decides when a source is missing, silent or empty ──────────────────


@pytest.mark.parametrize("missing_score", ["hold", "pass"])
def test_an_epss_nothing_can_give_holds_nothing(missing_score: str) -> None:
    facts = _with(_facts(cvss=9.0))
    decision = gate.decide(_profile(**DEFAULT, missing_score=missing_score), facts, today=TODAY)
    assert decision.record.get("reason_code") != "score_missing"
    assert gate.held_for_missing_score(_profile(**DEFAULT).prioritization_policy, facts) is False


@pytest.mark.parametrize(
    "facts",
    [_with(_facts(cvss=9.0), opencti="read"), _with(_facts(cvss=9.0), enrichment="read")],
    ids=["opencti", "integration"],
)
def test_a_source_read_that_holds_no_epss_still_follows_missing_score(facts: gate.SignalFacts) -> None:
    assert gate.decide(_profile(**DEFAULT), facts, today=TODAY).record["reason_code"] == "score_missing"
    assert gate.held_for_missing_score(_profile(**DEFAULT).prioritization_policy, facts) is True


def test_no_criterion_read_at_all_follows_missing_score() -> None:
    facts = _with(_facts())
    assert gate.decide(_profile(**DEFAULT), facts, today=TODAY).record["reason_code"] == "score_missing"
    assert gate.held_for_missing_score(_profile(**DEFAULT).prioritization_policy, facts) is True
    passed = gate.decide(_profile(**DEFAULT, missing_score="pass"), facts, today=TODAY)
    assert passed.record.get("reason_code") != "score_missing"


@pytest.mark.asyncio
async def test_opencti_holding_the_scores_is_the_only_source_asked(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    needed = _platform(monkeypatch, opencti=((8.1, 0.4, False), "read"), scoring=True)
    facts = await _read(_facts())
    assert (facts.cve_cvss, facts.cve_epss) == (8.1, 0.4)
    assert needed == [] and asked == []


@pytest.mark.asyncio
async def test_opencti_not_answering_is_waited_for_and_nothing_else_is_asked(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    needed = _platform(monkeypatch, opencti=((None, None, False), ctem_cve_software.LOOKUP_FAILED), scoring=True)
    facts = await _read(_facts(severity="high"))
    assert needed == [] and asked == [] and facts.enrichment_score_lookup == ""
    assert gate.decide(_profile(**DEFAULT), facts, today=TODAY).record["reason_code"] == "score_missing"


# ── The integration an administrator chose ──────────────────────────────────


@pytest.mark.asyncio
async def test_the_integration_gives_only_what_is_missing_and_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    needed = _platform(monkeypatch, opencti=((8.1, None, False), "read"), scoring=True)
    facts = await _read(_facts())
    assert needed == [("epss",)]
    assert facts.cve_cvss == 8.1 and (facts.cve_epss, facts.cve_epss_source) == (0.7, "vuln_intel")
    decision = gate.decide(_profile(**DEFAULT, kev_always_in=False), facts, today=TODAY)
    assert _check(decision, "epss_min")["source"] == "vuln_intel"
    listed = gate.decide(_profile(**DEFAULT, kev_always_in=True), facts, today=TODAY)
    assert _check(listed, "kev_always_in")["source"] == "vuln_intel"


@pytest.mark.asyncio
async def test_an_integration_that_fails_holds_the_signal_and_raises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, scoring=True)

    async def down(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(vuln_intel, "signal_scores", down)
    facts = await _read(_facts(cvss=9.0))
    assert facts.enrichment_score_lookup == score_enrichment.LOOKUP_FAILED
    assert gate.decide(_profile(**DEFAULT), facts, today=TODAY).record["reason_code"] == "score_missing"


@pytest.mark.asyncio
async def test_connected_with_the_switch_off_is_asked_nothing(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    needed = _platform(monkeypatch, scoring=False)
    facts = await _read(_facts(severity="high"))
    assert needed == [] and asked == [] and facts.enrichment_score_lookup == OFF


@pytest.mark.asyncio
async def test_the_integration_reads_the_scores_asked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def kev() -> bool:
        return True

    async def epss(params: dict[str, Any], _action: str) -> tuple[dict[str, Any], None]:
        calls.append(params["cve"])
        return {"data": [{"cve": CVE, "epss": "0.42"}]}, None

    async def nvd(*_a: Any) -> Any:
        raise AssertionError("the CVSS was not asked")

    monkeypatch.setattr(vuln_intel, "_read_kev", kev)
    monkeypatch.setattr(vuln_intel, "_epss_json", epss)
    monkeypatch.setattr(vuln_intel, "_nvd_json", nvd)
    for _ in range(2):
        scores, complete = await vuln_intel.signal_scores("", [CVE, "CVE-2026-1001"], needs=("epss",), timeout=5)
        assert complete is True and scores.epss == 0.42 and scores.cvss is None
    assert calls == [f"{CVE},CVE-2026-1001"]


def test_every_scoring_option_says_what_it_does_under_its_field() -> None:
    """The option does nothing on a personal integration and sends CVE ids out: the form says both, always visible."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    for provider in score_sources.score_source_providers():
        entry: Any = PROVIDER_CATALOG[provider]
        help_line = entry["extra_field_inputs"][score_sources.SIGNAL_SCORING_FIELD]["help"]
        assert "company-managed" in help_line and "CVE ids" in help_line


@pytest.mark.parametrize(
    ("opencti", "scoring", "given"),
    [(None, False, False), (((None, None, False), "read"), False, True), (None, True, True)],
    ids=["nothing", "opencti", "integration"],
)
@pytest.mark.asyncio
async def test_the_policy_page_says_which_scores_a_source_can_give(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], opencti: Any, scoring: bool, given: bool
) -> None:
    needed = _platform(monkeypatch, opencti=opencti, scoring=scoring)
    row = SimpleNamespace(id=uuid.UUID(int=1), name="Vulnerability Intelligence")
    off: list[Any] = [None, score_enrichment.ScoringConnection("vuln_intel", row)]

    async def switched_off(_db: Any) -> Any:
        return off[0]

    monkeypatch.setattr(score_enrichment, "switched_off_connection", switched_off)
    db: Any = _Db()
    assert await store.score_criteria(db) == {"cvss": given, "epss": given, "scoring_off": None}
    del off[0]
    named = {"id": str(row.id), "name": row.name}
    assert await store.score_criteria(db) == {"cvss": given, "epss": given, "scoring_off": named}
    assert needed == [] and asked == []


# ── The upgrade re-decides nothing ──────────────────────────────────────────


def _public_record(**kev: Any) -> dict[str, Any]:
    """A decision taken while the public data was still read."""
    check: dict[str, Any] = {"rule": "epss_min", "value": 0.42, "threshold": 0.1, "passed": True, "source": "public"}
    if kev:
        check = {"rule": "kev_always_in", "value": True, "passed": True}
    return {"decided_at": READ_AT, "reconcile": {"score_lookup_public": "read"}, "policy_checks": [check]}


@pytest.mark.asyncio
async def test_a_public_epss_a_decision_was_taken_on_is_kept_with_its_date(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    _platform(monkeypatch)
    record: Any = _public_record()
    # Twice: the decision recorded after the upgrade keeps it too.
    for _ in range(2):
        facts = await _read(_facts(cvss=9.0), decision=record)
        decision = gate.decide(_profile(**DEFAULT), facts, today=TODAY)
        check = _check(decision, "epss_min")
        assert (check["value"], check["source"], check["read_at"]) == (0.42, "public", READ_AT)
        record = {**decision.record, "decided_at": "2027-01-01T00:00:00+00:00"}
    assert asked == []


@pytest.mark.asyncio
async def test_a_public_kev_listing_a_decision_was_taken_on_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch)
    facts = await _read(_facts(cvss=3.0), decision=_public_record(kev=True))
    decision = gate.decide(_profile(**DEFAULT, kev_always_in=True), facts, today=TODAY)
    check = _check(decision, "kev_always_in")
    assert check["passed"] is True and (check["source"], check["read_at"]) == ("public", READ_AT)


@pytest.mark.asyncio
async def test_a_configured_source_replaces_a_kept_public_score(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, scoring=True)
    facts = await _read(_facts(cvss=9.0), decision=_public_record())
    assert (facts.cve_epss, facts.cve_epss_source) == (0.7, "vuln_intel")


def test_the_next_sync_does_not_erase_a_kev_or_an_epss() -> None:
    stored = {"cve": CVE, "kev": True, "epss": 0.42, "cvss": 7.5}
    again = {"cve": CVE, "cvss": 7.8}
    first = ctem_signals.merge_evidence(stored, again, read_at=READ_AT)
    later = ctem_signals.merge_evidence(first, again, read_at="2027-01-02T00:00:00+00:00")
    for merged in (first, later):
        assert (merged["kev"], merged["epss"], merged["cvss"]) == (True, 0.42, 7.8)
        assert merged[evidence_scores.KEPT_SCORES_KEY] == {"kev": READ_AT, "epss": READ_AT}
    # A source that states them again is believed.
    stated = ctem_signals.merge_evidence(later, {**again, "kev": False, "epss": 0.01}, read_at=READ_AT)
    assert (stated["kev"], stated["epss"]) == (False, 0.01)
    assert evidence_scores.KEPT_SCORES_KEY not in stated
