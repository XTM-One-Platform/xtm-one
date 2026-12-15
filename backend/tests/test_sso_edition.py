"""Single sign-on is Enterprise Edition (no database)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api import auth_sso
from app.api.deps import require_agentic_ai_licensed
from app.api.v1 import auth, security_audit, settings_sso, users
from app.api.v1.schemas.sso import SSOConfigRequest
from app.core import sso_helpers
from app.models.sso_config import SSOConfig
from fastapi import HTTPException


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
    defaults = {
        column.key: column.default.arg
        for column in SSOConfig.__table__.columns
        if column.default is not None and not column.default.is_callable
    }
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
    ("licensed", "provider", "password", "marked", "managed"),
    [
        (True, "saml", None, False, True),
        (False, "saml", None, False, False),
        (True, "saml", "hash", False, False),
        (True, None, None, False, False),
        # A password given while unlicensed: refused again once licensed.
        (True, "saml", "hash", True, True),
        (False, "saml", "hash", True, False),
        (True, None, "hash", True, False),
    ],
    ids=["sso-only", "sso-only-unlicensed", "hybrid", "local", "marked", "marked-unlicensed", "marked-no-provider"],
)
async def test_an_sso_only_account_may_be_given_a_password_without_a_licence(
    monkeypatch, licensed, provider, password, marked, managed
):
    from datetime import UTC, datetime

    _licence(monkeypatch, licensed)
    user = SimpleNamespace(
        sso_provider=provider,
        hashed_password=password,
        password_set_unlicensed_at=datetime.now(UTC) if marked else None,
    )
    assert await sso_helpers.password_is_idp_managed(object(), user) is managed  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("provider", "password", "marked"),
    [("saml", None, True), ("saml", "hash", False), (None, None, False)],
    ids=["sso-only", "hybrid", "local"],
)
def test_only_a_password_given_to_an_sso_only_account_is_marked(provider, password, marked):
    user = SimpleNamespace(sso_provider=provider, hashed_password=password, password_set_unlicensed_at=None)
    sso_helpers.note_password_set(user)  # type: ignore[arg-type]
    assert (user.password_set_unlicensed_at is not None) is marked


@pytest.mark.asyncio
@pytest.mark.parametrize("licensed", [True, False])
async def test_a_password_given_without_a_licence_signs_in_only_while_unlicensed(monkeypatch, licensed):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    _licence(monkeypatch, licensed)
    user = SimpleNamespace(
        sso_provider="saml", hashed_password="hash", password_set_unlicensed_at=datetime.now(UTC), is_active=True
    )

    class _PastTheCheckError(Exception):
        pass

    def _past(_user):
        raise _PastTheCheckError

    monkeypatch.setattr(auth, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(sso_helpers, "get_sso_config", AsyncMock(return_value=SimpleNamespace(local_auth_enabled=True)))
    monkeypatch.setattr(auth, "verify_password_async", AsyncMock(return_value=True))
    monkeypatch.setattr("app.services.mfa.challenge_required", _past)

    attempt = auth.login(auth.LoginRequest(email="a@example.com", password="pw"), request=None, db=_Db(user))  # type: ignore[arg-type]
    if licensed:
        with pytest.raises(HTTPException) as refused:
            await attempt
        assert refused.value.status_code == 401
        return
    with pytest.raises(_PastTheCheckError):
        await attempt


def test_every_password_sign_in_refuses_a_password_the_identity_provider_manages():
    """auth.login and the MCP authorize page: the two places a password signs in."""
    root = Path(auth.__file__).parent
    for name in ("auth.py", "mcp_oauth.py"):
        source = (root / name).read_text()
        assert "verify_password_async(" in source
        assert "await password_is_idp_managed(db, user)" in source, name


@pytest.mark.asyncio
async def test_a_licence_that_cannot_be_read_keeps_the_stored_sign_in_configuration(monkeypatch):
    async def _unreadable(_db):
        raise RuntimeError("licence check failed")

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _unreadable)
    cfg = await sso_helpers.get_sso_config(_Db(_row()))  # type: ignore[arg-type]
    assert (cfg.saml_enabled, cfg.local_auth_enabled) == (True, False)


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


@pytest.mark.asyncio
async def test_without_a_licence_no_sign_in_route_serves_a_stored_provider(monkeypatch):
    """The whole path, from the stored row to each route: nothing reads it around the licence."""
    _licence(monkeypatch, False)
    db = _Db(_row())
    for call in (
        auth_sso.oidc_login(db=db),
        auth_sso.oidc_callback(request=None, code="code", db=db),
        auth_sso.saml_login(db=db),
        auth_sso.saml_acs(request=None, db=db),
        auth_sso.saml_metadata(db=db),
    ):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 404
    offered = await auth.auth_config(db=db)
    assert (offered.oidc_enabled, offered.saml_enabled, offered.local_enabled) == (False, False, True)


def test_the_stored_configuration_is_read_only_where_the_licence_is_applied():
    """A new reader goes through ``get_sso_config()`` or ``row_in_force()``, never the row itself."""
    app = Path(__file__).resolve().parents[1] / "app"
    readers = {
        path.relative_to(app).as_posix()
        for path in app.rglob("*.py")
        if "models" not in path.relative_to(app).parts
        and re.search(r"from app\.models(\.sso_config)? import [^\n]*\bSSOConfig\b", path.read_text(encoding="utf-8"))
    }
    assert readers == {
        "api/v1/security_audit.py",
        "api/v1/settings_sso.py",
        "core/sso_helpers.py",
        "services/vault/usage.py",
    }


@pytest.mark.asyncio
async def test_a_licence_that_cannot_be_read_costs_the_sso_checks_only(monkeypatch):
    from sqlalchemy.exc import ProgrammingError

    async def _fails(_db):
        raise ProgrammingError("SELECT", None, Exception("no such column"))

    class _Savepoints(_Db):
        def begin_nested(self):
            return _Savepoint()

    class _Savepoint:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _fails)
    assert await security_audit._load_sso_row(_Savepoints(_row())) is security_audit.UNREADABLE_ROW  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "password", "sso_only"), [("oidc", None, True), ("oidc", "hash", False), (None, "hash", False)]
)
async def test_forgot_password_answers_alike_however_the_account_signs_in(monkeypatch, provider, password, sso_only):
    """The licence is read in the background task, never on the request path."""

    async def _unread(_db):
        raise AssertionError("the request path read the licence")

    async def _no_rate_limit(*_a, **_kw):
        return None

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _unread)
    monkeypatch.setattr(auth, "enforce_rate_limit", _no_rate_limit)
    user = SimpleNamespace(
        id="u1",
        email="a@example.com",
        is_active=True,
        sso_provider=provider,
        hashed_password=password,
        password_set_unlicensed_at=None,
    )
    tasks: list[tuple] = []
    background = SimpleNamespace(add_task=lambda *args, **kwargs: tasks.append((args, kwargs)))

    answer = await auth.forgot_password(
        body=auth.ForgotPasswordRequest(email="a@example.com"),
        request=SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={}),
        background=background,
        db=_Db(user),
    )

    assert answer["status"] == "ok"
    assert tasks == [((auth._dispatch_password_reset, "u1", "a@example.com"), {"sso_only": sso_only})]


@pytest.mark.asyncio
@pytest.mark.parametrize(("licensed", "sent"), [(True, False), (False, True)])
async def test_the_reset_task_sends_no_link_to_an_identity_provider_account(monkeypatch, licensed, sent):
    _licence(monkeypatch, licensed)
    user = SimpleNamespace(sso_provider="oidc", hashed_password=None)

    class _Session:
        async def __aenter__(self):
            return SimpleNamespace(get=self._get)

        async def __aexit__(self, *_exc):
            return False

        @staticmethod
        async def _get(_model, _id):
            return user

    minted: list[str] = []

    async def _create(**kwargs):
        minted.append(kwargs["email"])
        return "token", None

    monkeypatch.setattr(auth, "async_session", _Session)
    monkeypatch.setattr(auth.token_store, "create_password_reset", _create)
    monkeypatch.setattr("app.services.email.is_email_configured", lambda: False)
    monkeypatch.setattr(auth.settings, "debug", True)

    await auth._dispatch_password_reset("u1", "a@example.com", sso_only=True)  # type: ignore[arg-type]

    assert (minted == ["a@example.com"]) is sent


def _scim_request(raw: str) -> SimpleNamespace:
    return SimpleNamespace(headers={"authorization": f"Bearer {raw}"}, client=SimpleNamespace(host="127.0.0.1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("licensed", [True, False])
async def test_without_a_licence_scim_refuses_a_valid_token(monkeypatch, licensed):
    from unittest.mock import AsyncMock

    from app.api.v1 import scim
    from app.models.scim_token import SCIM_TOKEN_PREFIX, ScimToken
    from app.services.scim import ScimError

    _licence(monkeypatch, licensed)
    token = ScimToken(name="Entra", token_hash="h", token_prefix="scim-x")

    class _Stamp:
        async def __aenter__(self):
            return SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(scim, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr("app.core.database.async_session", _Stamp)

    request = _scim_request(SCIM_TOKEN_PREFIX + "raw")
    if licensed:
        assert await scim.require_scim_token(request, db=_Db(token)) is token  # type: ignore[arg-type]
        return
    with pytest.raises(ScimError) as refused:
        await scim.require_scim_token(request, db=_Db(token))  # type: ignore[arg-type]
    assert refused.value.status == 403


@pytest.mark.asyncio
async def test_an_unknown_scim_token_is_refused_before_the_licence_is_read(monkeypatch):
    """A caller without a valid token learns nothing about the licence."""
    from app.api.v1 import scim
    from app.models.scim_token import SCIM_TOKEN_PREFIX
    from app.services.scim import ScimError

    async def _unread(_db):
        raise AssertionError("the licence was read for an unknown token")

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _unread)
    with pytest.raises(ScimError) as refused:
        await scim.require_scim_token(_scim_request(SCIM_TOKEN_PREFIX + "nope"), db=_Db(None))  # type: ignore[arg-type]
    assert refused.value.status == 401


@pytest.mark.parametrize(
    ("method", "path", "gated"),
    [("POST", "", True), ("GET", "", False), ("GET", "/activity", False), ("DELETE", "/{token_id}", False)],
)
def test_a_scim_token_is_generated_only_with_a_licence_and_revoked_without_one(method, path, gated):
    from app.api.v1 import scim

    routes = [route for route in scim.tokens_router.routes if route.path == path and method in route.methods]
    assert len(routes) == 1
    calls = {dependency.call for dependency in routes[0].dependant.dependencies}
    assert (require_agentic_ai_licensed in calls) is gated


_SCIM_DEPROVISIONING_ROUTES = {
    ("GET", "/Users"),
    ("GET", "/Users/{user_id}"),
    ("PUT", "/Users/{user_id}"),
    ("PATCH", "/Users/{user_id}"),
    ("DELETE", "/Users/{user_id}"),
}


def test_without_a_licence_scim_serves_only_what_deprovisioning_needs():
    """Reading, deactivating and deleting accounts; every other /v2 route needs a licence."""
    from app.api.v1 import scim

    seen = set()
    for route in scim.scim_router.routes:
        calls = {dependency.call for dependency in route.dependant.dependencies}
        for method in route.methods:
            deprovisioning = (method, route.path) in _SCIM_DEPROVISIONING_ROUTES
            seen.add((method, route.path))
            assert (scim.require_scim_deprovisioning_token in calls) is deprovisioning, (method, route.path)
            assert (scim.require_scim_token in calls) is not deprovisioning, (method, route.path)
    assert seen >= _SCIM_DEPROVISIONING_ROUTES


@pytest.mark.asyncio
async def test_a_deprovisioning_call_is_served_without_a_licence_and_still_needs_a_valid_token(monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.v1 import scim
    from app.models.scim_token import SCIM_TOKEN_PREFIX, ScimToken
    from app.services.scim import ScimError

    _licence(monkeypatch, False)
    token = ScimToken(name="Entra", token_hash="h", token_prefix="scim-x")

    class _Stamp:
        async def __aenter__(self):
            return SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(scim, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr("app.core.database.async_session", _Stamp)

    request = _scim_request(SCIM_TOKEN_PREFIX + "raw")
    assert await scim.require_scim_deprovisioning_token(request, db=_Db(token)) is token  # type: ignore[arg-type]
    with pytest.raises(ScimError) as refused:
        await scim.require_scim_deprovisioning_token(request, db=_Db(None))  # type: ignore[arg-type]
    assert refused.value.status == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("licensed", "asked", "applied"),
    [
        (False, {"active": False}, True),
        # Entra batches every pending change with the deactivation: applied
        # whole, neither refused (the deactivation with it) nor dropped.
        (False, {"active": False, "title": "CEO", "title_set": True}, True),
        (False, {"active": True}, False),
        (False, {"title": "CEO", "title_set": True}, False),
        (True, {"active": True, "title": "CEO", "title_set": True}, True),
    ],
    ids=[
        "unlicensed-deactivation",
        "unlicensed-deactivation-with-changes",
        "unlicensed-reactivation",
        "unlicensed-update",
        "licensed-everything",
    ],
)
async def test_without_a_licence_a_user_write_is_only_a_deactivation(monkeypatch, licensed, asked, applied):
    from unittest.mock import AsyncMock

    from app.api.v1 import scim
    from app.services import scim as s

    _licence(monkeypatch, licensed)
    written: list[s.UserChanges] = []

    async def _apply(_db, _user, changes, _token):
        written.append(changes)
        return [], None

    monkeypatch.setattr(scim, "_apply_user", _apply)
    monkeypatch.setattr(scim, "_commit_user", AsyncMock())
    monkeypatch.setattr(scim, "_base", lambda _request: "https://one.example/api/v1/scim/v2")
    monkeypatch.setattr(s, "user_resource", lambda _user, _base: {})

    write = scim._write_user(None, None, None, None, s.UserChanges(**asked))  # type: ignore[arg-type]
    if not applied:
        with pytest.raises(s.ScimError) as refused:
            await write
        assert refused.value.status == 403
        assert written == []
        return
    await write
    assert written == [s.UserChanges(**asked)]


@pytest.mark.asyncio
async def test_a_refused_scim_call_is_still_rate_limited_and_stamped(monkeypatch):
    from unittest.mock import AsyncMock

    from app.api.v1 import scim
    from app.models.scim_token import SCIM_TOKEN_PREFIX, ScimToken
    from app.services.scim import ScimError

    _licence(monkeypatch, False)
    stamped = AsyncMock()

    class _Stamp:
        async def __aenter__(self):
            return SimpleNamespace(execute=stamped, commit=AsyncMock())

        async def __aexit__(self, *_exc):
            return False

    limited = AsyncMock()
    monkeypatch.setattr(scim, "enforce_rate_limit", limited)
    monkeypatch.setattr("app.core.database.async_session", _Stamp)
    token = ScimToken(name="Entra", token_hash="h", token_prefix="scim-x")
    with pytest.raises(ScimError) as refused:
        await scim.require_scim_token(_scim_request(SCIM_TOKEN_PREFIX + "raw"), db=_Db(token))  # type: ignore[arg-type]
    assert refused.value.status == 403
    limited.assert_awaited_once()
    stamped.assert_awaited_once()


# ---------------------------------------------------------------------------
# The banner administrators see while the license ends soon
# ---------------------------------------------------------------------------


def test_a_license_ends_after_its_grace_unless_it_is_short_lived():
    from datetime import UTC, datetime

    from app.enterprise.licensing import (LICENSE_GRACE, LicenseInfo,
                                          license_end)

    expiry = datetime(2027, 1, 1, tzinfo=UTC)
    assert license_end(LicenseInfo(license_type="standard", license_expiration_date=expiry)) == expiry + LICENSE_GRACE
    assert license_end(LicenseInfo(license_type="trial", license_expiration_date=expiry)) == expiry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("validated", "connected_ee", "copilot", "ends"),
    [
        (True, False, False, True),
        (False, False, False, False),
        # A connected platform keeps the platform licensed past this license.
        (True, True, False, False),
        # Copilot mode reads the license alone.
        (True, True, True, True),
    ],
)
async def test_the_edition_ends_with_the_license_only_when_that_license_alone_holds_it(
    monkeypatch, validated, connected_ee, copilot, ends
):
    from datetime import UTC, datetime

    from app.api.v1 import platform
    from app.enterprise.licensing import LICENSE_GRACE, XTMLicenseInfo

    expiry = datetime(2027, 1, 1, tzinfo=UTC)
    info = XTMLicenseInfo(license_validated=validated, license_type="standard", license_expiration_date=expiry)
    asked: list[object] = []

    async def _status(_db, xtm_info=None):
        asked.append(xtm_info)
        return (connected_ee, 1)

    monkeypatch.setattr(platform, "_load_ps", AsyncMock(return_value=None))
    monkeypatch.setattr(platform, "resolve_xtm_license", lambda _ps: info)
    monkeypatch.setattr(platform, "ee_platform_status", _status)
    monkeypatch.setattr(type(platform.settings), "is_copilot_like", property(lambda _self: copilot))

    assert await platform.enterprise_edition_end(object()) == (expiry + LICENSE_GRACE if ends else None)  # type: ignore[arg-type]
    # The connected platforms are read without the license's sub-licenses.
    assert all(x is None for x in asked)


class _NoticeDb:
    """The SSO configuration, then the first SCIM token not revoked."""

    def __init__(self, row, token):
        self._answers = [
            SimpleNamespace(scalar_one_or_none=lambda: row),
            SimpleNamespace(first=lambda: token),
        ]

    async def execute(self, _statement):
        return self._answers.pop(0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("days_left", "row", "token", "expected"),
    [
        (10, _row(), None, (True, False)),
        (10, _row(oidc_enabled=False, saml_enabled=False, local_auth_enabled=True), ("t",), (False, True)),
        (10, None, ("t",), (False, True)),
        # Nothing the license keeps on is in use: nothing to say.
        (10, _row(oidc_enabled=False, saml_enabled=False, local_auth_enabled=True), None, None),
        # Further than the notice window: not yet.
        (40, _row(), ("t",), None),
    ],
)
async def test_administrators_are_told_what_stops_when_the_license_ends(monkeypatch, days_left, row, token, expected):
    from datetime import UTC, datetime, timedelta

    ends_at = datetime.now(UTC) + timedelta(days=days_left)
    monkeypatch.setattr("app.api.v1.platform.enterprise_edition_end", AsyncMock(return_value=ends_at))

    notice = await sso_helpers.license_end_notice(_NoticeDb(row, token))  # type: ignore[arg-type]

    assert (None if notice is None else (notice.sso, notice.scim)) == expected
    if notice is not None:
        assert notice.ends_at == ends_at


@pytest.mark.asyncio
async def test_no_license_end_means_no_notice(monkeypatch):
    monkeypatch.setattr("app.api.v1.platform.enterprise_edition_end", AsyncMock(return_value=None))
    assert await sso_helpers.license_end_notice(_NoticeDb(_row(), ("t",))) is None  # type: ignore[arg-type]


def test_the_license_notice_is_for_administrators_only():
    from app.api.deps import require_admin

    route = next(r for r in settings_sso.router.routes if getattr(r, "path", None) == "/sso/license-notice")
    assert require_admin in [d.call for d in route.dependant.dependencies]  # type: ignore[attr-defined]
