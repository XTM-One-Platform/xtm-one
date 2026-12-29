# SPDX-License-Identifier: Apache-2.0

"""Snyk open issues as path 3 signals (#3929): recorded REST issues, the read, the source, the sync."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.integrations.providers.snyk import signals as snyk
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import source_paths
from app.services.ctem.sources import schedule

ORG = uuid.UUID("00000000-0000-0000-0000-0000000000cc")
TOKEN = "||snyk-token"
SNYK_ORG = "a3952187-0d8e-45d8-9aa2-036642857b5b"
PROJECT = "a3952187-0d8e-45d8-9aa2-036642857b5c"
PROJECTS = {PROJECT: {"name": "acme/web:package.json", "repository": "acme/web"}}


def _issue(
    issue_id: str = "73832c6c-19ff-4a92-850c-2e1ff2800c16",
    *,
    status: str = "open",
    ignored: bool = False,
    issue_type: str = "package_vulnerability",
) -> dict[str, Any]:
    """A REST issue in the shape Snyk answers it (recorded fixture of the API reference, values made up)."""
    return {
        "id": issue_id,
        "type": "issue",
        "attributes": {
            "title": "Prototype Pollution",
            "type": issue_type,
            "status": status,
            "ignored": ignored,
            "effective_severity_level": "high",
            "problems": [
                {"id": "SNYK-JS-LODASH-567746", "source": "snyk"},
                {"id": "CVE-2020-8203", "source": "CVE"},
                {"id": "CWE-1321", "source": "CWE"},
            ],
            "coordinates": [
                {
                    "is_upgradeable": True,
                    "remedies": [
                        {"type": "indeterminate", "details": {"upgrade_package": "4.17.19,5.0.0"}},
                        {"type": "indeterminate", "meta": {"data": {"fixed_in": ["4.17.20"]}}},
                    ],
                    "representations": [{"dependency": {"package_name": "lodash", "package_version": "4.17.15"}}],
                }
            ],
        },
        "relationships": {"scan_item": {"data": {"id": PROJECT, "type": "project"}}},
    }


def test_an_open_issue_is_a_path_3_signal_on_the_package_with_its_fix() -> None:
    finding = snyk.issue_finding(SNYK_ORG, _issue(), PROJECTS)
    assert finding is not None
    fields = snyk.issue_signal_fields(finding)
    assert fields is not None
    assert fields["external_id"] == f"{SNYK_ORG}:73832c6c-19ff-4a92-850c-2e1ff2800c16"
    assert fields["ref"] == "lodash"
    assert fields["label"] == "lodash in acme/web"
    evidence = fields["evidence"]
    assert evidence["event"] == "snyk_issue"
    assert evidence["affected_package"] == "lodash"
    assert evidence["installed_version"] == "4.17.15"
    assert evidence["fixed_version"] == "4.17.19"
    assert evidence["cve_id"] == "CVE-2020-8203" and evidence["cwes"] == ["CWE-1321"]
    assert evidence["snyk_id"] == "SNYK-JS-LODASH-567746"
    assert evidence["severity"] == "high" and evidence["repository"] == "acme/web"
    assert evidence["assets"] == ["acme/web", "acme/web:package.json", PROJECT]


def test_a_code_issue_without_a_package_is_named_by_its_title() -> None:
    issue = _issue(issue_type="code")
    issue["attributes"]["coordinates"] = []
    issue["attributes"]["title"] = "SQL Injection"
    fields = snyk.issue_signal_fields(snyk.issue_finding(SNYK_ORG, issue, PROJECTS) or {})
    assert fields is not None
    assert fields["ref"] == "SQL Injection" and fields["label"] == "SQL Injection in acme/web"
    assert "fixed_version" not in fields["evidence"]


@pytest.mark.parametrize("kwargs", [{"status": "resolved"}, {"ignored": True}])
def test_an_ignored_or_resolved_issue_is_not_recorded(kwargs: dict[str, Any]) -> None:
    assert snyk.issue_finding(SNYK_ORG, _issue(**kwargs), PROJECTS) is None


def test_an_issue_without_its_id_is_not_recorded() -> None:
    assert snyk.issue_finding(SNYK_ORG, {**_issue(), "id": ""}, PROJECTS) is None
    assert snyk.issue_signal_fields({"external_id": ""}) is None


def test_the_project_names_the_repository_before_the_colon() -> None:
    rows = [{"id": "p1", "attributes": {"name": "acme/api:requirements.txt"}}, {"id": "", "attributes": {}}]
    assert snyk.project_names(rows) == {"p1": {"name": "acme/api:requirements.txt", "repository": "acme/api"}}


def test_the_spec_records_on_path_3_lens_inside_subject_code() -> None:
    spec = snyk.SNYK_ISSUES
    assert (spec.provider, spec.trigger_path, spec.lens, spec.subject_kind, spec.source_kind) == (
        "snyk",
        "code_flaw",
        "inside",
        "code",
        "sync",
    )
    assert ctem_signals.PATH_CATALOG[spec.trigger_path][1] == spec.lens


def test_the_snyk_source_is_on_path_3_off_by_default_and_bound_when_connected() -> None:
    (source,) = [s for s in source_paths.PATH_SOURCES["code_flaw"] if s.provider == "snyk"]
    assert source.kind == "sync" and source.default_on is False
    assert ("snyk", "sync") in sources.sync_pairs({"snyk": {"i-1"}})
    assert ctem_signals.provider_name("snyk") == "Snyk"
    assert sources.is_excluded(sources.parse_excluded(None), "code_flaw", "snyk", "sync")


def _response(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body, request=httpx.Request("GET", "https://api.snyk.io"))


class _Client:
    """Answers the orgs, projects and issues reads by URL, in order per URL."""

    def __init__(self, answers: dict[str, list[httpx.Response]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert kwargs["headers"]["Authorization"] == "token snyk-token"
        self.calls.append((url, dict(kwargs.get("params") or {})))
        return self.answers[url].pop(0)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)


REST = "https://api.snyk.io/rest"
NEXT = {"links": {"next": f"/rest/orgs/{SNYK_ORG}/issues?starting_after=c1"}}


async def test_the_read_asks_the_open_not_ignored_issues_of_each_org() -> None:
    client = _Client(
        {
            f"{REST}/orgs": [_response({"data": [{"id": SNYK_ORG}]})],
            f"{REST}/orgs/{SNYK_ORG}/projects": [
                _response({"data": [{"id": PROJECT, "attributes": {"name": "acme/web:package.json"}}]})
            ],
            f"{REST}/orgs/{SNYK_ORG}/issues": [
                _response({"data": [_issue()], **NEXT}),
                _response({"data": [_issue("i-2", status="resolved")]}),
            ],
        }
    )
    read = await snyk.read_issues(TOKEN, client=client)
    assert read.errors == []
    (finding,) = read.findings[SNYK_ORG]
    assert finding["repository"] == "acme/web" and finding["package"] == "lodash"
    issue_calls = [p for url, p in client.calls if url.endswith("/issues")]
    assert issue_calls[0]["status"] == "open" and issue_calls[0]["ignored"] == "false"
    assert issue_calls[0]["type"] == "package_vulnerability,code"
    assert issue_calls[1]["starting_after"] == "c1"


async def test_an_org_cut_at_the_page_cap_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snyk, "MAX_PAGES", 1)
    client = _Client(
        {
            f"{REST}/orgs": [_response({"data": [{"id": SNYK_ORG}]})],
            f"{REST}/orgs/{SNYK_ORG}/projects": [_response({"data": []})],
            f"{REST}/orgs/{SNYK_ORG}/issues": [_response({"data": [_issue()], **NEXT})],
        }
    )
    read = await snyk.read_issues(TOKEN, client=client)
    assert read.findings == {}
    assert read.errors == [f"Snyk: list issues of org {SNYK_ORG} cut at 1 pages"]


async def test_a_read_without_its_token_answers_an_error() -> None:
    read = await snyk.read_issues("https://api.eu.snyk.io||", client=_Client({}))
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
        return {"snyk": {first, second}}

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
    calls = _connected(monkeypatch, {"snyk:sync": {"22222222-2222-4222-8222-222222222222"}})

    async def _reader(_token: str) -> snyk.SnykRead:
        found = snyk.issue_finding(SNYK_ORG, _issue(), PROJECTS)
        return snyk.SnykRead(findings={SNYK_ORG: [found] if found else []})

    db = _SyncDb()
    counts = await snyk.sync(db, ORG, reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 1, "closed": 0, "failed": 0}
    (call,) = calls
    assert call["spec"] is snyk.SNYK_ISSUES and call["organization_id"] == ORG
    assert db.commits == 1


async def test_a_failed_read_records_and_closes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _connected(monkeypatch, {})

    async def _reader(_token: str) -> snyk.SnykRead:
        return snyk.SnykRead(errors=["Snyk: HTTP 401"])

    counts = await snyk.sync(_SyncDb(), ORG, reader=_reader)  # type: ignore[arg-type]
    assert counts == {"recorded": 0, "closed": 0, "failed": 2}
    assert calls == []


async def test_the_pass_starts_nothing_while_the_source_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False), raising=False)

    async def _never(_key: str, _seconds: int) -> bool:
        raise AssertionError("no slot is taken while the source is off")

    off = {snyk.TRIGGER_PATH: {(snyk.PROVIDER, snyk.SOURCE_KIND)}}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    monkeypatch.setattr(schedule, "take_slot", _never)
    assert await schedule.start(snyk.SCHEDULE) is False
