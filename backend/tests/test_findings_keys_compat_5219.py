# SPDX-License-Identifier: Apache-2.0

"""#5219 slice 6: the findings readers write the keys the asset syncs and the webhooks wrote.

Switching a source from its asset sync to its findings reader reopens nothing and closes nothing: every
finding keeps its ``external_id``, so ``gone_ids`` over the keys stored before the switch and the keys read
after it is empty. Recorded fixture shapes only, no live tenant.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.integrations.providers.defender import findings as defender_findings
from app.integrations.providers.github import GITHUB_API
from app.integrations.providers.github.code_findings import github_signal_fields
from app.integrations.providers.github.code_host import github_repo_row
from app.integrations.providers.gitlab.code_host import gitlab_dependency_findings, gitlab_project_row
from app.services import ctem_code_findings
from app.services import ctem_signal_listeners as listeners
from app.integrations.providers.github import deliveries as github
from app.services import ctem_code_findings, ctem_scanner_findings
from app.services.inventory.connectors import code, microsoft

MACHINE = {
    "id": "1e5bc9d7e413ddd7902c2932e418702b84d0cc07",
    "computerDnsName": "ws-0042.corp.acme.io",
    "osPlatform": "Windows11",
    "aadDeviceId": "80FE7B6C-0D3E-4B4C-9F1B-1A2B3C4D5E6F",
}
VULNERABILITIES = [
    {
        "cveId": "cve-2024-21626",
        "deviceId": MACHINE["id"],
        "deviceName": "ws-0042.corp.acme.io",
        "softwareName": "Edge_Chromium-Based",
        "softwareVendor": "Microsoft",
        "softwareVersion": "122.0.2365.66",
    },
    {
        "cveId": "CVE-2023-4863",
        "deviceId": MACHINE["id"],
        "softwareName": "chrome",
        "softwareVendor": "google",
    },
]

REPOSITORY = {"id": 4242, "full_name": "acme/api", "name": "api", "owner": {"login": "acme"}, "archived": False}
DEPENDABOT = {"number": 7, "state": "open", "dependency": {"package": {"name": "lodash", "ecosystem": "npm"}}}
CODE_SCANNING = {"number": 3, "state": "open", "rule": {"id": "py/sql-injection", "severity": "error"}}

GITLAB_PROJECT = {"id": 77, "name": "web", "path_with_namespace": "acme/platform/web", "archived": False}
GITLAB_DEPS = [
    {
        "name": "lodash",
        "version": "4.17.20",
        "package_manager": "yarn",
        "vulnerabilities": [{"id": 9001, "name": "Prototype pollution", "severity": "High"}],
    }
]


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class _Client:
    def __init__(self, routes: dict[str, _Resp]) -> None:
        self.routes = routes

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _Resp:
        for part, resp in self.routes.items():
            if part in url:
                return resp
        return _Resp(404, {})


def test_defender_reader_keys_are_the_asset_sync_keys_and_close_nothing() -> None:
    rows = {MACHINE["id"]: microsoft.defender_machine_row(MACHINE)}
    synced = microsoft.defender_vulnerabilities_by_machine(VULNERABILITIES, rows)
    client = _Client(
        {
            "SoftwareVulnerabilitiesByMachine": _Resp(200, {"value": VULNERABILITIES}),
            "/machines": _Resp(200, {"value": [MACHINE]}),
        }
    )
    read = asyncio.run(defender_findings.read_defender("bearer", client=client))
    assert read.error == ""
    stored = {f["external_id"] for f in synced[MACHINE["id"]]}
    current = {f["external_id"] for f in read.records[MACHINE["id"]]}
    assert stored == current and len(stored) == 2
    assert ctem_code_findings.gone_ids(stored, current, set(read.records)) == set()


def test_github_reader_alerts_keep_the_webhook_keys() -> None:
    row = github_repo_row(REPOSITORY)
    client = _Client(
        {
            "/user/repos": _Resp(200, [REPOSITORY]),
            "/dependabot/alerts": _Resp(200, [DEPENDABOT]),
            "/code-scanning/alerts": _Resp(200, [CODE_SCANNING]),
        }
    )
    read = asyncio.run(code.read_code_findings("github", "t", GITHUB_API, client=client))
    assert read.error == "" and not read.unread
    read_keys = {
        fields["external_id"] for alert in read.findings[row["name"]] if (fields := github_signal_fields(alert))
    }
    delivered = {
        github.dependabot_alert_id({"alert": DEPENDABOT, "repository": REPOSITORY}),
        github.scanning_alert_id({"alert": CODE_SCANNING, "repository": REPOSITORY}),
    }
    assert read_keys == delivered and "" not in delivered


def test_gitlab_reader_keys_are_the_asset_sync_keys() -> None:
    api = "https://gitlab.acme.io/api/v4"
    row = gitlab_project_row(GITLAB_PROJECT, host="gitlab.acme.io")
    synced = {f["external_id"] for f in gitlab_dependency_findings(GITLAB_DEPS, project=row, host="gitlab.acme.io")}
    client = _Client(
        {
            "/projects?membership=true": _Resp(200, [GITLAB_PROJECT]),
            "/projects/77/dependencies": _Resp(200, GITLAB_DEPS),
        }
    )
    read = asyncio.run(code.read_code_findings("gitlab", "t", api, client=client))
    current = {f["external_id"] for f in read.findings["77"]}
    assert synced == current == {"77:9001"}
    assert ctem_code_findings.gone_ids(synced, current, {"77"}) == set()


def test_an_unread_device_or_project_closes_nothing() -> None:
    stored = {f"{MACHINE['id']}:CVE-2024-21626:microsoft/edge_chromium-based", "77:9001"}
    assert ctem_code_findings.gone_ids(stored, set(), set()) == set()
