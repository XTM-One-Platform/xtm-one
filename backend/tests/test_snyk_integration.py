"""Snyk integration (#3929): application security read and write tools on recorded fixtures.

Every Snyk call goes through ``safe_request``, monkeypatched here with a router
that answers recorded Snyk REST and v1 payloads (shapes from the Snyk API
reference), so no network is touched and no tenant is needed.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token, build_provider_tools
from app.integrations.providers import snyk
from app.integrations.providers.snyk import client
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "||snyk-recorded-token"
ORG = "4a18d42f-0706-4ad0-b127-24078731fbed"
PROJECT = "af137b96-6966-46c1-826b-2e79ac49bbd9"
NEXT = {"next": f"/rest/orgs/{ORG}/issues?version=2024-10-15&starting_after=v1.eyJpZCI6IjEwIn0K"}

ORG_ROW = {
    "id": ORG,
    "type": "org",
    "attributes": {"name": "Acme", "slug": "acme", "group_id": "59d6d97e-3106-4ebb-b608-352fad9c5b34"},
}
PROJECT_ROW = {
    "id": PROJECT,
    "type": "project",
    "attributes": {
        "name": "acme/shop:package.json",
        "type": "npm",
        "origin": "github",
        "status": "active",
        "target_reference": "main",
        "target_file": "package.json",
        "tags": [{"key": "team", "value": "payments"}],
        "business_criticality": ["high"],
        "created": "2025-05-29T09:50:54.014Z",
    },
    "meta": {"latest_issue_counts": {"critical": 1, "high": 3, "medium": 8, "low": 2}},
}
ISSUE_ROW = {
    "id": "d8db944b-d25a-477d-9c26-a63befad8ada",
    "type": "issue",
    "attributes": {
        "title": "Prototype Pollution",
        "type": "package_vulnerability",
        "key": "SNYK-JS-LODASH-567746",
        "effective_severity_level": "high",
        "status": "open",
        "ignored": False,
        "problems": [{"id": "CVE-2020-8203", "source": "NVD"}, {"id": "SNYK-JS-LODASH-567746", "source": "SNYK"}],
        "created_at": "2026-11-02T10:00:00Z",
        "updated_at": "2026-12-01T08:00:00Z",
        "coordinates": [
            {
                "is_upgradeable": True,
                "is_patchable": False,
                "reachability": "function",
                "remedies": [{"description": "Upgrade lodash to 4.17.21", "type": "indeterminate"}],
            }
        ],
    },
    "relationships": {"scan_item": {"data": {"id": PROJECT, "type": "project"}}},
}
AGGREGATED = {
    "issues": [
        {
            "id": "SNYK-JS-LODASH-567746",
            "issueType": "vuln",
            "pkgName": "lodash",
            "pkgVersions": ["4.17.15"],
            "issueData": {
                "title": "Prototype Pollution",
                "severity": "high",
                "identifiers": {"CVE": ["CVE-2020-8203"], "CWE": ["CWE-400"]},
                "exploitMaturity": "proof-of-concept",
            },
            "isIgnored": False,
            "fixInfo": {"isUpgradable": True, "isPatchable": False, "nearestFixedInVersion": "4.17.21"},
            "priority": {"score": 696},
        },
        {
            "id": "SNYK-JS-MINIMIST-2429795",
            "pkgName": "minimist",
            "pkgVersions": ["1.2.5"],
            "issueData": {"title": "Prototype Pollution", "severity": "low", "identifiers": {}},
            "isIgnored": True,
            "fixInfo": {},
        },
    ]
}
SBOM = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.6",
    "components": [
        {"name": "lodash", "version": "4.17.15", "purl": "pkg:npm/lodash@4.17.15"},
        {"name": "express", "version": "4.18.2", "purl": "pkg:npm/express@4.18.2"},
    ],
}
SPDX = {
    "spdxVersion": "SPDX-2.3",
    "packages": [
        {
            "name": "lodash",
            "versionInfo": "4.17.15",
            "externalRefs": [{"referenceType": "purl", "referenceLocator": "pkg:npm/lodash@4.17.15"}],
        }
    ],
}
IGNORES = {
    "SNYK-JS-MINIMIST-2429795": [
        {
            "*": {
                "reason": "Dev dependency only",
                "reasonType": "not-vulnerable",
                "ignoredBy": {"name": "Ada", "email": "ada@acme.example"},
                "disregardIfFixable": False,
                "expires": "2027-01-31T00:00:00.000Z",
                "created": "2026-11-30T10:00:00.000Z",
            }
        }
    ]
}
IMPORT_JOB = {
    "id": "dce061f7-ce0f-4ccf-b49b-4335d1205bd9",
    "status": "complete",
    "created": "2026-12-05T15:21:10.611Z",
    "logs": [
        {
            "name": "acme/shop",
            "status": "complete",
            "projects": [
                {
                    "targetFile": "package.json",
                    "success": True,
                    "projectUrl": "https://api.snyk.io/v1/org/acme/project/1",
                }
            ],
        }
    ],
}


class _Resp:
    def __init__(self, payload: Any, headers: dict[str, str] | None = None):
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class _Router:
    """A fake ``safe_request``: answers by method and path, records every call."""

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None, error: str | None = None, headers=None):
        self.routes = routes or {}
        self.error = error
        self.headers = headers or {}
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, _provider, action, **kwargs):
        self.calls.append({"method": method, "url": url, "action": action, **kwargs})
        if self.error:
            return None, self.error
        path = url.split("snyk.io", 1)[1]
        return _Resp(self.routes.get((method, path)), self.headers), None


def _build(monkeypatch, router: _Router, token: str = _TOKEN) -> CallableToolExecutor:
    monkeypatch.setattr(snyk, "safe_request", router)
    monkeypatch.setattr(client, "safe_request", router)
    executor = CallableToolExecutor()
    snyk.build_tools(token, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


# --- Registration and catalog -------------------------------------------------

READ_TOOLS = {
    "list_snyk_orgs",
    "list_snyk_projects",
    "get_snyk_project",
    "list_snyk_issues",
    "get_snyk_issue",
    "list_snyk_project_aggregated_issues",
    "get_snyk_project_sbom",
    "list_snyk_project_ignores",
    "get_snyk_import_job",
}
WRITE_TOOLS = {
    "ignore_snyk_issue",
    "unignore_snyk_issue",
    "activate_snyk_project",
    "deactivate_snyk_project",
    "add_snyk_project_tag",
    "remove_snyk_project_tag",
    "set_snyk_project_attributes",
    "set_snyk_fix_pull_requests",
    "import_snyk_target",
    "delete_snyk_project",
}


def test_the_provider_is_registered_with_a_url_dummy_and_lists_its_tools():
    assert PROVIDER_TOOLS["snyk"] is snyk.build_tools
    assert build_dummy_token("snyk") == "https://dummy.example.com||__dummy__"
    assert {t.name for t in build_provider_tools()["snyk"]} == READ_TOOLS | WRITE_TOOLS


def test_reads_are_read_only_and_writes_declare_writes():
    defs = snyk.build_tools(build_dummy_token("snyk"), CallableToolExecutor())
    assert {d.name for d in defs} == READ_TOOLS | WRITE_TOOLS
    assert all(d.read_only and not d.writes for d in defs if d.name in READ_TOOLS)
    assert all(d.writes and not d.read_only for d in defs if d.name in WRITE_TOOLS)
    assert {d.name for d in defs if d.always_ask} == {"delete_snyk_project"}
    assert all(d.source == "integration:snyk" for d in defs)
    types = {t.name: t.tool_type for t in build_provider_tools()["snyk"]}
    assert {types[n] for n in WRITE_TOOLS} == {"write"}
    assert {types[n] for n in READ_TOOLS} == {"read"}


def test_the_catalog_entry_asks_for_the_token_and_an_optional_regional_url():
    entry = PROVIDER_CATALOG["snyk"]
    assert entry["fields"] == ["api_key"]
    assert set(entry["extra_fields"]) == {"base_url"}
    assert "extra_field_required_when" not in entry
    assert "application_security" in entry["integration_types"]
    assert entry["logo"] == "/logos/snyk.svg"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "https://api.snyk.io"),
        ("api.eu.snyk.io", "https://api.eu.snyk.io"),
        ("https://api.au.snyk.io/rest/", "https://api.au.snyk.io"),
        ("  https://api.us.snyk.io  ", "https://api.us.snyk.io"),
    ],
)
def test_the_base_url_defaults_and_drops_any_path(raw, expected):
    assert client.snyk_base_url(raw) == expected


def test_the_headers_use_the_token_scheme():
    assert snyk.build_snyk_headers("t")["Authorization"] == "token t"
    assert snyk.build_snyk_headers("t", json_api=True)["Content-Type"] == "application/vnd.api+json"


def test_next_cursor_reads_starting_after():
    assert snyk.next_cursor({"links": NEXT}) == "v1.eyJpZCI6IjEwIn0K"
    assert snyk.next_cursor({"links": {}}) == ""
    assert snyk.next_cursor([]) == ""


# --- Reads ---------------------------------------------------------------------


async def test_a_missing_token_is_refused_without_a_call(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router, token="||")
    result = await _run(executor, "list_snyk_orgs")
    assert "token is not configured" in result.content
    assert router.calls == []


async def test_list_orgs_pins_the_version_and_retries_reads(monkeypatch):
    router = _Router({("get", "/rest/orgs"): {"data": [ORG_ROW]}})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_orgs")
    assert "Acme (acme)" in result.content and ORG in result.content
    call = router.calls[0]
    assert call["url"] == "https://api.snyk.io/rest/orgs"
    assert call["params"]["version"] == snyk.REST_VERSION
    assert call["retry_statuses"]
    assert call["headers"]["Authorization"] == "token snyk-recorded-token"


async def test_list_orgs_sends_a_page_size_snyk_accepts_by_default(monkeypatch):
    router = _Router({("get", "/rest/orgs"): {"data": [ORG_ROW]}})
    executor = _build(monkeypatch, router)
    await _run(executor, "list_snyk_orgs")
    assert router.calls[0]["params"]["limit"] == 20


@pytest.mark.parametrize(
    ("count", "expected"),
    [(25, 20), (15, 10), (42, 40), (100, 100), (250, 100), (3, 10), ("x", 20), (None, 20)],
)
def test_rest_page_size_is_a_multiple_of_ten_within_range(count: object, expected: int) -> None:
    assert snyk._limit(count) == expected


async def test_a_regional_tenant_is_called_on_its_host(monkeypatch):
    router = _Router({("get", "/rest/orgs"): {"data": [ORG_ROW]}})
    executor = _build(monkeypatch, router, token="https://api.eu.snyk.io||tok")
    await _run(executor, "list_snyk_orgs")
    assert router.calls[0]["url"] == "https://api.eu.snyk.io/rest/orgs"


async def test_list_projects_shows_counts_and_tags(monkeypatch):
    router = _Router({("get", f"/rest/orgs/{ORG}/projects"): {"data": [PROJECT_ROW]}})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_projects", org_id=ORG, name_prefix="acme/")
    assert "acme/shop:package.json [npm]" in result.content
    assert "critical 1, high 3, medium 8, low 2" in result.content
    assert "team=payments" in result.content
    params = router.calls[0]["params"]
    assert params["names_start_with"] == "acme/" and params["meta.latest_issue_counts"] == "true"


async def test_list_projects_requires_the_org(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_projects", org_id=" ")
    assert "org_id is required" in result.content
    assert router.calls == []


async def test_get_project_lists_its_attributes(monkeypatch):
    router = _Router({("get", f"/rest/orgs/{ORG}/projects/{PROJECT}"): {"data": PROJECT_ROW}})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_snyk_project", org_id=ORG, project_id=PROJECT)
    assert "business criticality: high" in result.content


async def test_list_issues_filters_and_pages(monkeypatch):
    router = _Router({("get", f"/rest/orgs/{ORG}/issues"): {"data": [ISSUE_ROW], "links": NEXT}})
    executor = _build(monkeypatch, router)
    result = await _run(
        executor,
        "list_snyk_issues",
        org_id=ORG,
        project_id=PROJECT,
        issue_type="package_vulnerability",
        severity="critical,high",
        ignored="false",
    )
    assert "Prototype Pollution" in result.content and "CVE-2020-8203" in result.content
    assert "after=v1.eyJpZCI6IjEwIn0K" in result.content
    params = router.calls[0]["params"]
    assert params["scan_item.id"] == PROJECT and params["scan_item.type"] == "project"
    assert params["effective_severity_level"] == "critical,high"
    assert params["status"] == "open" and params["ignored"] == "false"


async def test_list_issues_refuses_an_unknown_severity_or_type(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    assert "severity must be among" in (await _run(executor, "list_snyk_issues", org_id=ORG, severity="urgent")).content
    assert "issue_type must be one of" in (await _run(executor, "list_snyk_issues", org_id=ORG, issue_type="x")).content
    assert router.calls == []


async def test_get_issue_shows_fixability_and_remedies(monkeypatch):
    router = _Router({("get", f"/rest/orgs/{ORG}/issues/{ISSUE_ROW['id']}"): {"data": ISSUE_ROW}})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_snyk_issue", org_id=ORG, issue_id=ISSUE_ROW["id"])
    assert "fixable: upgradeable" in result.content
    assert "reachability: function" in result.content
    assert "Upgrade lodash to 4.17.21" in result.content


async def test_aggregated_issues_carry_the_fixed_version(monkeypatch):
    router = _Router({("post", f"/v1/org/{ORG}/project/{PROJECT}/aggregated-issues"): AGGREGATED})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_project_aggregated_issues", org_id=ORG, project_id=PROJECT)
    assert "lodash@4.17.15" in result.content and "fixed in: 4.17.21 (upgradable)" in result.content
    assert "no fixed version" in result.content and "ignored" in result.content
    call = router.calls[0]
    assert call["retry_statuses"], "a v1 POST that only reads retries transient errors"
    assert "version" not in (call.get("params") or {})


async def test_sbom_reads_cyclonedx_and_spdx(monkeypatch):
    router = _Router({("get", f"/rest/orgs/{ORG}/projects/{PROJECT}/sbom"): SBOM})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_snyk_project_sbom", org_id=ORG, project_id=PROJECT)
    assert "2 components" in result.content and "pkg:npm/express@4.18.2" in result.content
    assert router.calls[0]["params"]["format"] == "cyclonedx1.6+json"
    assert snyk._sbom_components(SPDX) == [("lodash", "4.17.15", "pkg:npm/lodash@4.17.15")]


async def test_sbom_refuses_an_unknown_format(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_snyk_project_sbom", org_id=ORG, project_id=PROJECT, sbom_format="xml")
    assert "sbom_format must be one of" in result.content
    assert router.calls == []


async def test_ignores_show_reason_who_and_expiry(monkeypatch):
    router = _Router({("get", f"/v1/org/{ORG}/project/{PROJECT}/ignores"): IGNORES})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_project_ignores", org_id=ORG, project_id=PROJECT)
    assert "SNYK-JS-MINIMIST-2429795" in result.content
    assert "not-vulnerable - Dev dependency only" in result.content
    assert "by: ada@acme.example" in result.content and "expires: 2027-01-31" in result.content


async def test_import_job_lists_its_projects(monkeypatch):
    router = _Router({("get", f"/v1/org/{ORG}/integrations/int-1/import/job-1"): IMPORT_JOB})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_snyk_import_job", org_id=ORG, integration_id="int-1", job_id="job-1")
    assert "complete" in result.content and "package.json: ok" in result.content


async def test_a_failed_read_returns_the_error(monkeypatch):
    router = _Router(error="Snyk list orgs failed (401): unauthorized")
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_snyk_orgs")
    assert "401" in result.content


# --- Writes --------------------------------------------------------------------


async def test_ignore_posts_the_reason_and_never_retries(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(
        executor,
        "ignore_snyk_issue",
        org_id=ORG,
        project_id=PROJECT,
        issue_id="SNYK-JS-QS-3153490",
        reason="Not reachable",
        reason_type="temporary-ignore",
        expires="2027-01-31T00:00:00Z",
    )
    assert "ignored on project" in result.content and "until 2027-01-31" in result.content
    call = router.calls[0]
    assert call["method"] == "post"
    assert call["url"].endswith(f"/v1/org/{ORG}/project/{PROJECT}/ignore/SNYK-JS-QS-3153490")
    assert call["json"] == {
        "ignorePath": "*",
        "reason": "Not reachable",
        "reasonType": "temporary-ignore",
        "disregardIfFixable": False,
        "expires": "2027-01-31T00:00:00Z",
    }
    assert "retry_statuses" not in call


async def test_ignore_refuses_a_temporary_ignore_without_expiry_and_a_bad_type(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    base = {"org_id": ORG, "project_id": PROJECT, "issue_id": "X", "reason": "r"}
    assert (
        "needs expires" in (await _run(executor, "ignore_snyk_issue", reason_type="temporary-ignore", **base)).content
    )
    assert (
        "reason_type must be one of" in (await _run(executor, "ignore_snyk_issue", reason_type="nope", **base)).content
    )
    assert router.calls == []


async def test_unignore_deletes_the_ignore(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "unignore_snyk_issue", org_id=ORG, project_id=PROJECT, issue_id="SNYK-1")
    assert "no longer ignored" in result.content
    assert router.calls[0]["method"] == "delete"
    assert router.calls[0]["url"].endswith("/ignore/SNYK-1")


@pytest.mark.parametrize(
    ("tool", "step"), [("activate_snyk_project", "activate"), ("deactivate_snyk_project", "deactivate")]
)
async def test_project_state_changes(monkeypatch, tool, step):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, tool, org_id=ORG, project_id=PROJECT)
    assert f"{step}d" in result.content
    assert router.calls[0]["url"].endswith(f"/v1/org/{ORG}/project/{PROJECT}/{step}")


async def test_tags_are_added_and_removed(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    await _run(executor, "add_snyk_project_tag", org_id=ORG, project_id=PROJECT, key="team", value="payments")
    await _run(executor, "remove_snyk_project_tag", org_id=ORG, project_id=PROJECT, key="team", value="payments")
    assert [c["url"].rsplit(PROJECT, 1)[1] for c in router.calls] == ["/tags", "/tags/remove"]
    assert router.calls[0]["json"] == {"key": "team", "value": "payments"}


async def test_attributes_patch_the_project_as_json_api(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(
        executor,
        "set_snyk_project_attributes",
        org_id=ORG,
        project_id=PROJECT,
        business_criticality="critical",
        environment="external,hosted",
    )
    assert "business_criticality: critical" in result.content
    call = router.calls[0]
    assert call["method"] == "patch" and call["params"]["version"] == snyk.REST_VERSION
    assert call["json"] == {
        "data": {
            "id": PROJECT,
            "type": "project",
            "attributes": {"business_criticality": ["critical"], "environment": ["external", "hosted"]},
        }
    }
    assert call["headers"]["Content-Type"] == "application/vnd.api+json"


async def test_attributes_refuse_an_empty_or_unknown_value(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    assert (
        "at least one" in (await _run(executor, "set_snyk_project_attributes", org_id=ORG, project_id=PROJECT)).content
    )
    bad = await _run(executor, "set_snyk_project_attributes", org_id=ORG, project_id=PROJECT, lifecycle="prod")
    assert "lifecycle must be among" in bad.content
    assert router.calls == []


async def test_fix_pull_requests_write_the_project_settings(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(
        executor, "set_snyk_fix_pull_requests", org_id=ORG, project_id=PROJECT, fresh_prs=True, backlog_prs=True
    )
    assert "new issues on, for backlog issues on, pull request tests on" in result.content
    call = router.calls[0]
    assert call["method"] == "put" and call["url"].endswith(f"/project/{PROJECT}/settings")
    assert call["json"]["pullRequestTestEnabled"] is True
    assert call["json"]["autoRemediationPrs"] == {
        "freshPrsEnabled": True,
        "backlogPrsEnabled": True,
        "usePatchRemediation": False,
    }


async def test_import_answers_the_job_to_follow(monkeypatch):
    router = _Router(headers={"location": f"https://api.snyk.io/v1/org/{ORG}/integrations/int-1/import/job-9"})
    executor = _build(monkeypatch, router)
    result = await _run(
        executor,
        "import_snyk_target",
        org_id=ORG,
        integration_id="int-1",
        owner="acme",
        repository="shop",
        branch="main",
        files="package.json, api/pom.xml",
    )
    assert "get_snyk_import_job(job_id=job-9)" in result.content
    assert router.calls[0]["json"] == {
        "target": {"owner": "acme", "name": "shop", "branch": "main"},
        "files": [{"path": "package.json"}, {"path": "api/pom.xml"}],
    }


async def test_delete_removes_the_project(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "delete_snyk_project", org_id=ORG, project_id=PROJECT)
    assert "deleted" in result.content
    call = router.calls[0]
    assert call["method"] == "delete" and call["url"].endswith(f"/rest/orgs/{ORG}/projects/{PROJECT}")
    assert "retry_statuses" not in call


async def test_a_failed_write_returns_the_error(monkeypatch):
    router = _Router(error="Snyk deactivate project failed (403): forbidden")
    executor = _build(monkeypatch, router)
    result = await _run(executor, "deactivate_snyk_project", org_id=ORG, project_id=PROJECT)
    assert "403" in result.content
