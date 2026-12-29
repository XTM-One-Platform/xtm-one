# SPDX-License-Identifier: Apache-2.0

"""#6860: the webhook events come from the listeners, and each GitHub alert list is read and reported on its own."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1 import integration_github_webhooks as webhooks
from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.code_findings import GITHUB_SECRETS, alert_scope, github_signal_fields
from app.integrations.providers.github.code_host import GITHUB_ALERT_LISTS, SECRET_SCANNING_PERMISSION
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ccf
from app.services.ctem.sources import code_findings_sync as sync
from app.services.inventory.connectors import code

SECRET_VALUE = "leaked-value-never-kept"
REPO = {"id": 4242, "name": "api", "full_name": "acme/api", "private": True, "owner": {"login": "acme"}}
SECRET_ALERT = {
    "number": 5,
    "secret_type": "aws_access_key_id",
    "secret_type_display_name": "AWS Access Key",
    "secret": SECRET_VALUE,
    "resolution_comment": SECRET_VALUE,
    "first_location_detected": {"path": SECRET_VALUE},
    "html_url": "https://github.com/acme/api/security/secret-scanning/5",
}
CODE_ALERT = {"number": 3, "rule": {"id": "py/sql-injection"}, "tool": {"name": "CodeQL"}}
CVE_ALERT = {
    "number": 7,
    "dependency": {"package": {"name": "jinja2", "ecosystem": "pip"}, "manifest_path": "requirements.txt"},
    "security_advisory": {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "cve_id": "CVE-2026-1111", "severity": "high"},
}
LISTS = {"dependabot": [CVE_ALERT], "code-scanning": [CODE_ALERT], "secret-scanning": [SECRET_ALERT]}


class _Client:
    """GitHub's repository and alert lists; an answer that is a status or an exception stands for a failure."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = {**LISTS, **answers}
        self.urls: list[str] = []

    async def get(self, url: str, headers: dict[str, str] | None = None) -> Any:
        self.urls.append(url)
        answer: Any = [REPO] if "/user/repos" in url else self.answers[url.split("/alerts")[0].rsplit("/", 1)[1]]
        if isinstance(answer, Exception):
            raise answer
        status, body = (answer, {}) if isinstance(answer, int) else (200, answer)
        return SimpleNamespace(status_code=status, headers={}, json=lambda: body)


def _read(**answers: Any) -> tuple[code.CodeFindingsRead, _Client]:
    client = _Client({key.replace("_", "-"): value for key, value in answers.items()})
    return asyncio.run(code.read_code_findings("github", "t", GITHUB_API, client=client)), client


def _kinds(read: code.CodeFindingsRead) -> list[str]:
    return sorted(f["kind"] for f in read.findings["acme/api"])


def test_every_event_a_github_listener_reads_is_in_the_webhook() -> None:
    read = {key.split(".", 1)[0] for row in listeners.LISTENERS if row.provider == "github" for key in row.event_keys}
    assert set(listeners.webhook_events("github")) == read
    assert "secret_scanning_alert" in read
    assert listeners.webhook_events("github", "credential_leak", "secret_scanning") == ["secret_scanning_alert"]
    # A provider whose webhook is not set event by event names none.
    assert {row.provider for row in listeners.LISTENERS if listeners.webhook_events(row.provider)} == {"github"}


def test_a_webhook_without_the_event_is_incomplete_on_that_source_alone() -> None:
    bound = sources.BoundSources({("github", "listener")})
    bound.integrations = {
        "github": [
            {
                "id": "i-1",
                "name": "GitHub",
                "last_delivery_at": "2026-12-27T09:00:00Z",
                "webhooks": [{"hook_id": 9, "target": "acme", "events": ["dependabot_alert", "code_scanning_alert"]}],
                "read_gaps": {"secret_scanning": [{"reason": "not_visible", "count": 1, "names": ["acme/api"]}]},
            }
        ]
    }

    def _integration(path: str, name: str) -> Any:
        row = next(s for s in sources.path_sources(path, bound) if s["provider"] == "github" and s["name"] == name)
        assert "secret_scanning_alert" in row["provider_webhook_events"]
        return row["integrations"][0]

    secret = _integration("credential_leak", "secret_scanning")
    assert secret["incomplete_webhooks"] == [{"hook_id": 9, "target": "acme", "missing": ["secret_scanning_alert"]}]
    assert [gap["reason"] for gap in secret["read_gaps"]] == ["not_visible"]
    dependabot = _integration("code_flaw", "")
    assert dependabot["incomplete_webhooks"] == [] and dependabot["read_gaps"] == []
    assert "webhooks" not in secret


