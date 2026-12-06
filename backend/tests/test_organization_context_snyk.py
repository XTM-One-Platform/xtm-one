# SPDX-License-Identifier: Apache-2.0

"""Snyk as an inventory source (#3929): recorded REST projects and SBOMs, the mapping, the read."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.services import organization_context_import as imp
from app.services import organization_context_snyk as snyk
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry

TOKEN = "||snyk-token"
ORG = "a3952187-0d8e-45d8-9aa2-036642857b5b"
TARGET_REPO = "0b8a7c11-5f56-4a4c-9a4e-6c1c2a0d0001"
TARGET_IMAGE = "0b8a7c11-5f56-4a4c-9a4e-6c1c2a0d0002"


def _project(
    pid: str,
    name: str,
    *,
    origin: str = "github",
    kind: str = "npm",
    target: str = TARGET_REPO,
    status: str = "active",
) -> dict[str, Any]:
    """A REST project in the shape Snyk answers it (recorded fixture of the API reference, values made up)."""
    return {
        "id": pid,
        "type": "project",
        "attributes": {
            "name": name,
            "type": kind,
            "origin": origin,
            "status": status,
            "target_reference": "main" if origin == "github" else "",
        },
        "relationships": {"target": {"data": {"id": target, "type": "target"}}},
    }


SBOM = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.6",
    "components": [
        {"type": "library", "name": "lodash", "version": "4.17.15", "purl": "pkg:npm/lodash@4.17.15"},
        {"type": "library", "name": "express", "version": "4.18.2", "purl": "pkg:npm/express@4.18.2"},
    ],
}


def test_registered_as_scm_source_with_its_software() -> None:
    assert BUILTIN_SOURCE_CLASSES["snyk"] == "scm"
    assert "snyk" in ENDPOINT_SOFTWARE_FORMATS
    assert "snyk" in imp.SECTION_SOURCES["assets"]
    assert imp.SOURCE_FILTERS[("assets", "snyk")] == ("search", "skip_software")
    assert snyk.FILTERS == ("search", "skip_software")


def test_code_project_is_a_repository_of_its_target() -> None:
    row = snyk.asset_row(_project("p1", "acme/web:package.json"), org_slug="acme")
    assert row["name"] == "acme/web"
    assert (row["category"], row["subcategory"]) == ("source_code", "code_repository")
    assert row["external_id"] == TARGET_REPO
    assert row["cloud_resource_id"] == f"snyk:target:{TARGET_REPO}"
    assert row["url"] == "https://github.com/acme/web"
    assert {"snyk_org:acme", "origin:github", "project_type:npm", "default-branch:main"} <= set(row["tags"])
    AssetEntry.model_validate(row)


def test_container_project_is_an_image_and_keeps_its_tag() -> None:
    row = snyk.asset_row(_project("p2", "nginx:1.25", origin="docker-hub", kind="deb", target=TARGET_IMAGE))
    assert row["name"] == "nginx:1.25"
    assert (row["category"], row["subcategory"]) == ("container_workload", "container_image")
    assert "url" not in row
    AssetEntry.model_validate(row)


def test_self_hosted_code_host_has_no_url() -> None:
    row = snyk.asset_row(_project("p3", "team/api:pom.xml", origin="bitbucket-server", kind="maven"))
    assert "url" not in row


def test_manifests_of_one_target_fold_into_one_asset() -> None:
    rows = [
        snyk.asset_row(_project("p1", "acme/web:package.json", status="inactive")),
        snyk.asset_row(_project("p4", "acme/web:Dockerfile", kind="dockerfile")),
    ]
    merged = snyk.merge_rows(rows)
    assert len(merged) == 1
    assert merged[0]["status"] == "active"
    assert "inactive" not in merged[0]["tags"]
    assert "project_type:dockerfile" in merged[0]["tags"]


@pytest.mark.parametrize("statuses", [("inactive", "active"), ("active", "inactive")])
def test_an_active_merged_target_never_keeps_the_inactive_tag(statuses: tuple[str, str]) -> None:
    rows = [
        snyk.asset_row(_project("p1", "acme/web:package.json", status=statuses[0])),
        snyk.asset_row(_project("p4", "acme/web:Dockerfile", kind="dockerfile", status=statuses[1])),
    ]
    merged = snyk.merge_rows(rows)
    assert len(merged) == 1
    assert merged[0]["status"] == "active"
    assert "inactive" not in merged[0]["tags"]


def test_a_target_whose_projects_are_all_inactive_keeps_the_tag() -> None:
    rows = [
        snyk.asset_row(_project("p1", "acme/web:package.json", status="inactive")),
        snyk.asset_row(_project("p4", "acme/web:Dockerfile", kind="dockerfile", status="inactive")),
    ]
    merged = snyk.merge_rows(rows)
    assert merged[0]["status"] == "inactive"
    assert merged[0]["tags"].count("inactive") == 1


def test_sbom_components_become_software_and_code_projects_skip_it() -> None:
    soft = snyk.sbom_software(SBOM)
    assert {(s["product"], s["version"], s["purl"]) for s in soft} == {
        ("lodash", "4.17.15", "pkg:npm/lodash@4.17.15"),
        ("express", "4.18.2", "pkg:npm/express@4.18.2"),
    }
    assert snyk.sbom_software({"not": "an sbom"}) == []
    assert not snyk.wants_sbom(_project("p5", "acme/web", kind="sast"))
    assert snyk.wants_sbom(_project("p1", "acme/web:package.json"))
    assert len(snyk.merge_software(soft, soft)) == 2


def _client(routes: dict[str, Any], seen: list[str] | None = None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        assert request.headers["Authorization"] == "token snyk-token"
        for path, answer in routes.items():
            if request.url.path.endswith(path):
                if isinstance(answer, int):
                    return httpx.Response(answer, json={"errors": []})
                return httpx.Response(200, json=answer)
        return httpx.Response(404, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _routes(sbom: Any = SBOM) -> dict[str, Any]:
    return {
        "/rest/orgs": {"data": [{"id": ORG, "type": "org", "attributes": {"slug": "acme"}}], "links": {}},
        f"/rest/orgs/{ORG}/projects": {
            "data": [
                _project("p1", "acme/web:package.json"),
                _project("p5", "acme/web", kind="sast"),
                _project("p2", "nginx:1.25", origin="docker-hub", kind="deb", target=TARGET_IMAGE),
            ],
            "links": {},
        },
        "/projects/p1/sbom": sbom,
        "/projects/p2/sbom": SBOM,
    }


@pytest.mark.asyncio
async def test_read_assets_maps_targets_and_reads_sboms() -> None:
    seen: list[str] = []
    async with _client(_routes(), seen) as client:
        read = await snyk.read_assets(TOKEN, {}, limit=100, client=client)
    assert read.error is None
    assert {r["name"] for r in read.rows} == {"acme/web", "nginx:1.25"}
    assert read.total == 2 and not read.truncated
    assert set(read.software) == {TARGET_REPO, TARGET_IMAGE}
    assert read.software_rows == 4
    assert not any(p.endswith("/projects/p5/sbom") for p in seen)  # no SBOM for a code analysis project


@pytest.mark.asyncio
async def test_failed_sbom_keeps_stored_software_and_skip_reads_none() -> None:
    async with _client(_routes(sbom=500)) as client:
        read = await snyk.read_assets(TOKEN, {}, limit=100, client=client)
    assert read.error is None
    assert read.software_unread == {TARGET_REPO}
    assert TARGET_REPO not in read.software
    assert read.software_error
    seen: list[str] = []
    async with _client(_routes(), seen) as client:
        read = await snyk.read_assets(TOKEN, {"skip_software": "true", "search": "nginx"}, limit=100, client=client)
    assert [r["name"] for r in read.rows] == ["nginx:1.25"]
    assert read.software == {}
    assert not any(p.endswith("/sbom") for p in seen)


@pytest.mark.asyncio
async def test_refused_org_list_names_the_scope() -> None:
    async with _client({"/rest/orgs": 403}) as client:
        read = await snyk.read_assets(TOKEN, {}, limit=100, client=client)
    assert read.error and "HTTP 403" in read.error and "org viewer" in read.error
    assert read.rows == []


@pytest.mark.asyncio
async def test_no_token_is_reported() -> None:
    read = await snyk.read_assets("", {}, limit=10)
    assert read.error == snyk.no_token_message()
