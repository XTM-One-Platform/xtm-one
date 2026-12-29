# SPDX-License-Identifier: Apache-2.0

"""Entra ID Protection risky accounts as path 10 CTEM signals (#3927, slice 3).

Recorded fixtures only (the Microsoft Graph ``/identityProtection/riskyUsers`` and ``/riskDetections``
answer shapes): no live tenant.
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
from app.integrations.providers.entra import signals as ctem_identity_risk
from app.services.ctem.cases import code_finding_events, member_close, signal_admission, signal_record
from app.services.ctem.cases import source_reopen as ctem_source_reopen
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import schedule

ORG = uuid.uuid4()
INTEGRATION = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c"

RISKY_USERS = {
    "value": [
        {
            "id": "u-high",
            "userPrincipalName": "Alice.Martin@corp.acme.io",
            "userDisplayName": "Alice Martin",
            "riskLevel": "high",
            "riskState": "atRisk",
            "riskDetail": "none",
            "riskLastUpdatedDateTime": "2026-12-05T08:00:00Z",
        },
        {
            "id": "u-compromised",
            "userPrincipalName": "bob@corp.acme.io",
            "userDisplayName": "Bob",
            "riskLevel": "medium",
            "riskState": "confirmedCompromised",
            "riskDetail": "adminConfirmedUserCompromised",
        },
        {
            "id": "u-medium",
            "userPrincipalName": "carol@corp.acme.io",
            "riskLevel": "medium",
            "riskState": "atRisk",
        },
        {
            "id": "u-leak",
            "userPrincipalName": "dave@corp.acme.io",
            "riskLevel": "low",
            "riskState": "atRisk",
        },
        {
            "id": "u-dismissed",
            "userPrincipalName": "erin@corp.acme.io",
            "riskLevel": "high",
            "riskState": "dismissed",
        },
    ],
    "@odata.nextLink": "https://graph.microsoft.com/v1.0/identityProtection/riskyUsers?$skiptoken=page2",
}
RISKY_USERS_PAGE_2: dict[str, list[Any]] = {"value": []}
DETECTIONS = {
    "value": [
        {
            "id": "d-1",
            "userId": "u-leak",
            "userPrincipalName": "dave@corp.acme.io",
            "riskEventType": "leakedCredentials",
            "riskState": "atRisk",
        },
        {
            "id": "d-2",
            "userId": "u-orphan",
            "userPrincipalName": "Frank@corp.acme.io",
            "userDisplayName": "Frank",
            "riskEventType": "leakedCredentials",
            "riskState": "atRisk",
        },
        {
            "id": "d-3",
            "userId": "u-old",
            "userPrincipalName": "gina@corp.acme.io",
            "riskEventType": "leakedCredentials",
            "riskState": "remediated",
        },
    ]
}


def _accounts() -> list[ctem_identity_risk.RiskyAccount]:
    return ctem_identity_risk.risky_accounts(RISKY_USERS["value"], DETECTIONS["value"])  # type: ignore[arg-type]


def test_high_risk_compromised_and_leaked_accounts_are_findings_medium_and_dismissed_are_not() -> None:
    by_id = {a.user_id: a for a in _accounts()}
    assert set(by_id) == {"u-high", "u-compromised", "u-leak", "u-orphan"}
    assert by_id["u-high"].upn == "alice.martin@corp.acme.io"
    assert by_id["u-leak"].leaked and by_id["u-leak"].detections == ["leakedCredentials"]
    assert by_id["u-orphan"].upn == "frank@corp.acme.io" and by_id["u-orphan"].leaked
    assert not by_id["u-compromised"].leaked


def test_an_account_is_a_path_10_signal_on_its_login_with_no_credential() -> None:
    account = next(a for a in _accounts() if a.user_id == "u-high")
    fields = ctem_identity_risk.identity_signal_fields(account.as_record(INTEGRATION))
    assert fields is not None
    assert fields["external_id"] == f"{INTEGRATION}:u-high"
    assert (fields["ref"], fields["label"]) == ("alice.martin@corp.acme.io", "alice.martin@corp.acme.io")
    evidence = fields["evidence"]
    assert evidence["event"] == "entra_risky_user" and evidence["risk_level"] == "high"
    assert "risk_detail" not in evidence  # "none" is no fact
    assert evidence["assets"] == ["alice.martin@corp.acme.io", "u-high"]
    assert evidence["leaked_credentials"] is False
    assert not set(evidence) & ctem_signals.SECRET_KEYS


def test_an_account_without_a_login_is_no_signal() -> None:
    assert ctem_identity_risk.identity_signal_fields({"external_id": "x:u", "upn": ""}) is None


def test_the_entra_sync_source_is_on_path_10_off_by_default() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["credential_leak"] if s.provider == "entra"]
    assert (source.kind, source.default_on) == ("sync", False)
    assert ("entra", "sync") in sources.sync_pairs({"entra": {"i-1"}})
    assert ctem_signals.provider_name("entra") == "Microsoft Entra ID"
    spec = ctem_identity_risk.ENTRA_RISK
    assert (spec.trigger_path, spec.lens, spec.subject_kind) == ("credential_leak", "inside", "identity")
    assert ctem_signals.subject_kind_error(spec.trigger_path, spec.subject_kind) is None


def _graph(pages: dict[str, list[Any]], calls: list[tuple[str, dict[str, Any]]]) -> Any:
    async def _get_json(path: str, _action: str, *, params: dict[str, Any] | None = None) -> Any:
        calls.append((path, dict(params or {})))
        for prefix, answers in pages.items():
            if prefix in path:
                return answers.pop(0)
        raise AssertionError(f"unexpected read {path}")

    return _get_json


async def test_read_entra_reads_every_page_of_both_collections() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    get_json = _graph(
        {
            "riskyUsers": [(RISKY_USERS, None), (RISKY_USERS_PAGE_2, None)],
            "riskDetections": [(DETECTIONS, None)],
        },
        calls,
    )
    read = await ctem_identity_risk.read_entra("t||c||s", get_json=get_json)
    assert read.error == ""
    assert {a.user_id for a in read.accounts} == {"u-high", "u-compromised", "u-leak", "u-orphan"}
    assert calls[1][0].endswith("$skiptoken=page2") and calls[1][1] == {}
    assert "leakedCredentials" in calls[2][1]["$filter"]


async def test_a_failed_or_cut_read_reads_as_an_error_never_as_no_account(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = _graph({"riskyUsers": [(None, "Error: 403 Forbidden")]}, [])
    read = await ctem_identity_risk.read_entra("t||c||s", get_json=failed)
    assert read.error == "Error: 403 Forbidden" and read.accounts == []

    outside = {"value": [], "@odata.nextLink": "https://evil.example/next"}
    read = await ctem_identity_risk.read_entra("t||c||s", get_json=_graph({"riskyUsers": [(outside, None)]}, []))
    assert "outside Microsoft Graph" in read.error and read.accounts == []

    monkeypatch.setattr(ctem_identity_risk, "MAX_PAGES", 1)
    read = await ctem_identity_risk.read_entra("t||c||s", get_json=_graph({"riskyUsers": [(RISKY_USERS, None)]}, []))
    assert "cut at 1 pages" in read.error and read.accounts == []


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
        assert provider == "entra"
        return {f"{INTEGRATION}:u-remediated", f"{INTEGRATION}:u-high"}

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


def _records() -> dict[str, list[dict[str, Any]]]:
    return {INTEGRATION: [a.as_record(INTEGRATION) for a in _accounts()]}


@pytest.mark.usefixtures("xtm_one")
async def test_record_findings_opens_one_signal_per_account_and_closes_a_remediated_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {})
    counts = await ctem_code_findings.record_findings(
        _db(), _records(), organization_id=ORG, spec=ctem_identity_risk.ENTRA_RISK
    )
    assert counts == {"recorded": 4, "closed": 1}
    signal = recorded[0]["signal"]
    assert (signal.trigger_path, signal.lens, signal.subject_kind) == ("credential_leak", "inside", "identity")
    assert signal.source_provider == "entra"
    assert signal.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] == "entra:sync"
    assert closed == [f"{INTEGRATION}:u-remediated"]


@pytest.mark.usefixtures("xtm_one")
async def test_the_source_off_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []
    closed: list[str] = []
    _wire(monkeypatch, recorded, closed, {"credential_leak": {("entra", "sync")}})
    counts = await ctem_code_findings.record_findings(
        _db(), _records(), organization_id=ORG, spec=ctem_identity_risk.ENTRA_RISK
    )
    assert counts == {"recorded": 0, "closed": 0} and recorded == [] and closed == []


async def test_an_unread_tenant_records_nothing_and_counts_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import integration_tools

    recorded: list[Any] = []

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"entra": {INTEGRATION}}

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _token(*_a: Any, **_k: Any) -> str:
        return "t||c||s"

    async def _read(_token: str) -> ctem_identity_risk.IdentityRead:
        return ctem_identity_risk.IdentityRead(error="Error: 403 Forbidden")

    async def _record(*_a: Any, **_k: Any) -> dict[str, int]:
        recorded.append(_k)
        return {"recorded": 0, "closed": 0}

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(ctem_identity_risk, "read_entra", _read)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    counts = await ctem_identity_risk.sync_entra(_db(), ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 1} and recorded == []


async def test_an_integration_taken_off_the_source_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"entra": {INTEGRATION}}

    async def _taken_off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {"entra:sync": {INTEGRATION}}

    async def _read(_token: str) -> Any:
        raise AssertionError("an excluded integration is never read")

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _taken_off)
    monkeypatch.setattr(ctem_identity_risk, "read_entra", _read)
    counts = await ctem_identity_risk.sync_entra(_db(), ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 0}


async def test_the_pass_never_runs_on_copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await schedule.start(ctem_identity_risk.SCHEDULE) is False


async def test_the_pass_takes_no_slot_while_the_source_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    taken: list[int] = []

    async def _slot(_key: str, seconds: int) -> bool:
        taken.append(seconds)
        return True

    monkeypatch.setattr(schedule, "take_slot", _slot)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {"credential_leak": {("entra", "sync")}}))
    assert await schedule.start(ctem_identity_risk.SCHEDULE) is False and taken == []
    assert await schedule.paths_on("entra", ctem_identity_risk.SCHEDULE.paths) == ()
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    assert await schedule.paths_on("entra", ctem_identity_risk.SCHEDULE.paths) == ("credential_leak",)


@pytest.mark.parametrize("field", ["included", "excluded"])
def test_the_entra_source_can_be_switched_on_and_off_on_its_path(field: str) -> None:
    # UX r1 B1 on #4009: ``entra:sync`` was refused with a 422 (the key pattern knew listener, pass and
    # pir_playbook only), so the off-by-default source could never be switched on.
    from app.services.organization import profile as oc

    on = oc.parse_profile({"signal_sources": {field: {"credential_leak": ["entra:sync"]}}})
    assert getattr(on.signal_sources, field) == {"credential_leak": ["entra:sync"]}
    off = oc.parse_profile({"signal_sources": {field: {"credential_leak": []}}})
    assert getattr(off.signal_sources, field).get("credential_leak", []) == []
    with pytest.raises(ValueError):
        oc.parse_profile({"signal_sources": {field: {"credential_leak": ["entra:bogus"]}}})
