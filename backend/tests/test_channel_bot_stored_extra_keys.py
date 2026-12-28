"""A channel bot says which extra fields are stored, and an update names what changed.

The Settings > Integrations > Channels & Bots form cannot read a stored value, so the
response carries the names of the extra-config keys that hold one (never a value) and
the audit entry of an update names the fields it changed or removed.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.api.v1 import channel_bots as channel_bots_api
from app.api.v1.schemas.channel_bot import UpdateChannelBotRequest
from app.core.security import decrypt_json, decrypt_value, encrypt_value

EVERY_EXTRA_FIELD = [
    (provider, key)
    for provider, entry in channel_bots_api.CHANNEL_BOT_CATALOG.items()
    for key in entry.get("extra_fields") or {}
]


def _bot(provider: str = "whatsapp_bot", **extra) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.UUID(int=1),
        user_id=uuid.UUID(int=2),
        is_company_managed=True,
        provider=provider,
        name="Bot",
        status="connected",
        api_key_enc=encrypt_value("bot-token"),
        client_id_enc=None,
        client_secret_enc=None,
        extra_config_enc=encrypt_value(json.dumps(extra)) if extra else None,
        allow_anonymous=False,
        allow_private=True,
        only_mention=False,
        requires_approval=True,
        allowed_receive_channels=None,
        allowed_publish_channels=None,
        created_at=None,
        updated_at=None,
    )


class _Db:
    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.fixture
def audits(monkeypatch):
    entries: list[dict] = []

    async def _log_audit(_db, **kwargs):
        entries.append(kwargs)

    monkeypatch.setattr(channel_bots_api, "log_audit", _log_audit)
    return entries


@pytest.fixture
def save(monkeypatch, audits):
    def _save(bot, **fields):
        async def _get(*_a, **_k):
            return bot

        monkeypatch.setattr(channel_bots_api, "get_user_channel_bot", _get)
        return asyncio.run(
            channel_bots_api.update_channel_bot(
                str(bot.id),
                UpdateChannelBotRequest(**fields),
                request=None,
                user=SimpleNamespace(id=bot.user_id, is_admin=True),
                db=_Db(),
            )
        )

    return _save


@pytest.mark.parametrize(("provider", "key"), EVERY_EXTRA_FIELD)
def test_a_saved_field_reads_as_stored_on_every_channel(save, audits, provider, key):
    bot = _bot(provider)
    assert channel_bots_api._to_response(bot).stored_extra_keys == []
    response = save(bot, extra_config={key: "typed-value"})
    assert response.stored_extra_keys == [key]
    assert "typed-value" not in response.model_dump_json()
    (entry,) = audits
    assert entry["details"]["changed_fields"] == [key]
    assert entry["details"]["removed_fields"] == []
    assert "typed-value" not in str(entry)


def test_the_response_names_stored_fields_without_their_values():
    response = channel_bots_api._to_response(_bot(verify_token="v-1", phone_number_id="42-42", app_secret=""))
    assert response.stored_extra_keys == ["phone_number_id", "verify_token"]
    answer = response.model_dump_json()
    assert "v-1" not in answer and "42-42" not in answer


def test_an_unreadable_config_names_nothing():
    bot = _bot()
    bot.extra_config_enc = "not-a-fernet-token"
    assert channel_bots_api._to_response(bot).stored_extra_keys == []


def test_one_field_is_saved_and_the_others_are_kept(save, audits):
    bot = _bot(verify_token="v-1", phone_number_id="42")
    save(bot, extra_config={"verify_token": "v-2"})
    assert decrypt_json(bot.extra_config_enc) == {"verify_token": "v-2", "phone_number_id": "42"}
    assert audits[0]["details"]["changed_fields"] == ["verify_token"]


def test_an_empty_save_changes_nothing(save, audits):
    bot = _bot(verify_token="v-1")
    before = dict(vars(bot))
    save(bot)
    assert vars(bot) == before
    assert audits[0]["details"]["changed_fields"] == [] and audits[0]["details"]["removed_fields"] == []


def test_the_audit_names_credentials_settings_and_removed_fields(save, audits):
    bot = _bot(verify_token="v-1", app_secret="s-1")
    save(
        bot, api_key="new-token", client_id="", allow_private=False, only_mention=False, extra_config={"app_secret": ""}
    )
    assert decrypt_value(bot.api_key_enc) == "new-token"
    assert decrypt_json(bot.extra_config_enc) == {"verify_token": "v-1"}
    details = audits[0]["details"]
    assert details["changed_fields"] == ["api_key", "allow_private"]
    assert details["removed_fields"] == ["app_secret"]
    assert "new-token" not in str(audits) and "s-1" not in str(audits)