def test_the_secret_values_are_asked_hidden_and_dropped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        read, client = _read()
    assert _kinds(read) == ["code_scanning", "dependabot", "secret_scanning"]
    assert all("hide_secret=true" in url for url in client.urls if "secret-scanning" in url)
    assert SECRET_VALUE not in json.dumps(read.findings) + caplog.text


@pytest.mark.parametrize("failure", [401, 403, 404, 500, RuntimeError("cut")])
def test_an_unread_secret_list_never_stops_the_others_nor_the_reverse(failure: Any) -> None:
    read, _ = _read(secret_scanning=failure)
    assert _kinds(read) == ["code_scanning", "dependabot"]
    assert read.scopes == {"acme/api": {"4242:dependabot", "4242:code_scanning"}}
    # Told on its own source, never as an error of the two others.
    assert set(read.secrets_unread) == {"acme/api"} and read.unread == {}
    findings, _covers = ccf.of_spec(read, GITHUB_SECRETS)
    assert findings == {}

    if failure != 404:  # a 404 on Dependabot says it is off
        other, _ = _read(dependabot=failure)
        assert "secret_scanning" in _kinds(other) and other.secrets_unread == {}
        assert set(other.unread) == {"acme/api"}


@pytest.mark.parametrize(
    ("failure", "reason"), [(401, "permission"), (403, "permission"), (404, "not_visible"), (500, "failed")]
)
def test_why_the_secrets_were_not_read_is_a_code_the_screen_words(failure: int, reason: str) -> None:
    assert _read(secret_scanning=failure)[0].secrets_unread == {"acme/api": reason}


def test_each_kind_has_its_builder_and_an_unknown_one_is_refused() -> None:
    kinds = {alerts.kind for alerts in GITHUB_ALERT_LISTS}
    assert {kind for spec in ccf.specs_of("github") for kind in spec.lists} == kinds
    ids = set()
    for finding in _read()[0].findings["acme/api"]:
        fields = github_signal_fields(finding)
        assert fields is not None
        assert alert_scope(fields["external_id"]) == f"4242:{finding['kind']}"
        ids.add(fields["external_id"])
    assert ids == {"4242:7", "4242:code:3", "4242:secret:5"}
    with pytest.raises(ValueError, match="unknown GitHub alert kind"):
        github_signal_fields({"kind": "other", "alert": CVE_ALERT, "repository": REPO})
    # An advisory the organization published is on no list: no read closes it.
    assert alert_scope("4242:GHSA-aaaa-bbbb-cccc") == ""


