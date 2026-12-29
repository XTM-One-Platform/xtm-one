# SPDX-License-Identifier: Apache-2.0

"""Prisma Cloud open alerts as path 5 and path 3 signals (#3929): recorded alerts, the read, the sources, the sync."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.integrations.providers.prisma_cloud import signals as prisma
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import schedule

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000dd")
TOKEN = "https://api2.eu.prismacloud.io||access-key||secret-key"
ACCOUNT = "123456789012"
API = "https://api2.eu.prismacloud.io"


def _alert(
    alert_id: str = "P-1024",
    *,
    status: str = "open",
    policy_type: str = "network",
    account_id: str = ACCOUNT,
) -> dict[str, Any]:
    """An alert in the shape ``POST /v2/alert`` answers it, detailed (recorded fixture, values made up)."""
    return {
        "id": alert_id,
        "status": status,
        "firstSeen": 1764979200000,
        "lastSeen": 1765000000000,
        "policy": {
            "policyId": "b82f90ce-ed8b-4b49-970c-2268b0a6c2e5",
            "name": "AWS Security Group allows all traffic on SSH port (22)",
            "policyType": policy_type,
            "severity": "high",
        },
        "resource": {
            "id": "sg-0a1b2c3d",
            "name": "web-sg",
            "rrn": "rrn::securityGroup:eu-west-1:123456789012:sg-0a1b2c3d",
            "resourceType": "SECURITY_GROUP",
            "cloudType": "aws",
            "account": "prod",
            "accountId": account_id,
            "region": "AWS Ireland",
        },
    }


def test_an_open_network_alert_is_a_path_5_signal_on_the_resource() -> None:
    finding = prisma.alert_finding("new_exposure", _alert())
    assert finding is not None
    fields = prisma.alert_signal_fields(finding)
    assert fields is not None
    assert fields["external_id"] == f"new_exposure|{ACCOUNT}:P-1024"
    assert fields["ref"] == "web-sg"
    assert fields["label"] == "AWS Security Group allows all traffic on SSH port (22) on web-sg"
    evidence = fields["evidence"]
    assert evidence["event"] == "prisma_cloud_alert"
    assert evidence["severity"] == "high" and evidence["policy_type"] == "network"
    assert evidence["cloudPlatform"] == "aws" and evidence["subscriptionExternalId"] == ACCOUNT
    assert evidence["assets"] == ["sg-0a1b2c3d", "rrn::securityGroup:eu-west-1:123456789012:sg-0a1b2c3d", "web-sg"]


@pytest.mark.parametrize("status", ["resolved", "dismissed", "snoozed"])
def test_an_alert_not_open_is_not_recorded(status: str) -> None:
    assert prisma.alert_finding("new_exposure", _alert(status=status)) is None


def test_an_alert_without_its_id_or_on_an_unknown_path_is_not_recorded() -> None:
    assert prisma.alert_finding("new_exposure", {**_alert(), "id": ""}) is None
    assert prisma.alert_finding("credential_leak", _alert()) is None
    assert prisma.alert_signal_fields({"external_id": ""}) is None


def test_the_group_key_holds_no_key_separator() -> None:
    assert prisma.group_key("code_flaw", "sub:1") == "code_flaw|sub_1"
    assert prisma.group_key("code_flaw", "") == "code_flaw|unknown"


def test_the_specs_record_exposure_outside_and_configuration_inside_on_the_asset() -> None:
    exposure, config = prisma.SPECS["new_exposure"], prisma.SPECS["code_flaw"]
    assert (exposure.lens, exposure.subject_kind, exposure.source_kind) == ("outside", "asset", "sync")
    assert (config.lens, config.subject_kind, config.source_kind) == ("inside", "asset", "sync")
    for spec in (exposure, config):
        assert spec.provider == "prisma_cloud"
        assert ctem_signals.PATH_CATALOG[spec.trigger_path][1] == spec.lens


def test_a_workload_vulnerability_alert_is_a_path_1_signal_inside_on_the_resource() -> None:
    finding = prisma.alert_finding("new_vulnerability", _alert("P-7", policy_type="workload_vulnerability"))
    assert finding is not None
    fields = prisma.alert_signal_fields(finding)
    assert fields is not None and fields["external_id"] == f"new_vulnerability|{ACCOUNT}:P-7"
    spec = prisma.SPECS["new_vulnerability"]
    assert (spec.lens, spec.subject_kind, spec.source_kind) == ("inside", "asset", "sync")
    assert prisma.alert_query("workload_vulnerability")["filters"][1]["value"] == "workload_vulnerability"


def _secret(violation: str = "BC_GIT_2", *, repository: str = "acme/payments") -> dict[str, Any]:
    """A secret in the shape the Code Security periodic scan answers it (recorded fixture, values made up)."""
    return {
        "policy": "AWS Access Keys",
        "severity": "HIGH",
        "firstDetected": "2026-12-01T10:00:00Z",
        "labels": ["Valid"],
        "repository": repository,
        "resourceName": "config/settings.py",
        "resourceScanType": "Buildtime",
        "resourceUuid": "7f3c2a10-0000-4000-8000-000000000001",
        "violationId": violation,
    }


def test_an_open_secret_is_a_path_10_signal_on_its_repository_without_the_secret() -> None:
    finding = prisma.secret_finding(_secret())
    assert finding is not None
    fields = prisma.secret_signal_fields(finding)
    assert fields is not None
    assert fields["external_id"].startswith(f"{prisma.SECRETS_GROUP}:BC_GIT_2|acme/payments|")
    assert fields["ref"] == "acme/payments"
    assert fields["label"] == "AWS Access Keys in acme/payments"
    evidence = fields["evidence"]
    assert evidence["event"] == "prisma_cloud_secret" and evidence["assets"] == ["acme/payments"]
    assert evidence["file_path"] == "config/settings.py" and evidence["severity"] == "high"
    spec = prisma.SPECS["credential_leak"]
    assert (spec.lens, spec.subject_kind, spec.source_kind) == ("world", "code", "sync")
    assert ctem_signals.PATH_CATALOG[spec.trigger_path][1] == spec.lens


def test_a_secret_without_its_violation_or_not_in_error_is_not_recorded() -> None:
    assert prisma.secret_finding({**_secret(), "violationId": "", "policy": ""}) is None
    assert prisma.secret_finding({**_secret(), "checkStatus": "Suppressed"}) is None
    assert prisma.secret_signal_fields({"external_id": ""}) is None


def test_the_secrets_query_asks_the_open_secrets_of_the_periodic_scan() -> None:
    body = prisma.secrets_query(1000)
    assert body["filters"] == {"codeCategories": ["Secrets"], "checkStatus": "Error"}
    assert body["offset"] == 1000 and body["limit"] == prisma.PAGE_SIZE


def test_the_prisma_sources_are_off_by_default_and_bound_when_connected() -> None:
    excluded = sources.parse_excluded(None)
    assert prisma.PATHS == ("new_exposure", "code_flaw", "new_vulnerability", "credential_leak")
    for path in prisma.PATHS:
        (source,) = [s for s in source_paths.PATH_SOURCES[path] if s.provider == "prisma_cloud"]
        assert source.kind == "sync" and source.default_on is False
        assert sources.is_excluded(excluded, path, "prisma_cloud", "sync")
    assert ("prisma_cloud", "sync") in sources.sync_pairs({"prisma_cloud": {"i-1"}})
    assert ctem_signals.provider_name("prisma_cloud") == "Prisma Cloud"


def test_the_query_asks_the_open_alerts_of_one_policy_type_of_every_age() -> None:
    body = prisma.alert_query("config", "tok")
    assert body["timeRange"] == {"type": "to_now", "value": "EPOCH"}
    assert {"name": "alert.status", "operator": "=", "value": "open"} in body["filters"]
    assert {"name": "policy.type", "operator": "=", "value": "config"} in body["filters"]
    assert body["pageToken"] == "tok" and "pageToken" not in prisma.alert_query("config")


def _response(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body, request=httpx.Request("POST", API))


class _Client:
    """Answers the cloud accounts and alerts reads by URL, in order per URL."""

    def __init__(self, answers: dict[str, list[httpx.Response]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert kwargs["headers"]["x-redlock-auth"] == "jwt"
        self.calls.append((url, kwargs.get("json")))
        return self.answers[url].pop(0)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)


@pytest.fixture
def _login(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.prisma_cloud import client

    async def _token(api: str, key: str, secret: str) -> tuple[str, str]:
        assert (api, key, secret) == (API, "access-key", "secret-key")
        return "jwt", ""

    monkeypatch.setattr(client, "request_prisma_token", _token)


@pytest.mark.usefixtures("_login")
async def test_the_read_pages_the_open_alerts_and_keeps_a_clean_account_to_close() -> None:
    client = _Client(
        {
            f"{API}/cloud/name": [_response([{"id": ACCOUNT, "name": "prod"}, {"id": "999", "name": "dev"}])],
            f"{API}/v2/alert": [
                _response({"items": [_alert()], "nextPageToken": "p2"}),
                _response({"items": [_alert("P-2", status="resolved")]}),
            ],
        }
    )
    read = await prisma.read_alerts(TOKEN, ("new_exposure",), client=client)
    assert read.errors == []
    groups = read.findings["new_exposure"]
    assert [f["alert_id"] for f in groups[f"new_exposure|{ACCOUNT}"]] == ["P-1024"]
    assert groups["new_exposure|999"] == []
    bodies = [body for url, body in client.calls if url.endswith("/v2/alert")]
    assert bodies[0]["filters"][1]["value"] == "network" and bodies[1]["pageToken"] == "p2"


@pytest.mark.usefixtures("_login")
async def test_the_read_pages_the_open_secrets_into_one_group_read_whole() -> None:
    client = _Client(
        {
            f"{API}/cloud/name": [_response([{"id": ACCOUNT}])],
            f"{API}/code/api/v2/code-issues/branch_scan": [
                _response({"data": [_secret()], "hasNext": True}),
                _response({"data": [_secret("BC_GIT_6", repository="acme/web")], "hasNext": False}),
            ],
        }
    )
    read = await prisma.read_alerts(TOKEN, ("credential_leak",), client=client)
    assert read.errors == []
    group = read.findings["credential_leak"][prisma.SECRETS_GROUP]
    assert [f["violation_id"] for f in group] == ["BC_GIT_2", "BC_GIT_6"]
    offsets = [body["offset"] for url, body in client.calls if url.endswith("/branch_scan")]
    assert offsets == [0, prisma.PAGE_SIZE]


@pytest.mark.usefixtures("_login")
async def test_a_failed_secrets_read_keeps_nothing_for_the_path() -> None:
    failed = httpx.Response(403, json={}, request=httpx.Request("POST", API))
    client = _Client(
        {
            f"{API}/cloud/name": [_response([{"id": ACCOUNT}])],
            f"{API}/code/api/v2/code-issues/branch_scan": [failed],
        }
    )
    read = await prisma.read_alerts(TOKEN, ("credential_leak",), client=client)
    assert read.errors and "credential_leak" not in read.findings


@pytest.mark.usefixtures("_login")
async def test_a_read_cut_at_the_page_cap_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prisma, "MAX_PAGES", 1)
    client = _Client(
        {
            f"{API}/cloud/name": [_response([{"id": ACCOUNT}])],
            f"{API}/v2/alert": [_response({"items": [_alert(policy_type="config")], "nextPageToken": "p2"})],
        }
    )
    read = await prisma.read_alerts(TOKEN, ("code_flaw",), client=client)
    assert read.findings == {}
    assert read.errors == ["Prisma Cloud: config alerts cut at 1 pages"]


async def test_a_read_without_its_access_key_answers_an_error() -> None:
    read = await prisma.read_alerts("https://api.prismacloud.io||", ("code_flaw",), client=_Client({}))
    assert read.errors and read.findings == {}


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
        return {"prisma_cloud": {first, second}}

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


async def test_the_sync_records_each_path_read_and_skips_an_integration_taken_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _connected(monkeypatch, {"prisma_cloud:sync": {"22222222-2222-4222-8222-222222222222"}})

    async def _reader(_token: str, paths: tuple[str, ...]) -> prisma.PrismaRead:
        assert paths == ("new_exposure", "code_flaw")
        exposure = prisma.alert_finding("new_exposure", _alert())
        config = prisma.alert_finding("code_flaw", _alert("P-9", policy_type="config"))
        return prisma.PrismaRead(
            findings={
                "new_exposure": {f"new_exposure|{ACCOUNT}": [exposure] if exposure else []},
                "code_flaw": {f"code_flaw|{ACCOUNT}": [config] if config else []},
            }
        )

    db = _SyncDb()
    counts = await prisma.sync(db, ORG, ("new_exposure", "code_flaw"), reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 2, "closed": 0, "failed": 0}
    assert [c["spec"] for c in calls] == [prisma.SPECS["new_exposure"], prisma.SPECS["code_flaw"]]
    assert db.commits == 2


async def test_each_integration_reads_its_secrets_in_its_own_group(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.sources.code_findings import gone_ids

    calls = _connected(monkeypatch, {})

    async def _reader(_token: str, _paths: tuple[str, ...]) -> prisma.PrismaRead:
        secret = prisma.secret_finding(_secret())
        return prisma.PrismaRead(findings={"credential_leak": {prisma.SECRETS_GROUP: [secret] if secret else []}})

    await prisma.sync(_SyncDb(), ORG, ("credential_leak",), reader=_reader)  # type: ignore[arg-type]
    first, second = ("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
    groups = [next(iter(c["findings"])) for c in calls]
    assert groups == [prisma.secrets_group(first), prisma.secrets_group(second)]
    ids = [c["findings"][g][0]["external_id"] for c, g in zip(calls, groups, strict=True)]
    assert ids[0] != ids[1] and all(i.startswith(f"{g}:BC_GIT_2|") for i, g in zip(ids, groups, strict=True))
    # The second integration's clean scan never closes the first one's secret.
    assert gone_ids({ids[0]}, set(), {groups[1]}) == set()
    assert gone_ids({ids[0]}, set(), {groups[0]}) == {ids[0]}


async def test_a_failed_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _connected(monkeypatch, {})

    async def _reader(_token: str, _paths: tuple[str, ...]) -> prisma.PrismaRead:
        return prisma.PrismaRead(errors=["Prisma Cloud: login failed (HTTP 401)"])

    counts = await prisma.sync(_SyncDb(), ORG, ("code_flaw",), reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 0, "closed": 0, "failed": 2}
    assert calls == []


async def test_the_pass_starts_nothing_while_both_sources_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False), raising=False)

    async def _never(_key: str, _seconds: int) -> bool:
        raise AssertionError("no slot is taken while the sources are off")

    off = {path: {(prisma.PROVIDER, prisma.SOURCE_KIND)} for path in prisma.PATHS}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    monkeypatch.setattr(schedule, "take_slot", _never)
    assert await schedule.start(prisma.SCHEDULE) is False
