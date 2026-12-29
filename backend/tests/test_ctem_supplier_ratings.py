# SPDX-License-Identifier: Apache-2.0

"""SecurityScorecard ratings of tracked suppliers as path 11 CTEM signals (#3927, slice 5).

Recorded fixtures only (the SecurityScorecard ``/portfolios`` and ``/portfolios/{id}/companies`` answer
shapes): no live tenant.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.providers.securityscorecard import signals as ctem_supplier_ratings
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.cases import source_reopen as ctem_source_reopen
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import schedule

ORG = uuid.uuid4()
INTEGRATION = "7b1c2d3e-4f50-4617-8a9b-0c1d2e3f4a5b"

TRACKED = {
    ctem_supplier_ratings.match_key(name): ctem_supplier_ratings.TrackedOrganization(name, rel, crit)
    for name, rel, crit in (
        ("Acme Payroll", "provider", "high"),
        ("Globex", "provider", "critical"),
        ("Initech", "partner", "medium"),
        ("Umbrella Hosting", "provider", "low"),
    )
}

PORTFOLIOS = {
    "entries": [
        {"id": "pf-vendors", "name": "Vendors", "privacy": "private"},
        {"id": "pf-critical", "name": "Critical suppliers", "privacy": "shared"},
        {"id": "../bad", "name": "Not a portfolio id"},
    ]
}
VENDORS = {
    "entries": [
        # Grade D: a finding (poor grade).
        {"name": "Acme Payroll", "domain": "acmepayroll.com", "score": 64, "grade": "D", "industry": "technology"},
        # Grade B but dropped 9 points in 30 days: a finding (score drop); matched by its domain label.
        {"name": "Globex Corporation", "domain": "globex.io", "score": 83, "grade": "B", "last30days_score_change": -9},
        # Grade A, steady: no finding.
        {"name": "Initech", "domain": "initech.com", "score": 95, "grade": "A", "last30days_score_change": 1},
        # Grade F but nobody tracks it here: never recorded.
        {"name": "Hooli", "domain": "hooli.xyz", "score": 41, "grade": "F"},
    ]
}
CRITICAL = {
    "entries": [
        # The same company in a second portfolio: one finding, both portfolios named.
        {"name": "Acme Payroll", "domain": "acmepayroll.com", "score": 64, "grade": "D"},
        # A 5-point drop stays under the threshold.
        {
            "name": "Umbrella Hosting",
            "domain": "umbrella.example",
            "score": 78,
            "grade": "C",
            "last30days_score_change": -5,
        },
    ]
}


def _get(pages: dict[str, Any], calls: list[str]) -> Any:
    async def _get_json(path: str, _action: str) -> Any:
        calls.append(path)
        answer = pages.get(path)
        if answer is None:
            raise AssertionError(f"unexpected read {path}")
        return answer

    return _get_json


def _pages() -> dict[str, Any]:
    return {
        "/portfolios": (PORTFOLIOS, None),
        "/portfolios/pf-vendors/companies": (VENDORS, None),
        "/portfolios/pf-critical/companies": (CRITICAL, None),
    }


async def _ratings() -> list[ctem_supplier_ratings.SupplierRating]:
    read = await ctem_supplier_ratings.read_securityscorecard("t", TRACKED, get_json=_get(_pages(), []))
    assert read.error == ""
    return read.ratings


def test_a_poor_grade_or_a_sharp_drop_is_a_finding() -> None:
    assert ctem_supplier_ratings.flag_reasons(64, None) == ["poor_grade"]
    assert ctem_supplier_ratings.flag_reasons(83, -9) == ["score_drop"]
    assert ctem_supplier_ratings.flag_reasons(60, -12) == ["poor_grade", "score_drop"]
    assert ctem_supplier_ratings.flag_reasons(78, -5) == []
    assert ctem_supplier_ratings.flag_reasons(None, None) == []


def test_a_company_matches_a_tracked_organization_by_name_then_domain() -> None:
    match = ctem_supplier_ratings.match_organization
    assert match({"name": "ACME payroll", "domain": "x.com"}, TRACKED).name == "Acme Payroll"  # type: ignore[union-attr]
    assert match({"name": "Globex Corporation", "domain": "globex.io"}, TRACKED).name == "Globex"  # type: ignore[union-attr]
    assert match({"name": "Hooli", "domain": "hooli.xyz"}, TRACKED) is None


async def test_read_reads_every_portfolio_and_keeps_the_flagged_tracked_companies() -> None:
    calls: list[str] = []
    read = await ctem_supplier_ratings.read_securityscorecard("t", TRACKED, get_json=_get(_pages(), calls))
    assert read.error == ""
    assert calls == ["/portfolios", "/portfolios/pf-vendors/companies", "/portfolios/pf-critical/companies"]
    by_domain = {r.domain: r for r in read.ratings}
    assert set(by_domain) == {"acmepayroll.com", "globex.io"}
    acme = by_domain["acmepayroll.com"]
    assert acme.organization == "Acme Payroll" and acme.reasons == ["poor_grade"]
    assert acme.portfolios == ["Vendors", "Critical suppliers"]
    assert by_domain["globex.io"].reasons == ["score_drop"] and by_domain["globex.io"].score_change_30d == -9


async def test_a_failed_or_cut_read_reads_as_an_error_never_as_no_rating(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = {"/portfolios": (None, "Error: 401 Unauthorized")}
    read = await ctem_supplier_ratings.read_securityscorecard("t", TRACKED, get_json=_get(failed, []))
    assert read.error == "Error: 401 Unauthorized" and read.ratings == []

    half = {**_pages(), "/portfolios/pf-critical/companies": (None, "Error: 503")}
    read = await ctem_supplier_ratings.read_securityscorecard("t", TRACKED, get_json=_get(half, []))
    assert read.error == "Error: 503" and read.ratings == []

    monkeypatch.setattr(ctem_supplier_ratings, "MAX_COMPANIES", 2)
    read = await ctem_supplier_ratings.read_securityscorecard("t", TRACKED, get_json=_get(_pages(), []))
    assert "cut at 2 companies" in read.error and read.ratings == []


async def test_a_rating_is_a_path_11_signal_on_the_tracked_organization() -> None:
    acme = next(r for r in await _ratings() if r.domain == "acmepayroll.com")
    fields = ctem_supplier_ratings.rating_signal_fields(acme.as_record(INTEGRATION))
    assert fields is not None
    assert fields["external_id"] == f"{INTEGRATION}:acmepayroll.com"
    assert (fields["ref"], fields["label"]) == ("Acme Payroll", "Acme Payroll")
    evidence = fields["evidence"]
    assert evidence["event"] == "securityscorecard_supplier_rating"
    assert (evidence["grade"], evidence["score"], evidence["reasons"]) == ("D", 64.0, ["poor_grade"])
    assert evidence["relationship"] == "provider" and evidence["organization_criticality"] == "high"
    assert evidence["assets"] == ["Acme Payroll", "acmepayroll.com"]
    assert "score_change_30d" not in evidence  # not given is no fact


def test_a_rating_without_its_organization_is_no_signal() -> None:
    assert ctem_supplier_ratings.rating_signal_fields({"external_id": "x:a.com", "domain": "a.com"}) is None


def test_the_securityscorecard_source_is_on_path_11_off_by_default() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["third_party_event"] if s.provider == "securityscorecard"]
    assert (source.kind, source.default_on) == ("sync", False)
    assert ("securityscorecard", "sync") in sources.sync_pairs({"securityscorecard": {"i-1"}})
    assert ctem_signals.provider_name("securityscorecard") == "SecurityScorecard"
    spec = ctem_supplier_ratings.SUPPLIER_RATING
    assert (spec.trigger_path, spec.lens, spec.subject_kind) == ("third_party_event", "world", "third_party")
    assert ctem_signals.subject_kind_error(spec.trigger_path, spec.subject_kind) is None


class _Db:
    def __init__(self) -> None:
        self.sync_session = object()

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def get(self, _model: Any, _id: Any) -> Any:
        return SimpleNamespace(user_id=None)

    async def commit(self) -> None:
        return None


def _db() -> AsyncSession:
    return cast(AsyncSession, _Db())


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _wire(monkeypatch: pytest.MonkeyPatch, recorded: list[Any], closed: list[str], excluded: dict[str, Any]) -> None:
    async def _record(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _stored(_db: Any, _org: Any, _groups: set[str], provider: str) -> set[str]:
        assert provider == "securityscorecard"
        return {f"{INTEGRATION}:recovered.com", f"{INTEGRATION}:acmepayroll.com"}

    async def _close(_db: Any, **kw: Any) -> int:
        closed.append(kw["external_id"])
        return 1

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return excluded

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(member_close, "close_signal_members", _close)
    monkeypatch.setattr(ctem_source_reopen, "reopen_listed", AsyncMock(return_value=0))
    monkeypatch.setattr(code_finding_events, "publish_after_commit", lambda _db, _p: None)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)


async def _records() -> dict[str, list[dict[str, Any]]]:
    return {INTEGRATION: [r.as_record(INTEGRATION) for r in await _ratings()]}


@pytest.mark.usefixtures("xtm_one")
async def test_record_findings_opens_one_signal_per_supplier_and_closes_a_recovered_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {})
    counts = await ctem_code_findings.record_findings(
        _db(), await _records(), organization_id=ORG, spec=ctem_supplier_ratings.SUPPLIER_RATING
    )
    assert counts == {"recorded": 2, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.lens, signal.subject_kind) == ("third_party_event", "world", "third_party")
    assert signal.source_provider == "securityscorecard"
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "securityscorecard:sync"
    assert closed == [f"{INTEGRATION}:recovered.com"]


@pytest.mark.usefixtures("xtm_one")
async def test_the_source_off_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {"third_party_event": {("securityscorecard", "sync")}})
    counts = await ctem_code_findings.record_findings(
        _db(), await _records(), organization_id=ORG, spec=ctem_supplier_ratings.SUPPLIER_RATING
    )
    assert counts == {"recorded": 0, "closed": 0} and recorded == [] and closed == []


def _sync_wiring(monkeypatch: pytest.MonkeyPatch, taken_off: dict[str, set[str]]) -> None:
    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"securityscorecard": {INTEGRATION}}

    async def _taken_off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return taken_off

    async def _tracked(_db: Any) -> dict[str, Any]:
        return dict(TRACKED)

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _taken_off)
    monkeypatch.setattr(ctem_supplier_ratings, "tracked_organizations", _tracked)


async def test_an_unread_account_records_nothing_and_counts_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import integration_tools

    recorded: list[Any] = []

    async def _token(*_a: Any, **_k: Any) -> str:
        return "t"

    async def _read(_token: str, _tracked: Any) -> ctem_supplier_ratings.RatingsRead:
        return ctem_supplier_ratings.RatingsRead(error="Error: 401 Unauthorized")

    async def _record(*_a: Any, **_k: Any) -> dict[str, int]:
        recorded.append(_k)
        return {"recorded": 0, "closed": 0}

    _sync_wiring(monkeypatch, {})
    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(ctem_supplier_ratings, "read_securityscorecard", _read)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    counts = await ctem_supplier_ratings.sync_securityscorecard(_db(), ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 1} and recorded == []


async def test_an_integration_taken_off_the_source_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _read(_token: str, _tracked: Any) -> Any:
        raise AssertionError("an excluded integration is never read")

    _sync_wiring(monkeypatch, {"securityscorecard:sync": {INTEGRATION}})
    monkeypatch.setattr(ctem_supplier_ratings, "read_securityscorecard", _read)
    counts = await ctem_supplier_ratings.sync_securityscorecard(_db(), ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 0}


async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await schedule.start(ctem_supplier_ratings.SCHEDULE) is False


async def test_the_pass_takes_no_slot_while_the_source_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    taken: list[int] = []

    async def _slot(_key: str, seconds: int) -> bool:
        taken.append(seconds)
        return True

    monkeypatch.setattr(schedule, "take_slot", _slot)
    off = {"third_party_event": {("securityscorecard", "sync")}}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    rated = ctem_supplier_ratings.SCHEDULE
    assert await schedule.start(rated) is False and taken == []
    assert await schedule.paths_on(rated.provider, rated.paths) == ()
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    assert await schedule.paths_on(rated.provider, rated.paths) == ("third_party_event",)


@pytest.mark.parametrize("field", ["included", "excluded"])
def test_the_securityscorecard_source_can_be_switched_on_and_off_on_its_path(field: str) -> None:
    from app.services.organization import profile as oc

    on = oc.parse_profile({"signal_sources": {field: {"third_party_event": ["securityscorecard:sync"]}}})
    assert getattr(on.signal_sources, field) == {"third_party_event": ["securityscorecard:sync"]}
    with pytest.raises(ValueError):
        oc.parse_profile({"signal_sources": {field: {"credential_leak": ["securityscorecard:sync"]}}})
