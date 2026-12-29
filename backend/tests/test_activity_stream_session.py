"""The activity stream authenticates a session token under the REST rules.

``/activity/stream`` reads its token itself: from the ``Authorization`` header,
like every other API request, or from the ``token`` parameter of a tab opened
before the upgrade, for one release. Both resolve through
``deps.resolve_session_jwt``, the resolver the REST dependency uses, so every
outcome below is REST's own, whichever way the token came.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api import deps
from app.api.v1 import activity as activity_module
from app.core.database import get_db
from app.core.sessions import SessionEndedError

# Within the session lifetime: a token issued then is still a session.
_CHANGED = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
_CHANGED_TS = int(_CHANGED.timestamp())


def _db_answering(account) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = account
    db.execute = AsyncMock(return_value=result)
    return db


def _account(*, is_active: bool = True, password_changed_at: datetime | None = None):
    return SimpleNamespace(id=uuid.uuid4(), is_active=is_active, password_changed_at=password_changed_at)


# How the token is sent: the header, or the parameter kept for one release.
_both_forms = pytest.mark.parametrize("form", ["header", "parameter"])


def _call_stream(form: str, account):
    """Call the real route with the token ``tok`` sent as *form*."""
    request = MagicMock()
    request.headers = {"authorization": "Bearer tok"} if form == "header" else {}
    token = "tok" if form == "parameter" else None
    return activity_module.activity_stream(request, token=token, db=_db_answering(account))


def _open_stream(monkeypatch, form, payload, account):
    """Call the real route with *payload* as the decoded token, up to the stream."""
    monkeypatch.setattr(deps, "decode_access_token", lambda _t: payload)
    monkeypatch.setattr(activity_module, "release_db_connection_before_loop", AsyncMock())
    return _call_stream(form, account)


@_both_forms
@pytest.mark.parametrize(
    ("payload_extra", "account", "detail"),
    [
        ({"iat": _CHANGED_TS - 1}, _account(password_changed_at=_CHANGED), "Session expired, please sign in again"),
        ({}, _account(password_changed_at=_CHANGED), "Session expired, please sign in again"),
        ({"iat": _CHANGED_TS}, _account(is_active=False), "User not found"),
        ({"iat": _CHANGED_TS}, None, "User not found"),
        ({"iat": _CHANGED_TS, "type": "a2a_partner"}, _account(), "Invalid token"),
        ({"iat": _CHANGED_TS, "scope": "mfa"}, _account(), "Invalid token"),
    ],
    ids=[
        "issued-before-the-password-change",
        "no-iat-after-a-password-change",
        "deactivated",
        "account-gone",
        "confined-type",
        "confined-scope",
    ],
)
async def test_the_stream_refuses_what_rest_refuses(monkeypatch, form, payload_extra, account, detail):
    payload = {"sub": str(uuid.uuid4()), **payload_extra}

    with pytest.raises(HTTPException) as stream_exc:
        await _open_stream(monkeypatch, form, payload, account)
    with pytest.raises(HTTPException) as rest_exc:
        await deps.get_current_user_ungated(credentials=SimpleNamespace(credentials="tok"), db=_db_answering(account))

    assert stream_exc.value.status_code == rest_exc.value.status_code == 401
    assert stream_exc.value.detail == rest_exc.value.detail == detail


@_both_forms
@pytest.mark.parametrize("reason", ["signed_out", "idle", "lifetime"])
async def test_an_ended_session_is_refused_like_rest(monkeypatch, form, reason):
    async def _ended(_payload, _token):
        raise SessionEndedError(reason)

    monkeypatch.setattr(deps, "verify_session", _ended)

    with pytest.raises(HTTPException) as stream_exc:
        await _open_stream(monkeypatch, form, {"sub": str(uuid.uuid4())}, _account())
    with pytest.raises(HTTPException) as rest_exc:
        await deps.get_current_user_ungated(
            credentials=SimpleNamespace(credentials="tok"), db=_db_answering(_account())
        )

    assert stream_exc.value.status_code == rest_exc.value.status_code == 401
    assert stream_exc.value.detail == rest_exc.value.detail


@_both_forms
async def test_a_locked_session_is_refused(monkeypatch, form):
    async def _locked(_db, _user):
        raise HTTPException(status_code=423, detail="Locked")

    monkeypatch.setattr("app.services.app_lock.enforce", _locked)
    account = _account()

    with pytest.raises(HTTPException) as exc:
        await _open_stream(monkeypatch, form, {"sub": str(account.id), "iat": _CHANGED_TS}, account)

    assert exc.value.status_code == 423


@_both_forms
async def test_an_undecodable_token_is_refused_like_rest(monkeypatch, form):
    def _expired(_token):
        raise ValueError("Signature has expired")

    monkeypatch.setattr(deps, "decode_access_token", _expired)

    with pytest.raises(HTTPException) as exc:
        await _call_stream(form, None)

    assert exc.value.status_code == 401
    assert exc.value.detail == "Invalid token"


@_both_forms
async def test_a_token_issued_at_the_password_change_still_streams(monkeypatch, form):
    account = _account(password_changed_at=_CHANGED)

    response = await _open_stream(monkeypatch, form, {"sub": str(account.id), "iat": _CHANGED_TS}, account)

    assert response.media_type == "text/event-stream"


def _stream_client(monkeypatch) -> tuple[httpx.AsyncClient, list[str]]:
    """The real route over HTTP; the token it resolves is recorded, then refused."""
    resolved: list[str] = []

    async def _resolve(token, _db):
        resolved.append(token)
        raise HTTPException(status_code=401, detail="Invalid token")

    monkeypatch.setattr(activity_module, "resolve_session_jwt", _resolve)
    app = FastAPI()
    app.include_router(activity_module.router, prefix="/api/v1/activity")
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, resolved


async def test_the_stream_reads_the_session_token_from_the_authorization_header(monkeypatch):
    client, resolved = _stream_client(monkeypatch)
    async with client:
        response = await client.get("/api/v1/activity/stream", headers={"Authorization": "Bearer header-token"})

    assert response.status_code == 401
    assert resolved == ["header-token"]


async def test_the_stream_still_reads_the_token_parameter_of_a_tab_opened_before(monkeypatch):
    client, resolved = _stream_client(monkeypatch)
    async with client:
        await client.get("/api/v1/activity/stream", params={"token": "parameter-token"})

    assert resolved == ["parameter-token"]


async def test_the_header_wins_when_both_are_sent(monkeypatch):
    client, resolved = _stream_client(monkeypatch)
    async with client:
        response = await client.get(
            "/api/v1/activity/stream",
            params={"token": "parameter-token"},
            headers={"Authorization": "Bearer header-token"},
        )

    # The header's refusal stands: the parameter is not tried after it.
    assert response.status_code == 401
    assert resolved == ["header-token"]


async def test_the_stream_refuses_a_request_without_a_token(monkeypatch):
    client, resolved = _stream_client(monkeypatch)
    async with client:
        response = await client.get("/api/v1/activity/stream")

    assert response.status_code == 401
    assert response.json()["detail"] == "Missing token"
    assert resolved == []


async def test_the_stream_reads_the_bearer_scheme_in_any_case(monkeypatch):
    client, resolved = _stream_client(monkeypatch)
    async with client:
        await client.get("/api/v1/activity/stream", headers={"Authorization": "bearer lower-token"})
        await client.get("/api/v1/activity/stream", headers={"Authorization": "BEARER upper-token"})

    assert resolved == ["lower-token", "upper-token"]
