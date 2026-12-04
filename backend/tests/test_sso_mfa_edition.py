"""SSO and two-factor authentication are Enterprise Edition (no database)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.api.deps import require_agentic_ai_licensed
from app.api.v1 import auth_mfa, settings_sso
from app.core import sso_helpers
from app.models.sso_config import SSOConfig


class _Db:
    def __init__(self, row):
        self._row = row

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self._row)


def _row(**values) -> SSOConfig:
    stored = {"oidc_enabled": True, "saml_enabled": True, "local_auth_enabled": False, "registration_enabled": True}
    return SSOConfig(**{**stored, **values}, allowed_domains="example.com")


def _licence(monkeypatch, licensed: bool) -> None:
    async def _answer(_db):
        return licensed

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _answer)


@pytest.mark.asyncio
async def test_without_a_licence_no_provider_is_offered_and_passwords_still_work(monkeypatch):
    _licence(monkeypatch, False)
    cfg = await sso_helpers.get_sso_config(_Db(_row()))  # type: ignore[arg-type]
    assert (cfg.oidc_enabled, cfg.saml_enabled, cfg.local_auth_enabled) == (False, False, True)
    assert cfg.allowed_domain_list == ["example.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("local_was_on", "registration"), [(False, False), (True, True)])
async def test_forcing_password_sign_in_never_opens_self_registration(monkeypatch, local_was_on, registration):
    _licence(monkeypatch, False)
    cfg = await sso_helpers.get_sso_config(_Db(_row(local_auth_enabled=local_was_on)))  # type: ignore[arg-type]
    assert cfg.registration_enabled is registration


@pytest.mark.parametrize(
    ("router", "path", "gated"),
    [
        (auth_mfa.router, "/mfa/setup", True),
        (auth_mfa.router, "/mfa/enable", True),
        # An enrolled account keeps signing in with its second factor, and can drop it.
        (auth_mfa.router, "/mfa/verify", False),
        (auth_mfa.router, "/mfa/disable", False),
        (settings_sso.router, "/sso/test-oidc", True),
        # The same screen saves the password rules every edition has.
        (settings_sso.router, "/sso", False),
    ],
)
def test_which_routes_require_a_licence(router, path, gated):
    routes = [route for route in router.routes if route.path == path]
    assert routes
    for route in routes:
        assert any(dependency.dependency is require_agentic_ai_licensed for dependency in route.dependencies) is gated
