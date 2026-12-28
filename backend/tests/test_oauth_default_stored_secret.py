"""Editing one field of an OAuth default keeps every other stored value.

The Settings > Integrations > OAuth Defaults form cannot read a stored value, so it sends
only what the administrator typed: on a stored default the upsert keeps a field left out
or blank (client id, client secret, each extra field), and removes an extra field only
when it is named in ``remove_extra_keys``. A secret sent back as the mask is kept too, the
rule of an integration update.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import settings as settings_api
from app.api.v1.integrations import EXTRA_CONFIG_MASK
from app.api.v1.schemas.settings import OAuthDefaultRequest
from app.core.security import decrypt_value, encrypt_value
from app.models.oauth_default import OAuthDefault


def _default(**extra):
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        provider="slack",
        client_id_enc=encrypt_value("client-id"),
        client_secret_enc=encrypt_value("client-secret"),
        extra_config_enc=encrypt_value(json.dumps(extra)) if extra else None,
        created_at=now,
        updated_at=now,
    )


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def scalars(self):
        return self

    def all(self):
        return [] if self._row is None else [self._row]


class _Db:
    def __init__(self, row):
        self.row = row

    async def execute(self, statement):
        # No integration is on the app here (test_oauth_default_sync_postgres.py has them).
        return _Result(self.row if statement.column_descriptions[0]["entity"] is OAuthDefault else None)

    def add(self, row):
        self.row = row

    async def flush(self):
        if getattr(self.row, "id", None) is None:
            self.row.id = uuid.uuid4()
        now = datetime.now(UTC)
        self.row.created_at = getattr(self.row, "created_at", None) or now
        self.row.updated_at = now

    async def commit(self):
        return None


@pytest.fixture(autouse=True)
def audits(monkeypatch):
    entries: list[dict] = []

    async def _log_audit(_db, **kwargs):
        entries.append(kwargs)

    monkeypatch.setattr(settings_api, "log_audit", _log_audit)
    return entries


def _save(db, **fields):
    body = OAuthDefaultRequest(provider="slack", **fields)
    return asyncio.run(settings_api.upsert_oauth_default(body, request=None, user=SimpleNamespace(), db=db))


def _stored(row) -> dict:
    return json.loads(decrypt_value(row.extra_config_enc)) if row.extra_config_enc else {}


def _credentials(row) -> tuple[str, str]:
    return decrypt_value(row.client_id_enc), decrypt_value(row.client_secret_enc)


@pytest.mark.parametrize("extra", [{}, {"tenant_id": "t-1"}])
def test_the_webhook_secret_is_saved_alone(audits, extra):
    db = _Db(_default(**extra))
    before = (db.row.client_id_enc, db.row.client_secret_enc)
    response = _save(db, extra_config={"webhook_secret": "signing-secret"})
    assert (db.row.client_id_enc, db.row.client_secret_enc) == before
    assert _stored(db.row) == {**extra, "webhook_secret": "signing-secret"}
    assert response.stored_extra_keys == sorted([*extra, "webhook_secret"])
    assert response.stored_secret_keys == ["webhook_secret"]
    (entry,) = audits
    assert entry["details"] == {
        "provider": "slack",
        "changed_fields": ["webhook_secret"],
        "removed_fields": [],
        "integrations_updated": 0,
        "integrations_to_reauthorize": 0,
    }
    assert "signing-secret" not in str(entry)


def test_the_client_secret_is_saved_alone(audits):
    db = _Db(_default(webhook_secret="signing-secret", tenant_id="t-1"))
    _save(db, client_secret="rotated", client_id="", extra_config={"tenant_id": " "})
    assert _credentials(db.row) == ("client-id", "rotated")
    assert _stored(db.row) == {"webhook_secret": "signing-secret", "tenant_id": "t-1"}
    assert audits[0]["details"]["changed_fields"] == ["client_secret"]


def test_a_stored_vault_reference_is_kept_unread(monkeypatch):
    checked = {}

    async def _writer(_db, _user, **fields):
        checked.update(fields)

    monkeypatch.setattr("app.api.v1.schemas.vault_references.require_vault_writer", _writer)
    db = _Db(_default(webhook_secret="signing-secret"))
    db.row.client_secret_enc = reference = encrypt_value("vault://corp/apps/slack#secret")
    _save(db, client_id="other-app")
    assert checked == {"client_secret": None}
    assert decrypt_value(db.row.client_id_enc) == "other-app"
    assert db.row.client_secret_enc == reference


def test_nothing_typed_changes_and_audits_nothing(audits):
    db = _Db(_default(webhook_secret="signing-secret"))
    before = dict(vars(db.row))
    _save(db, client_id=None, client_secret="  ", extra_config={"webhook_secret": ""})
    for column in ("client_id_enc", "client_secret_enc", "extra_config_enc"):
        assert getattr(db.row, column) == before[column]
    assert audits == []


@pytest.mark.parametrize(
    "fields", [{"client_secret": "s"}, {"client_id": "i"}, {"client_id": " ", "client_secret": "s"}]
)
def test_a_new_default_needs_both_credentials(audits, fields):
    db = _Db(None)
    with pytest.raises(HTTPException) as refused:
        _save(db, **fields)
    assert refused.value.status_code == 422
    assert db.row is None and audits == []


def test_a_new_default_is_stored():
    db = _Db(None)
    response = _save(db, client_id="i", client_secret="s", extra_config={"tenant_id": "t-1", "webhook_secret": ""})
    assert _credentials(db.row) == ("i", "s")
    assert _stored(db.row) == {"tenant_id": "t-1"}
    assert response.stored_extra_keys == ["tenant_id"] and response.stored_secret_keys == []


def test_a_stored_value_is_removed_only_when_named(audits):
    db = _Db(_default(webhook_secret="signing-secret", tenant_id="t-1"))
    _save(db, remove_extra_keys=["webhook_secret", "never_stored"])
    assert _stored(db.row) == {"tenant_id": "t-1"}
    assert _credentials(db.row) == ("client-id", "client-secret")
    assert audits[0]["details"] == {
        "provider": "slack",
        "changed_fields": [],
        "removed_fields": ["webhook_secret"],
        "integrations_updated": 0,
        "integrations_to_reauthorize": 0,
    }
    _save(db, remove_extra_keys=["tenant_id"])
    assert db.row.extra_config_enc is None


def test_setting_and_removing_the_same_field_is_refused():
    db = _Db(_default(tenant_id="t-1"))
    with pytest.raises(HTTPException) as refused:
        _save(db, extra_config={"tenant_id": "t-2"}, remove_extra_keys=["tenant_id"])
    assert refused.value.status_code == 422
    assert _stored(db.row) == {"tenant_id": "t-1"}


def test_a_stored_secret_sent_back_as_the_mask_is_kept():
    db = _Db(_default(webhook_secret="signing-secret"))
    response = _save(db, extra_config={"webhook_secret": EXTRA_CONFIG_MASK})
    assert _stored(db.row) == {"webhook_secret": "signing-secret"}
    assert response.stored_secret_keys == ["webhook_secret"]


def test_a_typed_secret_replaces_the_stored_one():
    db = _Db(_default(webhook_secret="old"))
    _save(db, extra_config={"webhook_secret": "new"})
    assert _stored(db.row) == {"webhook_secret": "new"}


def test_the_mask_with_nothing_stored_is_never_stored_as_the_secret():
    db = _Db(_default())
    response = _save(db, extra_config={"webhook_secret": EXTRA_CONFIG_MASK})
    assert db.row.extra_config_enc is None
    assert response.stored_secret_keys == []


def test_a_non_secret_field_keeps_the_literal_it_was_sent():
    db = _Db(_default(tenant_id="t-1"))
    _save(db, extra_config={"tenant_id": EXTRA_CONFIG_MASK})
    assert _stored(db.row) == {"tenant_id": EXTRA_CONFIG_MASK}


def test_the_list_names_stored_fields_without_their_values():
    row = _default(webhook_secret="signing-secret", tenant_id="t-1", api_key="")
    response = settings_api._oauth_default_response(row)
    assert response.stored_extra_keys == ["tenant_id", "webhook_secret"]
    assert response.stored_secret_keys == ["webhook_secret"]
    assert "signing-secret" not in response.model_dump_json() and "t-1" not in response.model_dump_json()


def test_an_unreadable_stored_config_names_nothing_and_is_left_as_it_is():
    row = _default()
    row.extra_config_enc = "not-a-fernet-token"
    assert settings_api._oauth_default_response(row).stored_extra_keys == []
    _save(_Db(row), client_id="other-app")
    assert row.extra_config_enc == "not-a-fernet-token"
