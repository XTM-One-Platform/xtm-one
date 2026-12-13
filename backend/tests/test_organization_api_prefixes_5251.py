"""#5251 S3: the organization context API split by domain.

Pinned here: every route of ``api/v1/organization_context.py`` is served under
its domain's prefix (``/api/v1/organization`` for the profile, ``/api/v1/inventory``
for assets and syncs, the settings domains for attack surface and ticketing
options), and nowhere else: the former ``/api/v1/organization-context`` prefix
is gone, no alias (Sam, 13 Dec 2026: no deprecated path in this release).
"""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute

from app.api.v1 import organization_context as api
from app.main import application

_FORMER_PREFIX = "/api/v1/organization-context"


def _suffixes() -> set[str]:
    return {route.path for route in api.router.routes if isinstance(route, APIRoute)}


def test_every_route_is_served_under_its_domain():
    templates = {route.path for route in application.routes if isinstance(route, APIRoute)}
    suffixes = _suffixes()

    assert len(suffixes) > 50
    assert {api.home_prefix(s) + s for s in suffixes} <= templates


def test_no_route_is_served_under_the_former_prefix():
    paths = [route.path for route in application.routes if isinstance(route, APIRoute)]

    assert not any(path == _FORMER_PREFIX or path.startswith(_FORMER_PREFIX + "/") for path in paths)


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


def test_the_domain_prefixes_are_published():
    published = {route.path for route in application.routes if isinstance(route, APIRoute) and route.include_in_schema}

    assert api.ORGANIZATION_PREFIX in published
    assert any(path.startswith(api.INVENTORY_PREFIX + "/") for path in published)


def test_a_domain_route_never_shadows_another_route():
    domain_paths = [(frozenset(route.methods), route.path) for route in application.routes if isinstance(route, APIRoute)]

    assert len(domain_paths) == len(set(domain_paths))
