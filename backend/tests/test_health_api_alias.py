"""Platform Health's API prefix (#101 S1): ``/api/v1/health`` serves the
former Concierge routes; the former ``/api/v1/concierge`` prefix is gone
(#5257: no deprecated alias in the release).

Pinned here: every Health route template exists under the new prefix only,
and ``DeprecatedAliasMiddleware`` (kept for the organization-context split of
#5253, which removes its own use) marks an answer under a former prefix and
nothing else.
"""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.api.v1 import (
    platform_health,
    platform_health_companion,
    platform_health_cycles,
    platform_health_findings,
)
from app.main import HEALTH_API_PREFIX, DeprecatedAliasMiddleware, application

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


def _client() -> TestClient:
    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/api/v1/{rest:path}", ok)])
    return TestClient(DeprecatedAliasMiddleware(app, aliases={"/api/v1/old": "/api/v1/new"}))


@pytest.mark.parametrize("suffix", ["/name", "/pets/owl/spritesheet"])
def test_an_answer_under_an_alias_is_marked_deprecated(suffix):
    response = _client().get("/api/v1/old" + suffix)

    assert response.headers["deprecation"] == "true"
    assert response.headers["link"].endswith(f'/api/v1/new{suffix}>; rel="successor-version"')


@pytest.mark.parametrize("path", ["/api/v1/new/name", "/api/v1/oldx/name", "/api/v1/agents"])
def test_other_answers_are_not_marked(path):
    response = _client().get(path)

    assert "deprecation" not in response.headers
    assert "link" not in response.headers