async def test_the_reader_says_the_secret_gap_apart_from_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    integration, runs = str(uuid.uuid4()), []

    async def _reader(*_a: Any) -> code.CodeFindingsRead:
        return code.CodeFindingsRead(
            findings={"acme/api": []},
            scopes={"acme/api": {"4242:dependabot", "4242:code_scanning"}},
            secrets_unread={"acme/api": "permission"},
        )

    async def _run(_db: Any, _iid: str, _provider: str, status: dict[str, Any]) -> None:
        runs.append(status)

    record = AsyncMock(return_value={"recorded": 0, "closed": 0})
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=integration, user_id=None)), commit=AsyncMock())
    monkeypatch.setitem(sync.READER, "read", _reader)
    monkeypatch.setattr(sources, "platform_connected_ids", AsyncMock(return_value={"github": {integration}}))
    monkeypatch.setattr(sources, "excluded_integrations", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.exposure_findings.intake_states", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.exposure_findings.last_runs", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.exposure_findings.record_run", _run)
    monkeypatch.setattr("app.services.integration_tools._get_token", AsyncMock(return_value="t"))
    monkeypatch.setattr(ccf, "record_findings", record)
    await sync.sync_provider(db, "github", uuid.uuid4())  # type: ignore[arg-type]
    assert "secret_scanning" not in str(runs[-1].get("error") or "")
    assert runs[-1]["gaps"]["secret_scanning"] == [
        {"reason": "permission", "count": 1, "names": ["acme/api"], "permission": SECRET_SCANNING_PERMISSION}
    ]


class _Hooks:
    """GitHub's hook: read with the events it sends, updated with a PATCH."""

    def __init__(self, status: int = 200, events: tuple[str, ...] = ("dependabot_alert", "push")) -> None:
        self.status, self.events, self.patched = status, list(events), []  # type: ignore[var-annotated]

    async def __aenter__(self) -> _Hooks:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    async def get(self, _url: str, headers: Any = None) -> Any:
        return SimpleNamespace(status_code=self.status, text="", headers={}, json=lambda: {"events": self.events})

    async def patch(self, url: str, json: Any = None, headers: Any = None) -> Any:
        self.patched.append((url, json))
        return SimpleNamespace(status_code=200, text="", headers={}, json=lambda: {})


def _wire(monkeypatch: pytest.MonkeyPatch, client: _Hooks, **hook: Any) -> Any:
    entry = {
        "hook_id": 9,
        "repo": "acme",
        "org": True,
        "events": ["dependabot_alert"],
        "target": "integration",
        "webhook_url": "https://one.example/hook",
        "created_at": "t",
        **hook,
    }
    extra = {"webhook_secret": "kept", "managed_webhooks": [entry]}
    integration = SimpleNamespace(
        id="int-1", name="GitHub", provider="github", access_token_enc="e", extra_config_enc=json.dumps(extra)
    )
    monkeypatch.setattr(webhooks, "get_user_group_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(webhooks, "get_user_integration", AsyncMock(return_value=integration))
    monkeypatch.setattr(webhooks, "_resolve_token", AsyncMock(return_value="t"))
    monkeypatch.setattr(webhooks, "decrypt_json", lambda value: json.loads(value))
    monkeypatch.setattr(webhooks, "encrypt_value", lambda value: value)
    monkeypatch.setattr(webhooks, "integration_egress_route", AsyncMock(return_value=None))
    monkeypatch.setattr(webhooks, "egress_client", lambda **_k: client)
    monkeypatch.setattr(webhooks, "log_audit", AsyncMock())
    return integration


async def _complete(is_admin: bool = True) -> Any:
    return await webhooks.complete_github_webhook_events(
        integration_id="int-1",
        hook_id=9,
        request=SimpleNamespace(),  # type: ignore[arg-type]
        user=SimpleNamespace(id="u", is_admin=is_admin),  # type: ignore[arg-type]
        db=SimpleNamespace(flush=AsyncMock(), commit=AsyncMock()),  # type: ignore[arg-type]
    )


async def test_an_update_adds_what_is_missing_and_keeps_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Hooks()
    integration = _wire(monkeypatch, client)
    answer = await _complete()
    ((url, body),) = client.patched
    assert url.endswith("/orgs/acme/hooks/9")
    # The events alone are sent: the URL, the secret and the state stay as they are on GitHub.
    assert set(body) == {"events"}
    assert body["events"][:2] == ["dependabot_alert", "push"]  # the one a person ticked on GitHub is kept
    assert set(body["events"]) == {"push", *listeners.webhook_events("github")}
    stored = json.loads(integration.extra_config_enc)
    assert stored["webhook_secret"] == "kept" and stored["managed_webhooks"][0]["events"] == body["events"]
    assert answer.webhook_url == "https://one.example/hook"


async def test_a_complete_webhook_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Hooks(events=("*",))
    _wire(monkeypatch, client)
    await _complete()
    assert client.patched == []


async def test_only_an_administrator_updates_and_only_a_managed_ctem_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Hooks()
    _wire(monkeypatch, client, target="assignment", assignment_id="a-1")
    for is_admin, status in ((False, 403), (True, 400)):
        with pytest.raises(HTTPException) as refused:
            await _complete(is_admin)
        assert refused.value.status_code == status
    assert client.patched == []


@pytest.mark.parametrize(("status", "answered"), [(404, 404), (403, 422), (401, 422), (500, 422)])
async def test_a_refusal_of_github_writes_nothing(monkeypatch: pytest.MonkeyPatch, status: int, answered: int) -> None:
    client = _Hooks(status=status)
    integration = _wire(monkeypatch, client)
    before = integration.extra_config_enc
    with pytest.raises(HTTPException) as refused:
        await _complete()
    assert refused.value.status_code == answered
    assert client.patched == [] and integration.extra_config_enc == before
