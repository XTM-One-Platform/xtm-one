# SPDX-License-Identifier: Apache-2.0

"""#5173, #5219: the GitHub findings reader reads the open Dependabot and code scanning alerts, apart from the sync."""

from __future__ import annotations

import asyncio
from typing import Any

from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.code_findings import github_signal_fields
from app.integrations.providers.gitlab.code_findings import GITLAB
from app.services import exposure_findings as ef
from app.services.ctem.sources import code_findings as ccf
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.inventory.connectors import code

REPO = {
    "id": 4242,
    "name": "api",
    "full_name": "acme/api",
    "private": True,
    "visibility": "private",
    "owner": {"login": "acme"},
    "archived": False,
    "fork": False,
}
CVE_ALERT = {
    "number": 7,
    "html_url": "https://github.com/acme/api/security/dependabot/7",
    "dependency": {"package": {"name": "jinja2", "ecosystem": "pip"}, "manifest_path": "requirements.txt"},
    "security_advisory": {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "cve_id": "CVE-2026-1111", "severity": "high"},
    "security_vulnerability": {"severity": "high", "first_patched_version": {"identifier": "3.1.5"}},
}
GHSA_ALERT = {
    "number": 8,
    "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}, "manifest_path": "package-lock.json"},
    "security_advisory": {"ghsa_id": "GHSA-jfh8-c2jp-5v3q", "cve_id": None, "severity": "medium"},
    "security_vulnerability": {"severity": "medium"},
}
CODE_ALERT = {
    "number": 3,
    "rule": {"id": "py/sql-injection", "description": "SQL injection", "security_severity_level": "high"},
    "tool": {"name": "CodeQL"},
    "most_recent_instance": {"location": {"path": "app/db.py"}},
}


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, routes: dict[str, _Resp]) -> None:
        self.routes = routes

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _Resp:
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _Resp(404, {})


def _read(routes: dict[str, _Resp]) -> code.CodeFindingsRead:
    api = GITHUB_API
    base = {f"{api}/user/repos": _Resp(200, [REPO])}
    client = _Client({**base, **{f"{api}{k}": v for k, v in routes.items()}})
    return asyncio.run(code.read_code_findings("github", "t", api, client=client))


def test_the_open_alerts_are_read_whole_under_the_repository_name() -> None:
    read = _read(
        {
            "/repos/acme/api/dependabot/alerts": _Resp(200, [CVE_ALERT, GHSA_ALERT]),
            "/repos/acme/api/code-scanning/alerts": _Resp(200, [CODE_ALERT]),
        }
    )
    assert read.error == "" and read.repositories == 1
    assert sorted(a["kind"] for a in read.findings["acme/api"]) == ["code_scanning", "dependabot", "dependabot"]
    assert read.unread == {}


def test_a_repository_without_code_scanning_still_reads_its_dependabot_alerts() -> None:
    read = _read({"/repos/acme/api/dependabot/alerts": _Resp(200, [CVE_ALERT])})
    assert [a["kind"] for a in read.findings["acme/api"]] == ["dependabot"]


def test_a_code_scanning_403_keeps_the_dependabot_alerts() -> None:
    # A private repository without Advanced Security (or a token without the code scanning scope) answers 403.
    read = _read(
        {
            "/repos/acme/api/dependabot/alerts": _Resp(200, [CVE_ALERT]),
            "/repos/acme/api/code-scanning/alerts": _Resp(403, {}),
        }
    )
    assert [a["kind"] for a in read.findings["acme/api"]] == ["dependabot"]
    assert read.unread == {}


def test_an_unreadable_repository_is_an_access_gap_never_an_empty_list() -> None:
    read = _read({"/repos/acme/api/dependabot/alerts": _Resp(403, {})})
    assert read.error == ""
    # Only the code scanning list was read (a 404: no analysis): no stored Dependabot finding is ever closed.
    assert read.findings == {"acme/api": []} and read.scopes == {"acme/api": {"4242:code_scanning"}}
    assert set(read.unread) == {"acme/api"} and "dependabot" in read.unread["acme/api"]


def test_an_archived_repository_is_not_read() -> None:
    api = GITHUB_API
    client = _Client({f"{api}/user/repos": _Resp(200, [{**REPO, "archived": True}])})
    read = asyncio.run(code.read_code_findings("github", "t", api, client=client))
    assert read.repositories == 0 and read.findings == {}


def test_a_refused_listing_is_the_read_error() -> None:
    api = GITHUB_API
    client = _Client({f"{api}/user/repos": _Resp(403, {})})
    read = asyncio.run(code.read_code_findings("github", "t", api, client=client))
    assert read.error and read.findings == {}


def test_the_repository_sync_reads_no_alert() -> None:
    """#5219: the asset sync reads repositories and dependencies only; the alerts belong to the findings reader."""
    api = GITHUB_API
    calls: list[str] = []

    class _Spy(_Client):
        async def get(self, url: str, headers: dict[str, str] | None = None) -> _Resp:
            calls.append(url)
            return await super().get(url, headers)

    client = _Spy({f"{api}/orgs/acme/repos": _Resp(200, [REPO])})
    read = asyncio.run(code.read_repositories("github", "t", api, {"organizations": ["acme"]}, limit=10, client=client))
    assert [r["external_id"] for r in read.rows] == ["4242"]
    assert not any("alerts" in c for c in calls)
    assert not hasattr(read, "findings")


def test_a_synced_alert_is_the_same_finding_as_its_webhook_delivery() -> None:
    from app.integrations.providers.github import deliveries as github
    from app.services.ctem.signals import signal_listeners as listeners

    repository = {"id": "4242", "full_name": "acme/api"}
    synced = github_signal_fields({"kind": "dependabot", "alert": CVE_ALERT, "repository": repository})
    row = next(r for r in listeners.LISTENERS if r.provider == "github" and r.trigger_path == "code_flaw")
    delivered = github.dependabot_signal(row, {"action": "created", "alert": CVE_ALERT, "repository": REPO})
    assert synced is not None and delivered is not None
    assert synced["external_id"] == delivered["external_id"] == "4242:7"
    rows, _ = ef.rows_of_read(
        {"acme/api": [{"kind": "dependabot", "alert": CVE_ALERT, "repository": repository}]},
        github_signal_fields,
        trigger_path="code_flaw",
    )
    finding = ef.from_signal_fields(delivered, asset_key="acme/api", trigger_path="code_flaw")
    assert finding is not None and rows["acme/api"][0].finding_key == finding.finding_key


def test_the_github_sync_spec_writes_the_layer_only() -> None:
    spec = ccf.specs_of("github")[0]
    assert spec.provider == "github" and spec.layer_only
    assert ctem_scanner_findings.spec_of("defender") is ccf.DEFENDER_TVM and ccf.specs_of("gitlab") == (GITLAB,)
    fields = spec.fields(
        {"kind": "code_scanning", "alert": CODE_ALERT, "repository": {"id": 4242, "full_name": "acme/api"}}
    )
    assert fields is not None and fields["external_id"] == "4242:code:3"


def test_a_complete_read_replaces_the_rows_of_the_provider_level_route() -> None:
    assert "oauth_default" in ef.REPLACED_INTEGRATION_IDS and "" in ef.REPLACED_INTEGRATION_IDS
