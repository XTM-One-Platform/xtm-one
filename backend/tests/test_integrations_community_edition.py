"""Integration configuration and setup is Community Edition (#5155).

Sam, 12 Dec 2026: "Integrations configuration and setup should absolutely not
be EE". A deployment with no Filigran licence and no Enterprise Edition
platform connected installs, configures, connects, re-authorizes, tests and
deletes every integration, several instances of one provider included.

Two guards:

* no route of the integration configuration routers depends on a licence or
  AI gate (an A2A provider alone answers to agentic chat, inline in the
  create route, because an A2A integration is a chat surface);
* the create route answers 201 twice for one provider while the licence
  predicate itself answers False, so the proof does not rest on an override.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.test_integration_admin_oauth_credentials import (_client, _create,
                                                            _FakeDb)

BACKEND = Path(__file__).resolve().parent.parent
V1 = BACKEND / "app" / "api" / "v1"

#: The routers that configure and set up integrations.
_INTEGRATION_ROUTERS = (
    "integrations.py",
    "integration_openapi.py",
    "integration_elements.py",
    "integration_exposure.py",
    "integration_testing.py",
)

#: Gates that refuse without a licence or with AI off.
_LICENCE_OR_AI_GATES = {
    "require_agentic_ai_licensed",
    "require_agentic_ai",
    "require_ai_enabled",
}

_ROUTE_VERBS = {"get", "post", "put", "patch", "delete"}


def _gated_routes(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    gated: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        decorators = [
            d
            for d in node.decorator_list
            if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in _ROUTE_VERBS
        ]
        if not decorators:
            continue
        names: set[str] = set()
        for call in ast.walk(ast.Module(body=[*decorators, node.args], type_ignores=[])):
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "Depends":
                for arg in call.args:
                    names.add(getattr(arg, "id", None) or getattr(arg, "attr", None) or "")
        if names & _LICENCE_OR_AI_GATES:
            gated.append(f"{path.name}:{node.name}")
    return gated


def test_no_integration_configuration_route_sits_behind_a_licence_or_ai_gate():
    gated = [route for name in _INTEGRATION_ROUTERS if (V1 / name).exists() for route in _gated_routes(V1 / name)]
    assert not gated, (
        "integration configuration and setup is Community Edition (#5155); these "
        f"routes depend on a licence or AI gate: {gated}"
    )


def test_every_named_router_exists():
    # A renamed router would silently leave the guard above with nothing to read.
    missing = [name for name in _INTEGRATION_ROUTERS if not (V1 / name).exists()]
    assert not missing, missing


@pytest.fixture
def unlicensed(monkeypatch):
    """The licence predicate answers False: a Community Edition deployment."""

    async def _no_licence(_db):
        return False

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _no_licence)


@pytest.fixture
def member():
    return SimpleNamespace(id=uuid.uuid4(), full_name="Member", role="user", is_admin=False)


def test_a_community_edition_deployment_creates_two_integrations_of_one_provider(monkeypatch, unlicensed, member):
    fake_db = _FakeDb()
    with _client(monkeypatch, fake_db, member) as client:
        first = _create(client, name="GitHub one", auth_type="api_key", api_key="ghp_one")
        second = _create(client, name="GitHub two", auth_type="api_key", api_key="ghp_two")

    assert first["provider"] == second["provider"] == "github"
    assert first["id"] != second["id"]
    assert len(fake_db.integrations) == 2
