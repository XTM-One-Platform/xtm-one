"""A Teams agent account shows itself Available while enabled and inside its active hours (#3877).

Microsoft Graph answers through a fake; Redis is a dictionary.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.integrations.granted_scopes import missing_scopes
from app.services.agent_accounts import listening, state
from app.services.agent_accounts.providers import (ProviderError,
                                                   ProviderSession,
                                                   get_provider)
from app.services.agent_accounts.providers import microsoft_teams as teams
from app.services.agent_accounts.rules import (AccountSettings,
                                               presence_wanted, shows_presence)

APP_ID = "22553876-f5ab-4529-bffb-cfe50aa89f87"
ME = "fa8bf3dc-eca7-46b7-bad1-db199b62afc3"
ACCOUNT = "3b1f6a52-2d8e-4c1c-9a63-6f0e5d1c7a11"
GRAPH = teams.GRAPH


def _token(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.signature"


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key, value, *, nx=False, ex=None, **_):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def get(self, key):
        value = self.values.get(key)
        return value.encode() if isinstance(value, str) else value

    async def exists(self, key):
        return int(key in self.values)

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    fake = FakeRedis()

    async def _redis():
        return fake

    monkeypatch.setattr(state, "_redis", _redis)
    return fake


class FakeGraph:
    def __init__(self, fail: dict[str, ProviderError] | None = None) -> None:
        self.calls: list[tuple[str, str, dict | None, bool]] = []
        self.fail = fail or {}

    async def __call__(self, session, method, url, *, params=None, payload=None, headers=None, allow_missing=False):
        self.calls.append((method, url, payload, allow_missing))
        action = url.rsplit("/", 1)[-1]
        if action in self.fail:
            raise self.fail[action]
        return {}


def _provider(monkeypatch, fake: FakeGraph) -> teams.MicrosoftTeamsProvider:
    provider = teams.MicrosoftTeamsProvider()
    monkeypatch.setattr(provider, "_call", fake)
    return provider


def _session() -> ProviderSession:
    return ProviderSession(token=_token({"appid": APP_ID, "oid": ME}), account_external_id=ME)


# -- the setting ---------------------------------------------------------------


def test_an_ai_user_shows_its_presence_and_a_delegate_does_not_unless_set():
    assert shows_presence("ai_user", None)
    assert not shows_presence("on_behalf", None)
    assert shows_presence("on_behalf", True)
    assert not shows_presence("ai_user", False)


def test_presence_is_wanted_only_while_enabled_and_inside_the_active_hours():
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # a Monday
    hours = {
        "timezone": "UTC",
        "mode": "inside",
        "windows": [{"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00"}],
    }
    assert presence_wanted(AccountSettings(mode="ai_user", active_hours=hours), now)
    assert not presence_wanted(AccountSettings(mode="ai_user", active_hours=hours), now.replace(hour=20))
    assert not presence_wanted(AccountSettings(mode="ai_user", enabled=False), now)
    assert not presence_wanted(AccountSettings(mode="on_behalf"), now)
    assert presence_wanted(AccountSettings(mode="on_behalf", show_presence=True), now)


def test_the_settings_read_the_account_row():
    row = SimpleNamespace(mode="on_behalf", show_presence=True, enabled=True)
    assert AccountSettings.of(row).show_presence is True
    assert AccountSettings.of(SimpleNamespace(mode="ai_user")).show_presence is None


# -- Microsoft Graph -----------------------------------------------------------


def test_teams_declares_presence_and_its_permission():
    provider = get_provider("microsoft_teams")
    assert provider.capabilities.presence
    assert provider.presence_permission == "Presence.ReadWrite"
    assert not get_provider("microsoft_outlook").capabilities.presence


def test_the_session_id_is_the_application_the_token_was_issued_to():
    assert teams.token_application_id(_token({"appid": APP_ID})) == APP_ID
    assert teams.token_application_id(_token({"azp": APP_ID})) == APP_ID
    for bad in ("opaque", _token({"oid": ME}), "a.!!!.c"):
        with pytest.raises(ProviderError):
            teams.token_application_id(bad)


@pytest.mark.asyncio
async def test_setting_the_presence_opens_a_session_and_prefers_available(monkeypatch):
    fake = FakeGraph()
    await _provider(monkeypatch, fake).set_presence(_session())
    (m1, url1, body1, _), (m2, url2, body2, _) = fake.calls
    assert (m1, url1) == ("POST", f"{GRAPH}/users/{ME}/presence/setPresence")
    assert body1 == {
        "sessionId": APP_ID,
        "availability": "Available",
        "activity": "Available",
        "expirationDuration": teams.PRESENCE_EXPIRATION,
    }
    assert (m2, url2) == ("POST", f"{GRAPH}/users/{ME}/presence/setUserPreferredPresence")
    assert body2 == {
        "availability": "Available",
        "activity": "Available",
        "expirationDuration": teams.PRESENCE_EXPIRATION,
    }


@pytest.mark.asyncio
async def test_clearing_the_presence_drops_both_and_a_gone_session_is_not_an_error(monkeypatch):
    fake = FakeGraph()
    await _provider(monkeypatch, fake).clear_presence(_session())
    assert [(url.rsplit("/", 1)[-1], body, missing) for _, url, body, missing in fake.calls] == [
        ("clearUserPreferredPresence", {}, True),
        ("clearPresence", {"sessionId": APP_ID}, True),
    ]


@pytest.mark.asyncio
async def test_no_presence_call_before_the_account_id_is_known(monkeypatch):
    fake = FakeGraph()
    with pytest.raises(ProviderError):
        await _provider(monkeypatch, fake).set_presence(ProviderSession(token=_token({"appid": APP_ID})))
    assert fake.calls == []


# -- the refresh ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_refresh_is_due_once_per_period_and_when_it_must_be_cleared(redis):
    assert await state.presence_refresh_due(ACCOUNT, True)
    assert not await state.presence_refresh_due(ACCOUNT, False)
    await state.mark_presence(ACCOUNT, True)
    assert not await state.presence_refresh_due(ACCOUNT, True)
    assert await state.presence_refresh_due(ACCOUNT, False)
    await state.mark_presence(ACCOUNT, False)
    assert not await state.presence_refresh_due(ACCOUNT, False)


class _Db:
    def __init__(self, account) -> None:
        self.account = account

    async def get(self, model, key):
        return self.account

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _account(**changes: object) -> SimpleNamespace:
    values = {
        "id": ACCOUNT,
        "provider": "microsoft_teams",
        "mode": "ai_user",
        "enabled": True,
        "show_presence": None,
        "active_hours": None,
        "account_external_id": ME,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def _wire(monkeypatch, account, fake: FakeGraph) -> teams.MicrosoftTeamsProvider:
    provider = _provider(monkeypatch, fake)
    monkeypatch.setattr(listening, "async_session", lambda: _Db(account))
    monkeypatch.setattr(listening, "get_provider", lambda key: provider)

    async def _open(db, acc, prov):
        return _session()

    monkeypatch.setattr(listening, "open_session", _open)
    return provider


@pytest.mark.asyncio
async def test_an_enabled_ai_user_is_set_available_then_left_until_the_refresh(monkeypatch, redis):
    fake = FakeGraph()
    _wire(monkeypatch, _account(), fake)
    assert await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) == 2
    assert not await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) == 2
    # The refresh period passed: set again before Teams' own session ends.
    await state.mark_presence(ACCOUNT, False)
    assert await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) == 4


@pytest.mark.asyncio
async def test_leaving_the_active_hours_clears_the_presence_once(monkeypatch, redis):
    fake = FakeGraph()
    account = _account()
    _wire(monkeypatch, account, fake)
    assert await listening.refresh_presence(ACCOUNT)
    account.active_hours = {"timezone": "UTC", "mode": "inside", "windows": []}
    assert await listening.refresh_presence(ACCOUNT)
    assert [url.rsplit("/", 1)[-1] for _, url, _, _ in fake.calls[2:]] == [
        "clearUserPreferredPresence",
        "clearPresence",
    ]
    assert not await listening.refresh_presence(ACCOUNT)


@pytest.mark.asyncio
async def test_a_delegate_is_untouched_unless_its_setting_is_on(monkeypatch, redis):
    fake = FakeGraph()
    account = _account(mode="on_behalf")
    _wire(monkeypatch, account, fake)
    assert not await listening.refresh_presence(ACCOUNT)
    assert fake.calls == []
    account.show_presence = True
    assert await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_disabling_the_account_clears_the_presence_it_set(monkeypatch, redis):
    fake = FakeGraph()
    account = _account()
    _wire(monkeypatch, account, fake)
    assert await listening.refresh_presence(ACCOUNT)
    account.enabled = False
    await listening.clear_presence(object(), account)
    assert [url.rsplit("/", 1)[-1] for _, url, _, _ in fake.calls[2:]] == [
        "clearUserPreferredPresence",
        "clearPresence",
    ]
    assert not await state.presence_refresh_due(ACCOUNT, False)


@pytest.mark.asyncio
async def test_a_missing_permission_lands_in_the_sync_report_with_the_fix(monkeypatch, redis):
    denied = ProviderError("Microsoft Graph answered 403: Forbidden", kind="refused")
    fake = FakeGraph(fail={"setPresence": denied})
    provider = _wire(monkeypatch, _account(), fake)
    assert not await listening.refresh_presence(ACCOUNT)
    refused = await state.presence_refused(ACCOUNT)
    assert refused and "403" in refused
    problem = listening._presence_refused(provider, refused)
    assert problem.kind == "refused" and problem.permission == "Presence.ReadWrite"
    assert "Grant the delegated permission Presence.ReadWrite" in problem.detail
    assert "sign the integration in again" in problem.detail
    # Granted and signed in again: once the retry window ran, the next refresh succeeds and the problem goes.
    fake.fail.clear()
    redis.values.pop(state._key("presence_retry", ACCOUNT), None)
    assert await listening.refresh_presence(ACCOUNT)
    assert await state.presence_refused(ACCOUNT) is None
    assert not redis.values.get(state._key("presence_retry", ACCOUNT))


@pytest.mark.asyncio
async def test_a_refused_presence_backs_off_and_resyncs_the_account_once(
    monkeypatch: pytest.MonkeyPatch, redis: FakeRedis
) -> None:
    denied = ProviderError("Microsoft Graph answered 403: Forbidden", kind="refused")
    fake = FakeGraph(fail={"setPresence": denied})
    _wire(monkeypatch, _account(), fake)
    resyncs: list[str] = []

    async def _clear_synced(account_id: str) -> None:
        resyncs.append(account_id)

    monkeypatch.setattr(state, "clear_synced", _clear_synced)
    assert not await listening.refresh_presence(ACCOUNT)
    calls = len(fake.calls)
    assert resyncs == [ACCOUNT]
    # The next maintenance passes neither call Graph again nor resync the account.
    assert not await state.presence_refresh_due(ACCOUNT, True)
    assert not await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) == calls and resyncs == [ACCOUNT]
    # Leaving the active hours is not held back by the refusal: nothing was set, nothing to clear.
    assert not await state.presence_refresh_due(ACCOUNT, False)
    # The retry window ran and the permission is still missing: tried once more, no second resync.
    redis.values.pop(state._key("presence_retry", ACCOUNT), None)
    assert not await listening.refresh_presence(ACCOUNT)
    assert len(fake.calls) > calls and resyncs == [ACCOUNT]
    assert redis.values.get(state._key("presence_retry", ACCOUNT))


# -- the consent ---------------------------------------------------------------


def test_the_microsoft_integration_asks_for_presence_without_requiring_it():
    entry = PROVIDER_CATALOG["microsoft"]
    assert "Presence.ReadWrite" in entry["scopes"].split()
    assert "Presence.ReadWrite" in entry["optional_scopes"].split()
    assert any(p["scope"] == "Presence.ReadWrite" for p in entry["setup_guide"]["permissions"])
    # An integration consented before the scope existed is not held in re-authorization.
    granted = " ".join(
        s for s in entry["scopes"].split() if s not in {"Presence.ReadWrite", "TeamMember.ReadWrite.All"}
    )
    assert missing_scopes(entry["scopes"], granted, entry["optional_scopes"]) == []
