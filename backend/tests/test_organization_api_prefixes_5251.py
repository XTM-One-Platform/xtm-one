"""#5251 S3: the organization context API split by domain.

Pinned here: every route of ``api/v1/organization_context.py`` is served under
its domain's prefix (``/api/v1/organization`` for the profile, ``/api/v1/inventory``
for assets and syncs, the settings domains for attack surface and ticketing
options), the former ``/api/v1/organization-context`` prefix still serves every
one of them for one release, unpublished, and an answer under it carries
``Deprecation: true`` with a ``Link`` to the successor path.
"""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.api.v1 import organization_context as api
from app.main import DeprecatedAliasMiddleware, application


def _suffixes() -> set[str]:
    return {route.path for route in api.router.routes if isinstance(route, APIRoute)}


def test_every_route_is_served_under_its_domain_and_the_legacy_prefix():
    templates = {route.path for route in application.routes if isinstance(route, APIRoute)}
    suffixes = _suffixes()

    assert len(suffixes) > 50
    assert {api.home_prefix(s) + s for s in suffixes} <= templates
    assert {api.LEGACY_PREFIX + s for s in suffixes} <= templates


@pytest.mark.parametrize(
    ("suffix", "prefix"),
    [
        ("", api.ORGANIZATION_PREFIX),
        ("/injection", api.ORGANIZATION_PREFIX),
        ("/pirs", api.ORGANIZATION_PREFIX),
        ("/intelligence-policy/{row_id}", api.ORGANIZATION_PREFIX),
        ("/enterprise-knowledge", api.ORGANIZATION_PREFIX),
        ("/assets/{asset_id}", api.INVENTORY_PREFIX),
        ("/asset-groups", api.INVENTORY_PREFIX),
        ("/software/{software_id}", api.INVENTORY_PREFIX),
        ("/primary-assets/link-counts", api.INVENTORY_PREFIX),
        ("/owners/{subject_kind}/{subject_key}", api.INVENTORY_PREFIX),
        ("/syncs/{sync_id}/run", api.INVENTORY_PREFIX),
        ("/sources", api.INVENTORY_PREFIX),
        ("/import/jobs", api.INVENTORY_PREFIX),
        ("/changes", api.INVENTORY_PREFIX),
        ("/opencrq-sync", api.INVENTORY_PREFIX),
        ("/attack-surface/providers", "/api/v1/signals"),
        ("/ticketing/sync-options", "/api/v1/cases"),
    ],
)
def test_each_route_has_its_domain(suffix, prefix):
    assert api.home_prefix(suffix) == prefix


def test_only_the_domain_prefixes_are_published():
    published = {route.path for route in application.routes if isinstance(route, APIRoute) and route.include_in_schema}

    assert not any(path == api.LEGACY_PREFIX or path.startswith(api.LEGACY_PREFIX + "/") for path in published)
    assert api.ORGANIZATION_PREFIX in published
    assert any(path.startswith(api.INVENTORY_PREFIX + "/") for path in published)


def test_a_domain_route_never_shadows_another_route():
    domain_paths = [
        (frozenset(route.methods), route.path)
        for route in application.routes
        if isinstance(route, APIRoute) and not route.path.startswith(api.LEGACY_PREFIX)
    ]

    assert len(domain_paths) == len(set(domain_paths))


def _client() -> TestClient:
    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/api/v1/{rest:path}", ok)])
    return TestClient(DeprecatedAliasMiddleware(app, aliases=api.legacy_aliases()))


@pytest.mark.parametrize(
    ("legacy", "successor"),
    [
        ("/api/v1/organization-context", "/api/v1/organization"),
        ("/api/v1/organization-context/pirs", "/api/v1/organization/pirs"),
        ("/api/v1/organization-context/assets/records/batch", "/api/v1/inventory/assets/records/batch"),
        ("/api/v1/organization-context/syncs", "/api/v1/inventory/syncs"),
        ("/api/v1/organization-context/attack-surface/providers", "/api/v1/signals/attack-surface/providers"),
        ("/api/v1/organization-context/ticketing/sync-options", "/api/v1/cases/ticketing/sync-options"),
    ],
)
def test_an_answer_under_the_legacy_prefix_is_marked_deprecated(legacy, successor):
    response = _client().get(legacy)

    assert response.headers["deprecation"] == "true"
    assert response.headers["link"].endswith(f'{successor}>; rel="successor-version"')


@pytest.mark.parametrize(
    "path",
    ["/api/v1/organization", "/api/v1/inventory/assets", "/api/v1/organizations", "/api/v1/organization-contexts"],
)
def test_answers_under_the_domain_prefixes_are_not_marked(path):
    response = _client().get(path)

    assert "deprecation" not in response.headers
