"""Platform Health's API prefix (#101 S1): ``/api/v1/health`` serves the
former Concierge routes; the former ``/api/v1/concierge`` prefix is gone
(#5257: no deprecated alias in the release).

Pinned here: every Health route template exists under the new prefix only,
and the deprecated-alias middleware is gone (#5257): no former prefix is
answered or marked.
"""

from __future__ import annotations

import app.main as main_module
from app.api.v1 import (platform_health, platform_health_companion,
                        platform_health_cycles, platform_health_findings)
from app.main import HEALTH_API_PREFIX, application
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

FORMER_PREFIX = "/api/v1/concierge"


def _suffixes() -> set[str]:
    routers = (
        platform_health.router,
        platform_health_cycles.router,
        platform_health_companion.router,
        platform_health_findings.router,
    )
    return {route.path for router in routers for route in router.routes if isinstance(route, APIRoute)}


def test_every_route_is_served_under_the_health_prefix_only():
    templates = {route.path for route in application.routes if isinstance(route, APIRoute)}
    suffixes = _suffixes()

    assert suffixes
    assert {HEALTH_API_PREFIX + s for s in suffixes} <= templates
    assert not any(path == FORMER_PREFIX or path.startswith(FORMER_PREFIX + "/") for path in templates)


def test_the_former_prefix_is_not_found():
    client = TestClient(application, raise_server_exceptions=False)

    response = client.get(FORMER_PREFIX + "/name")

    assert response.status_code in (401, 404)
    assert "deprecation" not in response.headers


def test_the_deprecated_alias_middleware_is_gone() -> None:
    assert not hasattr(main_module, "DeprecatedAliasMiddleware")
