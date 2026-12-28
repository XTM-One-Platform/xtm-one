# SPDX-License-Identifier: Apache-2.0

"""Signing out ends the session on the server: that session, and nothing else."""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.deps import resolve_session_jwt
from app.api.v1 import auth
from app.core import security_options as so
from app.core import sessions
from app.core.security import create_access_token, decode_access_token
from tests.test_session_timeout import _account, _FakeRedis, _UserLookup

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _options():
    so.publish_stored({})
    yield
    so.publish_stored({})


@pytest.fixture
def redis(monkeypatch) -> _FakeRedis:
    fake = _FakeRedis()

    async def _client():
        return fake

    monkeypatch.setattr("app.core.redis.redis_client", _client)
    monkeypatch.setattr(sessions, "_last_unenforced_warning", None)
    monkeypatch.setattr(sessions, "_redis_unreachable_until", 0.0)
    return fake


@pytest.fixture
def audited(monkeypatch) -> AsyncMock:
    log = AsyncMock()
    monkeypatch.setattr(auth, "log_audit", log)
    return log


async def _sign_out(token: str, account) -> None:
    user = await resolve_session_jwt(token, _UserLookup(account))
    user.full_name = "Ada"
    await auth.logout(request=SimpleNamespace(), user=user, db=SimpleNamespace(commit=AsyncMock()))


async def _refusal(token: str, account) -> tuple[int, str]:
    with pytest.raises(HTTPException) as exc:
        await resolve_session_jwt(token, _UserLookup(account))
    return exc.value.status_code, exc.value.detail["reason"]


async def test_a_session_works_until_it_is_signed_out(redis, audited):
    account = _account()
    token = create_access_token(str(account.id))
    assert await resolve_session_jwt(token, _UserLookup(account)) is account
    await _sign_out(token, account)
    assert await _refusal(token, account) == (401, "signed_out")
    assert audited.await_args.kwargs["action"] == "logout"


async def test_the_other_sessions_of_the_person_go_on(redis, audited):
    account = _account()
    here, elsewhere = create_access_token(str(account.id)), create_access_token(str(account.id))
    await _sign_out(here, account)
    assert await resolve_session_jwt(elsewhere, _UserLookup(account)) is account
    # Signing in again opens a session of its own.
    assert await resolve_session_jwt(create_access_token(str(account.id)), _UserLookup(account)) is account


async def test_the_desktop_session_opened_from_this_browser_goes_on(redis, audited):
    account = _account()
    browser = create_access_token(str(account.id))
    claims = decode_access_token(browser)
    # What the Desktop handoff carries on: the sign-in time and the expiry, no session id.
    desktop = create_access_token(str(account.id), continues={"auth_time": claims["auth_time"], "exp": claims["exp"]})
    await _sign_out(browser, account)
    assert await resolve_session_jwt(desktop, _UserLookup(account)) is account


async def test_an_impersonation_ends_with_the_session_it_was_started_from(redis, audited):
    admin, target = _account(), _account()
    token = create_access_token(str(admin.id))
    impersonation = create_access_token(
        str(target.id), extra={"impersonated_by": str(admin.id)}, continues=decode_access_token(token)
    )
    assert await resolve_session_jwt(impersonation, _UserLookup(target)) is target
    await _sign_out(token, admin)
    assert await _refusal(impersonation, target) == (401, "signed_out")


async def test_an_open_stream_ends_at_its_next_check(redis, audited):
    account = _account()
    token = create_access_token(str(account.id))
    session = await sessions.verify_session(decode_access_token(token), token)
    await _sign_out(token, account)
    with pytest.raises(sessions.SessionEndedError) as exc:
        await sessions.recheck_session(session)
    assert exc.value.reason == "signed_out"


async def test_the_mcp_consent_page_refuses_a_signed_out_session(redis, audited):
    from app.api.v1.mcp_oauth import _resolve_session_user

    account = _account()
    token = create_access_token(str(account.id))
    await _sign_out(token, account)
    with pytest.raises(HTTPException) as exc:
        await _resolve_session_user(SimpleNamespace(headers={"Authorization": f"Bearer {token}"}), _UserLookup(account))
    assert exc.value.status_code == 401


async def test_a_token_issued_before_sessions_had_an_id_is_signed_out_alone(redis):
    now = int(time.time())
    claims = {"sub": str(uuid.uuid4()), "iat": now, "exp": now + 3600}
    await sessions.end_session(await sessions.verify_session(claims, "older-token"))
    with pytest.raises(sessions.SessionEndedError):
        await sessions.verify_session(claims, "older-token")
    await sessions.verify_session(claims, "another-older-token")


async def test_the_sign_out_is_kept_as_long_as_the_token_could_last(redis):
    now = int(time.time())
    claims = {"sid": "s-1", "auth_time": now, "iat": now, "exp": now + 3600}
    await sessions.end_session(await sessions.verify_session(claims, "t", now=now), now=now)
    assert redis.ttl["session:ended:s-1"] >= 3600


async def test_without_redis_sessions_and_sign_outs_go_on(redis, audited):
    redis.broken = True
    account = _account()
    token = create_access_token(str(account.id))
    assert await resolve_session_jwt(token, _UserLookup(account)) is account
    await _sign_out(token, account)  # no error for the browser, which forgets the session
    audited.assert_not_awaited()
    assert await resolve_session_jwt(token, _UserLookup(account)) is account


async def test_a_credential_that_is_not_a_web_session_is_untouched(redis, audited):
    await auth.logout(request=SimpleNamespace(), user=SimpleNamespace(id=uuid.uuid4()), db=SimpleNamespace())
    assert redis.store == {}
    audited.assert_not_awaited()
