# SPDX-License-Identifier: Apache-2.0

"""A CTEM viewer reads the signals configuration read only (#5130).

The read routes of the Signals configuration (sources, webhook sources, routes, added sources and their
catalog, destinations, destination modules) answer every CTEM right: an administrator, a CTEM decide or a
CTEM view member; a person with no CTEM right keeps the router's 403. Every write stays an administrator's:
a viewer and a decide member get 403 there. The person directory (GET /users/directory) is what the
Exposure policy reads a run-as name from, never the administrators' user list.

The routes are matched by their dependencies (FastAPI's own route table), so the test needs no database.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from fastapi.params import Depends as DependsParam
from fastapi.routing import APIRoute

from app.api.deps import get_current_user, require_admin
from app.api.v1 import ctem_signals, exposure_findings, users

#: The reads a CTEM viewer needs to see the Signals configuration (Overview, Sources, Paths, Destinations,
#: a path page and a source page).
SIGNAL_READS = ("/sources", "/webhook-sources", "/routes", "/added-sources", "/added-sources/catalog", "/paths")
DESTINATION_READS = ("/destinations", "/destination-modules")
VIEWER_READS: list[tuple[Any, str]] = [(ctem_signals.router, p) for p in SIGNAL_READS] + [
    (exposure_findings.router, p) for p in DESTINATION_READS
]

#: Every write of the Signals configuration: administrators only, whatever the CTEM right.
SIGNAL_WRITES = (
    ("POST", "/sources/enable"),
    ("POST", "/sources/{source_id}/disable"),
    ("POST", "/webhook-sources"),
    ("PATCH", "/webhook-sources/{source_id}"),
    ("POST", "/webhook-sources/{source_id}/rotate"),
    ("DELETE", "/webhook-sources/{source_id}"),
    ("POST", "/routes"),
    ("POST", "/routes/remove"),
)


def _route(router: Any, method: str, path: str) -> APIRoute:
    for route in router.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            return route
    raise AssertionError(f"no route {method} {path}")


def _dependencies(route: APIRoute) -> set[Any]:
    """The callables the route's own parameters depend on (not the router-wide ones)."""
    found: set[Any] = set()
    for param in inspect.signature(route.endpoint).parameters.values():
        if isinstance(param.default, DependsParam) and param.default.dependency is not None:
            found.add(param.default.dependency)
    return found


@pytest.mark.parametrize("index", range(len(VIEWER_READS)), ids=[p for _, p in VIEWER_READS])
def test_a_configuration_read_is_never_administrators_only(index: int) -> None:
    router, path = VIEWER_READS[index]
    route = _route(router, "GET", path)
    assert require_admin not in _dependencies(route), f"GET {path} still refuses a CTEM viewer"


def test_the_signal_router_still_refuses_a_person_without_a_ctem_right() -> None:
    """The reads open to every CTEM right, never to everyone: the router keeps its CTEM right check (#2441)."""
    names = {getattr(dep.dependency, "__name__", "") for dep in ctem_signals.router.dependencies}
    assert "_require_ctem_right" in names


def test_the_destinations_reads_check_the_ctem_right() -> None:
    for path in DESTINATION_READS:
        assert exposure_findings.require_ctem_reader in _dependencies(_route(exposure_findings.router, "GET", path))


@pytest.mark.parametrize(("method", "path"), SIGNAL_WRITES, ids=[f"{m} {p}" for m, p in SIGNAL_WRITES])
def test_every_configuration_write_stays_administrators_only(method: str, path: str) -> None:
    route = _route(ctem_signals.router, method, path)
    assert require_admin in _dependencies(route), f"{method} {path} lost require_admin"


def test_every_added_source_write_stays_administrators_only() -> None:
    writes = [
        r
        for r in ctem_signals.router.routes
        if isinstance(r, APIRoute)
        and r.path.startswith("/added-sources")
        and r.methods & {"POST", "PUT", "PATCH", "DELETE"}
    ]
    assert writes, "the added sources have writes"
    for route in writes:
        assert require_admin in _dependencies(route), f"{route.path} lost require_admin"


def test_the_destination_writes_stay_administrators_only() -> None:
    writes = [
        r
        for r in exposure_findings.router.routes
        if isinstance(r, APIRoute) and r.methods & {"POST", "PUT", "PATCH", "DELETE"}
    ]
    assert writes, "the destinations API has writes"
    for route in writes:
        deps = _dependencies(route)
        assert exposure_findings.require_ctem_reader not in deps, f"{route.path} is a write opened to a reader"
        assert require_admin in deps, f"{route.path} lost require_admin"


def test_the_person_directory_answers_every_signed_in_person() -> None:
    """The Exposure policy names a run-as user through the directory (#5130), never GET /users (admins)."""
    directory = _route(users.router, "GET", "/directory")
    deps = _dependencies(directory)
    assert get_current_user in deps
    assert require_admin not in deps


# --- the reader dependency, by right ----------------------------------------------------------


class _Db:
    pass


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


@pytest.mark.parametrize(("level", "allowed"), [("admin", True), ("decide", True), ("view", True), (None, False)])
async def test_require_ctem_reader_by_right(
    monkeypatch: pytest.MonkeyPatch, xtm_one: None, level: str | None, allowed: bool
) -> None:
    from fastapi import HTTPException

    from app.services.ctem.core import access as ctem_access

    async def _level(_db: Any, _user: Any) -> str | None:
        return level

    monkeypatch.setattr(ctem_access, "level", _level)
    user = object()
    if allowed:
        assert await exposure_findings.require_ctem_reader(db=_Db(), user=user) is user  # type: ignore[arg-type]
    else:
        with pytest.raises(HTTPException) as refused:
            await exposure_findings.require_ctem_reader(db=_Db(), user=user)  # type: ignore[arg-type]
        assert refused.value.status_code == 403
        assert refused.value.detail == ctem_access.NO_ACCESS_MESSAGE
