"""Each person's own API key on a shared ``api_key`` integration (#4714).

``PUT /integrations/{id}/my-credential`` stores the caller's key on their own
credential, refuses the holder of the integration's key and an OAuth one, and
the tool funnel's resolver then acts with that key for that person only.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import app.api.v1.integrations as integrations_api
import app.services.integration_user_credentials as user_credentials
import pytest
from app.api.v1.schemas.integration import MyCredentialRequest
from app.core.security import decrypt_value
from app.models.integration_user_credential import IntegrationUserCredential
from fastapi import HTTPException
from tests.integration_credential_fakes import (COLLEAGUE_ID, OWNER_ID,
                                                make_integration)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.committed = False

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.committed = True


def _shared_key(**overrides: Any) -> Any:
    fields = {
        "auth_type": "api_key",
        "credential_mode": "per_user",
        "shared_user_ids": [str(COLLEAGUE_ID)],
        "api_key_enc": "enc-owner-key",
    }
    fields.update(overrides)
    return make_integration(**fields)


@pytest.fixture
def _wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"audits": [], "credential": None}

    async def _visible(_db: Any, _iid: Any, _uid: Any) -> Any:
        return seen["integration"]

    async def _no_credential(_db: Any, _iid: Any, _uid: Any) -> Any:
        return seen["credential"]

    async def _audit(_db: Any, **kw: Any) -> None:
        seen["audits"].append(kw)

    monkeypatch.setattr(integrations_api, "visible_per_user_integration", _visible)
    monkeypatch.setattr(user_credentials, "get_user_credential", _no_credential)
    monkeypatch.setattr(integrations_api, "log_audit", _audit)
    return seen


async def _put(integration: Any, user_id: uuid.UUID, wired: dict[str, Any], key: str = "  my-key  ") -> _Db:
    wired["integration"] = integration
    db = _Db()
    await integrations_api.put_my_credential(
        str(integration.id),
        MyCredentialRequest(api_key=key),
        request=SimpleNamespace(),  # type: ignore[arg-type]
        user=SimpleNamespace(id=user_id, role="user", is_admin=False),  # type: ignore[arg-type]
        db=db,  # type: ignore[arg-type]
    )
    return db


async def test_a_person_saves_their_own_key_and_it_is_never_the_owner_s(_wired: dict[str, Any]) -> None:
    integration = _shared_key()
    db = await _put(integration, COLLEAGUE_ID, _wired)

    (credential,) = db.added
    assert isinstance(credential, IntegrationUserCredential)
    assert credential.user_id == COLLEAGUE_ID and credential.status == "connected"
    assert credential.api_key_enc is not None
    assert decrypt_value(credential.api_key_enc) == "my-key"
    assert integration.api_key_enc == "enc-owner-key"
    assert db.committed
    (audit,) = _wired["audits"]
    assert audit["details"] == {"credential": "own_account"} and "my-key" not in str(audit)


async def test_saving_again_replaces_the_person_s_key(_wired: dict[str, Any]) -> None:
    integration = _shared_key()
    existing = IntegrationUserCredential(
        id=uuid.uuid4(), integration_id=integration.id, user_id=COLLEAGUE_ID, integration=integration, status="error"
    )
    _wired["credential"] = existing
    db = await _put(integration, COLLEAGUE_ID, _wired, key="second")

    assert db.added == []
    assert existing.api_key_enc is not None
    assert (decrypt_value(existing.api_key_enc), existing.status) == ("second", "connected")


async def test_the_key_holder_and_an_oauth_integration_are_refused(_wired: dict[str, Any]) -> None:
    with pytest.raises(HTTPException) as holder:
        await _put(_shared_key(), OWNER_ID, _wired)
    assert holder.value.status_code == 400

    with pytest.raises(HTTPException) as oauth:
        await _put(_shared_key(auth_type="oauth", api_key_enc=None), COLLEAGUE_ID, _wired)
    assert oauth.value.status_code == 400
    assert _wired["audits"] == []


async def test_the_resolver_acts_with_the_person_s_key_and_never_the_holder_s(monkeypatch: pytest.MonkeyPatch) -> None:
    integration = _shared_key()
    own = IntegrationUserCredential(
        id=uuid.uuid4(), integration_id=integration.id, user_id=COLLEAGUE_ID, integration=integration
    )
    user_credentials.store_api_key(own, "colleague-key")

    async def _get(_db: Any, _iid: Any, uid: Any) -> Any:
        return own if uid == COLLEAGUE_ID else None

    async def _visible(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(user_credentials, "get_user_credential", _get)
    monkeypatch.setattr(user_credentials, "_visible_to", _visible)

    assert await user_credentials.resolve_token_holder(None, integration, COLLEAGUE_ID) is own  # type: ignore[arg-type]
    assert await user_credentials.resolve_token_holder(None, integration, OWNER_ID) is integration  # type: ignore[arg-type]
    assert await user_credentials.resolve_token_holder(None, integration, uuid.uuid4()) is None  # type: ignore[arg-type]


def test_the_request_refuses_a_blank_key() -> None:
    with pytest.raises(ValueError):
        MyCredentialRequest(api_key="   ")
