# SPDX-License-Identifier: Apache-2.0

"""#5286: the GitHub findings reader tells a repository with no findings from one it could not read.

On ctem.one 100 repositories with Dependabot alerts disabled made the run read as an error: their 403
"Dependabot alerts are disabled for this repository" was counted unread. Each class is pinned here.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.integrations.providers.github import GITHUB_API, code_host
from app.integrations.providers.github.code_host import DEPENDABOT_PERMISSION
from app.services.ctem.sources import code_findings_sync as sync
from app.services.inventory.connectors import code

REPO = {"id": 4242, "name": "api", "full_name": "acme/api", "owner": {"login": "acme"}, "archived": False}
CVE_ALERT = {
    "number": 7,
    "dependency": {"package": {"name": "jinja2", "ecosystem": "pip"}, "manifest_path": "requirements.txt"},
    "security_advisory": {"ghsa_id": "GHSA-aaaa-bbbb-cccc", "cve_id": "CVE-2026-1111", "severity": "high"},
    "security_vulnerability": {"severity": "high"},
}
DEPENDABOT = "/repos/acme/api/dependabot/alerts"
CODE_SCANNING = "/repos/acme/api/code-scanning/alerts"


class _Resp:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = headers or {}

    def json(self) -> Any:
        return self._body


class _Client:
    """Answers each route's responses in turn (the last one repeats); 404 elsewhere."""

    def __init__(self, routes: dict[str, list[_Resp]]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _Resp:
        self.calls.append(url)
        for prefix, answers in self.routes.items():
            if url.startswith(prefix):
                return answers.pop(0) if len(answers) > 1 else answers[0]
        return _Resp(404, {})


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(code.asyncio, "sleep", _sleep)
    return waits


def _read(routes: dict[str, list[_Resp]]) -> tuple[code.CodeFindingsRead, _Client]:
    api = GITHUB_API
    client = _Client({f"{api}/user/repos": [_Resp(200, [REPO])], **{f"{api}{k}": v for k, v in routes.items()}})
    return asyncio.run(code.read_code_findings("github", "t", api, client=client)), client


def test_dependabot_alerts_disabled_is_no_dependabot_finding_never_unread() -> None:
    disabled = _Resp(403, {"message": "Dependabot alerts are disabled for this repository."})
    read, _ = _read({DEPENDABOT: [disabled]})
    assert read.error == "" and read.unread == {}
    assert read.findings == {"acme/api": []}


def test_a_dependabot_404_is_no_dependabot_finding() -> None:
    read, _ = _read({DEPENDABOT: [_Resp(404, {"message": "Not Found"})]})
    assert read.unread == {} and read.findings == {"acme/api": []}


def test_a_dependabot_permission_gap_stays_unread_with_the_permission_named() -> None:
    refused = _Resp(403, {"message": "Resource not accessible by integration"})
    read, _ = _read({DEPENDABOT: [refused]})
    # #6860: that list alone is unread, so its stored findings stay as they are, never closed.
    assert read.scopes == {"acme/api": {"4242:code_scanning"}}
    assert read.unread["acme/api"] == f"dependabot: permission missing ({DEPENDABOT_PERMISSION})"


def test_a_429_is_waited_out_with_retry_after_then_read(_no_sleep: list[float]) -> None:
    limited = _Resp(429, {"message": "Too Many Requests"}, {"Retry-After": "7"})
    read, _ = _read({DEPENDABOT: [limited, _Resp(200, [CVE_ALERT])]})
    assert _no_sleep == [7.0]
    assert read.unread == {} and [a["kind"] for a in read.findings["acme/api"]] == ["dependabot"]


def test_a_secondary_rate_limit_403_is_waited_out_never_a_permission(_no_sleep: list[float]) -> None:
    secondary = _Resp(403, {"message": "You have exceeded a secondary rate limit."})
    read, _ = _read({DEPENDABOT: [secondary, _Resp(200, [CVE_ALERT])]})
    assert len(_no_sleep) == 1
    assert read.unread == {} and len(read.findings["acme/api"]) == 1


def test_a_primary_rate_limit_waits_until_the_reset(monkeypatch: pytest.MonkeyPatch, _no_sleep: list[float]) -> None:
    monkeypatch.setattr(code.time, "time", lambda: 1000.0)
    primary = _Resp(
        403, {"message": "API rate limit exceeded"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1012"}
    )
    read, _ = _read({DEPENDABOT: [primary, _Resp(200, [])]})
    assert _no_sleep == [12.0] and read.unread == {}


def test_a_rate_limit_still_on_after_the_waits_is_unread_never_no_finding(_no_sleep: list[float]) -> None:
    limited = _Resp(429, {}, {"Retry-After": "1"})
    read, _ = _read({CODE_SCANNING: [limited], DEPENDABOT: [_Resp(200, [CVE_ALERT])]})
    assert len(_no_sleep) == code._RETRIES
    assert read.scopes == {"acme/api": {"4242:dependabot"}}
    assert read.unread["acme/api"] == f"code_scanning: {code.RATE_LIMITED}"


def test_a_cut_list_is_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_host, "MAX_DEPENDENCIES", 1)
    read, _ = _read({DEPENDABOT: [_Resp(200, [CVE_ALERT, {**CVE_ALERT, "number": 8}])]})
    assert read.scopes == {"acme/api": {"4242:code_scanning"}} and read.findings == {"acme/api": []}
    assert read.unread["acme/api"] == "dependabot: list cut"


def test_the_run_error_names_each_reason_with_its_count_and_first_repositories() -> None:
    gap = f"dependabot: permission missing ({DEPENDABOT_PERMISSION})"
    unread = {f"acme/r{i}": gap for i in range(5)} | {"acme/z": "code_scanning: rate limited"}
    error = sync.unread_error(unread)
    assert error.startswith("findings of 6 repository(ies) not readable by the integration: ")
    assert f"{gap} on 5 (acme/r0, acme/r1, acme/r2, ...)" in error
    assert error.endswith("code_scanning: rate limited on 1 (acme/z)")
