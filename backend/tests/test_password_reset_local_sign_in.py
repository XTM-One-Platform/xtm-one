# SPDX-License-Identifier: Apache-2.0

"""Password resets while local sign-in is off: allowed by default, refused with the option."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1 import auth, security_audit, users
from app.core import sso_helpers
from app.core.config import Settings, settings
from app.models.sso_config import SSOConfig

pytestmark = pytest.mark.asyncio

WARNING = "authentication.password_reset_without_local_sign_in"
REFUSED = "authentication.password_reset_refused_without_local_sign_in"


@pytest.fixture
def local_sign_in(monkeypatch):
    def _set(enabled: bool) -> None:
        monkeypatch.setattr(
            sso_helpers, "get_sso_config", AsyncMock(return_value=SimpleNamespace(local_auth_enabled=enabled))
        )

    return _set


@pytest.fixture
def option(monkeypatch):
    def _set(enabled: bool) -> None:
        monkeypatch.setattr(settings, "password_reset_requires_local_sign_in", enabled)

    return _set


@pytest.fixture
def reset(monkeypatch):
    """The reset endpoint with an account that has a password; ``consumed`` lists the links used."""
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="a@example.com",
        full_name="Ada",
        is_active=True,
        sso_provider=None,
        hashed_password="old",
        password_set_unlicensed_at=None,
        password_changed_at=None,
    )
    consumed: list[str] = []
    data = {"user_id": str(user.id), "email": user.email}

    async def _consume(token):
        consumed.append(token)
        return data

    monkeypatch.setattr(auth, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(auth, "log_audit", AsyncMock())
    monkeypatch.setattr(auth, "_audit_password_sign_in", AsyncMock())
    monkeypatch.setattr(auth, "hash_password_async", AsyncMock(return_value="new"))
    monkeypatch.setattr(auth, "_build_token", lambda _user: "session")
    monkeypatch.setattr(auth.token_store, "consume_password_reset", _consume)
    monkeypatch.setattr(auth.token_store, "get_password_reset", AsyncMock(return_value=data))
    monkeypatch.setattr(auth.token_store, "password_reset_addressed_to", lambda _data, _user: True)
    monkeypatch.setattr("app.services.mfa.challenge_required", lambda _user: False)
    db = SimpleNamespace(get=AsyncMock(return_value=user), flush=AsyncMock(), commit=AsyncMock())

    async def _run():
        return await auth.reset_password(
            body=auth.ResetPasswordRequest(token="link", new_password="a-new-Passw0rd"),
            request=SimpleNamespace(),
            db=db,
        )

    return SimpleNamespace(run=_run, user=user, consumed=consumed, db=db)


async def test_the_option_is_off_by_default():
    assert Settings.model_fields["password_reset_requires_local_sign_in"].default is False


@pytest.mark.parametrize("local", [True, False])
async def test_by_default_a_reset_works_whether_local_sign_in_is_on_or_off(option, local_sign_in, reset, local):
    option(False)
    local_sign_in(local)
    assert (await auth.validate_password_reset("link", db=reset.db)).valid is True
    assert (await reset.run()).access_token == "session"
    assert reset.user.hashed_password == "new"


async def test_with_the_option_a_reset_still_works_while_local_sign_in_is_on(option, local_sign_in, reset):
    option(True)
    local_sign_in(True)
    assert (await reset.run()).access_token == "session"


async def test_with_the_option_a_link_is_refused_and_kept_while_local_sign_in_is_off(option, local_sign_in, reset):
    option(True)
    local_sign_in(False)
    assert (await auth.validate_password_reset("link", db=reset.db)).valid is False
    with pytest.raises(HTTPException) as exc:
        await reset.run()
    assert exc.value.status_code == 403
    assert reset.user.hashed_password == "old"
    assert reset.consumed == []


@pytest.mark.parametrize(
    ("enabled", "local", "sent"), [(False, True, True), (False, False, True), (True, True, True), (True, False, False)]
)
async def test_when_forgot_password_sends_a_link(monkeypatch, option, local_sign_in, enabled, local, sent):
    option(enabled)
    local_sign_in(local)

    class _Session:
        async def __aenter__(self):
            return SimpleNamespace()

        async def __aexit__(self, *_exc):
            return False

    create = AsyncMock(return_value=("token", None))
    monkeypatch.setattr(auth, "async_session", _Session)
    monkeypatch.setattr(auth.token_store, "create_password_reset", create)
    monkeypatch.setattr("app.services.email.is_email_configured", lambda: False)
    monkeypatch.setattr(settings, "debug", True)
    await auth._dispatch_password_reset(uuid.uuid4(), "a@example.com")
    assert create.await_count == int(sent)


@pytest.mark.parametrize(("enabled", "refused"), [(False, False), (True, True)])
async def test_an_administrator_s_reset_link(monkeypatch, option, local_sign_in, enabled, refused):
    option(enabled)
    local_sign_in(False)
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="a@example.com",
        full_name="Ada",
        sso_provider=None,
        hashed_password="old",
        password_set_unlicensed_at=None,
    )
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: user)), commit=AsyncMock()
    )
    create = AsyncMock(side_effect=RuntimeError("a link is created"))
    monkeypatch.setattr(users.token_store, "create_password_reset", create)
    expected = HTTPException if refused else RuntimeError
    with pytest.raises(expected) as exc:
        await users.send_password_reset(
            str(user.id), request=SimpleNamespace(), admin=SimpleNamespace(id=uuid.uuid4()), db=db, send_email=False
        )
    if refused:
        assert exc.value.status_code == 400
        create.assert_not_awaited()


async def _findings(**row) -> dict[str | None, security_audit.AuditFinding]:
    findings: list[security_audit.AuditFinding] = []
    await security_audit._check_password_reset_without_local_sign_in(findings, SSOConfig(oidc_enabled=True, **row))
    return {finding.id: finding for finding in findings}


async def test_the_audit_warns_and_names_the_setting(option):
    option(False)
    assert await _findings(local_auth_enabled=True) == {}
    finding = (await _findings(local_auth_enabled=False))[WARNING]
    assert finding.severity == "warning"
    assert "PASSWORD_RESET_REQUIRES_LOCAL_SIGN_IN=true" in (finding.recommendation or "")


async def test_the_audit_passes_with_the_option(option):
    option(True)
    findings = await _findings(local_auth_enabled=False)
    assert [(key, finding.severity) for key, finding in findings.items()] == [(REFUSED, "pass")]
