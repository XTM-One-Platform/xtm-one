"""Single sign-on is Enterprise Edition (no database)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.deps import require_agentic_ai_licensed
from app.api.v1 import settings_sso, users
from app.api.v1.schemas.sso import SSOConfigRequest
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


@pytest.mark.asyncio
async def test_without_a_licence_no_sso_account_can_be_created(monkeypatch):
    _licence(monkeypatch, False)

    class _NoSuchUser(_Db):
        """The e-mail is free, then the stored configuration is read."""

        def __init__(self):
            super().__init__(None)
            self._rows = iter([None, _row()])

        async def execute(self, _statement):
            row = next(self._rows)
            return SimpleNamespace(scalar_one_or_none=lambda: row)

    body = users.CreateUserRequest(email="new@example.com", full_name="New", account_type="sso")
    with pytest.raises(HTTPException) as exc:
        await users.create_user(body=body, request=None, admin=None, db=_NoSuchUser())  # type: ignore[arg-type]
    assert exc.value.status_code == 403


class _SavingDb(_Db):
    async def flush(self):
        pass

    async def commit(self):
        pass


def _save(row: SSOConfig, **changes):
    body = SSOConfigRequest(
        **{
            "oidc_enabled": row.oidc_enabled,
            "saml_enabled": row.saml_enabled,
            "local_auth_enabled": row.local_auth_enabled,
            **changes,
        }
    )
    return settings_sso.update_sso_config(body=body, request=None, user=None, db=_SavingDb(row))  # type: ignore[arg-type]


def _stored(**values) -> SSOConfig:
    """A saved row, with the columns the response reads."""
    defaults = {column.key: column.default.arg for column in SSOConfig.__table__.columns if column.default is not None and not column.default.is_callable}
    return SSOConfig(**{**defaults, "oidc_enabled": False, "saml_enabled": False, "local_auth_enabled": True, **values})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"oidc_enabled": True}, {"saml_enabled": True}, {"local_auth_enabled": False}])
async def test_without_a_licence_saving_cannot_turn_sso_on(monkeypatch, change):
    _licence(monkeypatch, False)
    with pytest.raises(HTTPException) as exc:
        await _save(_stored(), **change)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_without_a_licence_a_configuration_already_on_can_still_be_saved(monkeypatch):
    _licence(monkeypatch, False)

    async def _log_audit(_db, **_kwargs):
        pass

    monkeypatch.setattr(settings_sso, "log_audit", _log_audit)
    saved = await _save(_stored(oidc_enabled=True, local_auth_enabled=False))
    assert saved.oidc_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("licensed", "provider", "password", "managed"),
    [(True, "saml", None, True), (False, "saml", None, False), (True, "saml", "hash", False), (True, None, None, False)],
)
async def test_an_sso_only_account_may_be_given_a_password_without_a_licence(monkeypatch, licensed, provider, password, managed):
    _licence(monkeypatch, licensed)
    user = SimpleNamespace(sso_provider=provider, hashed_password=password)
    assert await sso_helpers.password_is_idp_managed(object(), user) is managed  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("licensed", [True, False])
async def test_what_reports_on_the_configuration_reads_it_as_applied(monkeypatch, licensed):
    _licence(monkeypatch, licensed)
    row = _row(local_auth_enabled=False)
    applied = await sso_helpers.row_in_force(object(), row)  # type: ignore[arg-type]
    assert (applied.oidc_enabled, applied.local_auth_enabled) == (licensed, not licensed)
    assert row.oidc_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize("licensed", [True, False])
async def test_the_configuration_page_is_told_what_is_in_force(monkeypatch, licensed):
    _licence(monkeypatch, licensed)
    row = _stored(oidc_enabled=True, local_auth_enabled=False)
    answer = await settings_sso.get_sso_config(user=None, db=_Db(row))  # type: ignore[arg-type]
    assert (answer.oidc_enabled, answer.local_auth_enabled) == (True, False)
    assert answer.in_force is not None
    assert (answer.in_force.oidc_enabled, answer.in_force.local_auth_enabled) == (licensed, not licensed)
