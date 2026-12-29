# SPDX-License-Identifier: Apache-2.0

"""Okta identities at risk as path 10 signals (#3929): recorded System Log events, the read, the source, the sync."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.integrations.providers.okta import signals as risk
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import schedule

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
TOKEN = "https://acme.okta.com||00token"
NOW = datetime(2026, 12, 6, 4, 0, tzinfo=UTC)


def _event(
    user_id: str = "00u1",
    login: str = "ada@acme.example",
    event_type: str = "user.risk.change",
    published: str = "2026-12-06T03:00:00.000Z",
    risk_text: str = "{previousLevel=LOW, level=HIGH, detectionName=Suspicious IP, reasons=Anomalous location}",
) -> dict[str, Any]:
    """A System Log event in the shape Okta answers it (recorded fixture, values made up)."""
    return {
        "uuid": f"evt-{user_id}-{published}",
        "published": published,
        "eventType": event_type,
        "severity": "WARN",
        "actor": {"id": "0oa-system", "type": "PublicClientApp", "alternateId": "system"},
        "client": {"ipAddress": "203.0.113.9", "geographicalContext": {"city": "Lyon", "country": "France"}},
        "outcome": {"result": "SUCCESS"},
        "target": [{"id": user_id, "type": "User", "alternateId": login, "displayName": "Ada Lovelace"}],
        "debugContext": {"debugData": {"risk": risk_text, "password": "never-kept"}},
    }


def test_a_risk_event_is_a_path_10_signal_on_the_login_with_no_secret() -> None:
    (finding,) = risk.risk_findings([_event()])["00u1"]
    fields = risk.risk_signal_fields(finding)
    assert fields is not None
    assert fields["external_id"] == "00u1:risk"
    assert fields["ref"] == "ada@acme.example"
    assert fields["label"] == "ada@acme.example at high risk in Okta"
    evidence = fields["evidence"]
    assert evidence["event"] == "okta_identity_risk"
    assert evidence["risk_level"] == "HIGH"
    assert evidence["detections"] == ["Suspicious IP"]
    assert evidence["assets"] == ["ada@acme.example", "00u1"]
    assert evidence["client_ip"] == "203.0.113.9" and evidence["country"] == "France"
    assert "never-kept" not in repr(evidence)
    assert "account_enabled" not in evidence and "account_disabled" not in evidence


def test_the_newest_event_per_user_wins_and_a_low_level_closes() -> None:
    found = risk.risk_findings(
        [
            _event(published="2026-12-06T01:00:00.000Z"),
            _event(published="2026-12-06T02:00:00.000Z", risk_text="{previousLevel=HIGH, level=LOW}"),
            _event(user_id="00u2", login="bob@acme.example"),
        ]
    )
    assert found["00u1"] == []
    assert [f["login"] for f in found["00u2"]] == ["bob@acme.example"]


def test_an_event_without_a_level_takes_the_level_of_its_type() -> None:
    reported = _event(event_type="user.account.report_suspicious_activity_by_enduser", risk_text="")
    roaming = _event(user_id="00u3", event_type="security.session.detect_client_roaming", risk_text="")
    assert risk.risk_level(reported) == "HIGH"
    assert risk.risk_level(roaming) == "MEDIUM"


def test_the_actor_is_the_user_when_no_target_names_one() -> None:
    event = _event()
    event["target"] = []
    event["actor"] = {"id": "00u9", "type": "User", "alternateId": "eve@acme.example"}
    assert list(risk.risk_findings([event])) == ["00u9"]


def test_an_event_with_no_user_or_no_login_is_not_recorded() -> None:
    event = _event()
    event["target"] = []
    assert risk.risk_findings([event]) == {}
    assert risk.risk_signal_fields({"external_id": "00u1:risk", "login": ""}) is None


def test_the_spec_records_on_path_10_lens_world_subject_identity() -> None:
    spec = risk.OKTA_RISK
    assert (spec.provider, spec.trigger_path, spec.lens, spec.subject_kind, spec.source_kind) == (
        "okta",
        "credential_leak",
        "world",
        "identity",
        "sync",
    )
    assert ctem_signals.PATH_CATALOG[spec.trigger_path][1] == spec.lens


def test_the_okta_source_is_on_path_10_off_by_default_and_bound_when_connected() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["credential_leak"] if s.provider == "okta"]
    assert source.kind == "sync" and source.default_on is False
    assert ("okta", "sync") in sources.sync_pairs({"okta": {"i-1"}})
    assert ctem_signals.provider_name("okta") == "Okta"
    assert sources.is_excluded(sources.parse_excluded(None), "credential_leak", "okta", "sync")


def _response(body: Any, link: str = "") -> httpx.Response:
    headers = {"link": link} if link else {}
    return httpx.Response(200, json=body, headers=headers, request=httpx.Request("GET", "https://acme.okta.com"))


class _Client:
    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.params: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert url == "https://acme.okta.com/api/v1/logs"
        assert kwargs["headers"]["Authorization"] == "SSWS 00token"
        self.params.append(dict(kwargs.get("params") or {}))
        return self.answers.pop(0)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)


async def test_the_read_asks_the_risk_event_types_since_the_lookback() -> None:
    client = _Client(_response([_event()], link='<https://acme.okta.com/api/v1/logs?after=c1>; rel="next"'))
    read = await risk.read_risk_events(TOKEN, client=client, now=NOW)
    assert read.error == ""
    assert list(read.findings) == ["00u1"]
    (params,) = client.params
    assert params["since"] == "2026-12-05T04:00:00.000Z"
    assert 'eventType eq "user.risk.change"' in params["filter"]
    assert params["sortOrder"] == "ASCENDING"


async def test_a_full_page_reads_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(risk, "PAGE_SIZE", 1)
    link = '<https://acme.okta.com/api/v1/logs?after=c1>; rel="next"'
    client = _Client(_response([_event()], link=link), _response([]))
    read = await risk.read_risk_events(TOKEN, client=client, now=NOW)
    assert read.error == "" and len(client.params) == 2
    assert client.params[1]["after"] == "c1"


async def test_a_read_cut_at_the_page_cap_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(risk, "PAGE_SIZE", 1)
    monkeypatch.setattr(risk, "MAX_PAGES", 2)
    link = '<https://acme.okta.com/api/v1/logs?after=c1>; rel="next"'
    client = _Client(_response([_event()], link=link), _response([_event()], link=link))
    read = await risk.read_risk_events(TOKEN, client=client, now=NOW)
    assert read.error == "Okta: risk events cut at 2 pages" and read.findings == {}


async def test_a_read_without_its_token_answers_an_error() -> None:
    read = await risk.read_risk_events("https://acme.okta.com||", client=_Client())
    assert read.error and read.findings == {}


class _SyncDb:
    def __init__(self) -> None:
        self.commits = 0

    async def get(self, _model: Any, key: uuid.UUID) -> Any:
        return SimpleNamespace(id=key, user_id=None)

    async def commit(self) -> None:
        self.commits += 1


def _connected(monkeypatch: pytest.MonkeyPatch, taken_off: dict[str, set[str]]) -> list[dict[str, Any]]:
    from app.services import integration_tools
    from app.services.ctem.sources import code_findings as ctem_code_findings

    calls: list[dict[str, Any]] = []
    first, second = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"

    async def _ids(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"okta": {first, second}}

    async def _off(_db: Any, _org: Any) -> dict[str, set[str]]:
        return taken_off

    async def _token(*_args: Any, **_kwargs: Any) -> str:
        return TOKEN

    async def _record(_db: Any, findings: Any, *, organization_id: Any, spec: Any) -> dict[str, int]:
        calls.append({"findings": findings, "spec": spec, "organization_id": organization_id})
        return {"recorded": sum(len(v) for v in findings.values()), "closed": 0}

    monkeypatch.setattr(sources, "platform_connected_ids", _ids)
    monkeypatch.setattr(sources, "excluded_integrations", _off)
    monkeypatch.setattr(integration_tools, "_get_token", _token)
    monkeypatch.setattr(ctem_code_findings, "record_findings", _record)
    return calls


async def test_the_sync_records_each_integration_read_and_skips_one_taken_off(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _connected(monkeypatch, {"okta:sync": {"22222222-2222-4222-8222-222222222222"}})

    async def _reader(_token: str) -> risk.RiskRead:
        return risk.RiskRead(findings=risk.risk_findings([_event()]))

    db = _SyncDb()
    counts = await risk.sync(db, ORG, reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 1, "closed": 0, "failed": 0}
    (call,) = calls
    assert call["spec"] is risk.OKTA_RISK and call["organization_id"] == ORG
    assert db.commits == 1


async def test_a_failed_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _connected(monkeypatch, {})

    async def _reader(_token: str) -> risk.RiskRead:
        return risk.RiskRead(error="Okta: HTTP 403")

    counts = await risk.sync(_SyncDb(), ORG, reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 0, "closed": 0, "failed": 2}
    assert calls == []


async def test_the_pass_starts_nothing_while_the_source_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False), raising=False)

    async def _never(_key: str, _seconds: int) -> bool:
        raise AssertionError("no slot is taken while the source is off")

    off = {risk.TRIGGER_PATH: {(risk.PROVIDER, risk.SOURCE_KIND)}}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    monkeypatch.setattr(schedule, "take_slot", _never)
    assert await schedule.start(risk.SCHEDULE) is False
