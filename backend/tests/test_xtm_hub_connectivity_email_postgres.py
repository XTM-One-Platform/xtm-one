"""The connectivity-loss email of XTM One's XTM Hub registration against a real database.

The Hub is a fake ``xtm_hub_graphql`` and the mail is a fake ``deliver_email``;
everything else is real: the registration row (its clock ``last_check_at`` and
its one-shot flag), the atomic claim shared by the heartbeat and the page-load
check, the administrators the email goes to. Time is controlled through the
database: the last successful check is moved 25 hours or 1 hour into the past.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper
from app.core.config import settings
from app.integrations.providers import xtm_hub as hub
from app.models.activity import Activity
from app.models.user import User
from app.models.xtm_hub_registration import (
    SINGLETON_ID,
    STATUS_LOST_CONNECTIVITY,
    STATUS_NEEDS_REREGISTRATION,
    STATUS_REGISTERED,
    XtmHubRegistration,
)
from app.services import xtm_hub_connectivity_email as connectivity
from app.services import xtm_hub_registration as registration
from app.services.email import EmailDeliveryError
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_HUB = "https://hub.example.com"
# Computed, so no literal looks like a credential to a secret scanner.
_TOKEN = "00000000-0000-5000-8000-000000000001"
_ADMINS = ("ada@acme.test", "bob@acme.test")

#: The answers that leave the registration ``lost_connectivity``.
_LOSSES = [
    pytest.param("inactive", None, id="inactive"),
    pytest.param(None, hub._UNREACHABLE, id="unreachable"),
    pytest.param(None, "the Hub refused the request", id="refused"),
]


@pytest.fixture(autouse=True)
def _xtm_one_mode(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    monkeypatch.setattr(settings, "smtp_hostname", "smtp.acme.test")
    monkeypatch.setattr(settings, "xtm_hub_connectivity_email_enabled", True)
    registration.forget_reachability()
    yield
    registration.forget_reachability()


class _FakeHub:
    def __init__(self, status: str | None = "active", err: str | None = None):
        self.status, self.err = status, err

    async def __call__(self, base_url, query, variables, action):
        if self.err:
            return None, self.err
        return {"refreshPlatformRegistrationConnectivityStatus": {"status": self.status}}, None


class _Mailbox:
    """Stands in for ``deliver_email``: records what would be sent, or raises ``error``."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.error: BaseException | None = None

    async def __call__(self, **kwargs) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)


@pytest.fixture
def mailbox(monkeypatch) -> _Mailbox:
    box = _Mailbox()
    monkeypatch.setattr(connectivity, "deliver_email", box)
    return box


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("xtmhubmail", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _users(sessions, emails=_ADMINS) -> None:
    async with sessions() as db:
        for email in emails:
            db.add(User(email=email, full_name=email, role="admin", is_active=True))
        db.add(User(email="member@acme.test", full_name="Member", role="user", is_active=True))
        db.add(User(email="gone@acme.test", full_name="Gone", role="admin", is_active=False))
        db.add(User(email=settings.admin_email, full_name="Bootstrap", role="admin", is_active=True))
        await db.commit()


async def _register(sessions, monkeypatch) -> None:
    monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
    async with sessions() as db:
        await registration.register(db, hub_url=_HUB, token=_TOKEN)
        await db.commit()


async def _connected_for_hours(sessions, monkeypatch, hours: float, emails=_ADMINS) -> None:
    """A registration whose last successful check was *hours* ago, with its administrators."""
    await _users(sessions, emails)
    await _register(sessions, monkeypatch)
    await _last_success(sessions, hours)


async def _last_success(sessions, hours: float | None) -> None:
    moment = None if hours is None else datetime.now(UTC) - timedelta(hours=hours)
    async with sessions() as db:
        await db.execute(update(XtmHubRegistration).values(last_check_at=moment))
        await db.commit()


async def _row(sessions) -> XtmHubRegistration | None:
    async with sessions() as db:
        return await db.get(XtmHubRegistration, SINGLETON_ID)


async def _armed(sessions) -> bool:
    row = await _row(sessions)
    assert row is not None
    return row.xtm_hub_should_send_connectivity_email


async def _page_load_check(sessions) -> None:
    """The check an administrator's page load runs; its email leaves in the background."""
    async with sessions() as db:
        await registration.check_now(db)
        await db.commit()
    await _settle()


async def _settle() -> None:
    while registration._running:
        await asyncio.gather(*list(registration._running), return_exceptions=True)


def _lost(monkeypatch, status="inactive", err=None) -> None:
    monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub(status, err))


@pytest.mark.parametrize(("status", "err"), _LOSSES)
@pytest.mark.parametrize("check", ["heartbeat", "page_load"])
@pytest.mark.asyncio
async def test_an_outage_shorter_than_a_day_sends_nothing(monkeypatch, mailbox, status, err, check):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=1)
        _lost(monkeypatch, status, err)

        if check == "heartbeat":
            assert await registration.heartbeat() == STATUS_LOST_CONNECTIVITY
        else:
            await _page_load_check(sessions)

        row = await _row(sessions)
        assert row is not None and row.status == STATUS_LOST_CONNECTIVITY
        assert mailbox.sent == []
        assert await _armed(sessions) is True


@pytest.mark.parametrize(("status", "err"), _LOSSES)
@pytest.mark.parametrize("check", ["heartbeat", "page_load"])
@pytest.mark.asyncio
async def test_a_day_without_a_successful_check_sends_one_email_to_the_administrators_in_bcc(
    monkeypatch, mailbox, status, err, check
):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch, status, err)

        async def check_once():
            if check == "heartbeat":
                await registration.heartbeat()
            else:
                await _page_load_check(sessions)

        await check_once()

        assert len(mailbox.sent) == 1
        email = mailbox.sent[0]
        # One message, the active human administrators in BCC, nobody in To:
        # not a member, not a deactivated administrator, not the bootstrap admin.
        assert email["to"] == ""
        assert sorted(email["bcc"]) == sorted(_ADMINS)
        assert email["subject"] == "XTM One lost its connection to the XTM Hub"
        assert _TOKEN not in email["html"] + email["text"]
        assert await _armed(sessions) is False

        # Further checks, from either side, send nothing more.
        await registration.heartbeat()
        await _page_load_check(sessions)
        await registration.heartbeat()
        assert len(mailbox.sent) == 1
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(Activity)) == 0


@pytest.mark.parametrize("state", ["under_a_day", "already_claimed"])
@pytest.mark.asyncio
async def test_a_check_that_is_not_due_does_not_load_the_recipients(monkeypatch, mailbox, state):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=1 if state == "under_a_day" else 25)
        _lost(monkeypatch)
        if state == "already_claimed":
            await registration.heartbeat()
            assert len(mailbox.sent) == 1
        loaded = []
        real = connectivity.admin_recipients

        async def counting(db):
            loaded.append(1)
            return await real(db)

        monkeypatch.setattr(connectivity, "admin_recipients", counting)

        await registration.heartbeat()
        await _page_load_check(sessions)

        assert loaded == []
        assert len(mailbox.sent) == (1 if state == "already_claimed" else 0)


@pytest.mark.asyncio
async def test_the_heartbeat_and_the_page_load_check_at_once_send_once(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=30)
        _lost(monkeypatch)

        await asyncio.gather(registration.heartbeat(), _page_load_check(sessions), registration.heartbeat())

        assert len(mailbox.sent) == 1


@pytest.mark.asyncio
async def test_a_failed_check_leaves_the_last_successful_check_alone(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=1)
        before = (await _row(sessions)).last_check_at
        _lost(monkeypatch)

        await registration.heartbeat()
        await _page_load_check(sessions)

        row = await _row(sessions)
        assert row is not None
        assert (row.last_check_at, row.last_check_result) == (before, "inactive")


@pytest.mark.asyncio
async def test_recovery_stamps_the_check_and_arms_the_email_again(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch)
        await registration.heartbeat()
        assert len(mailbox.sent) == 1 and await _armed(sessions) is False

        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
        assert await registration.heartbeat() == STATUS_REGISTERED

        row = await _row(sessions)
        assert row is not None
        assert row.last_check_at is not None and datetime.now(UTC) - row.last_check_at < timedelta(minutes=1)
        assert await _armed(sessions) is True

        # A new outage of a day sends a new email.
        await _last_success(sessions, 25)
        _lost(monkeypatch)
        await registration.heartbeat()
        assert len(mailbox.sent) == 2


@pytest.mark.asyncio
async def test_the_kill_switch_disables_the_email_only(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        monkeypatch.setattr(settings, "xtm_hub_connectivity_email_enabled", False)
        _lost(monkeypatch)

        assert await registration.heartbeat() == STATUS_LOST_CONNECTIVITY
        await _page_load_check(sessions)

        row = await _row(sessions)
        assert row is not None and (row.status, row.last_check_result) == (STATUS_LOST_CONNECTIVITY, "inactive")
        assert mailbox.sent == []
        assert await _armed(sessions) is True

        # The flag still re-arms on recovery, and the email is sent once the switch is on again.
        monkeypatch.setattr(settings, "xtm_hub_connectivity_email_enabled", True)
        await registration.heartbeat()
        assert len(mailbox.sent) == 1


@pytest.mark.asyncio
async def test_without_smtp_nothing_is_claimed_and_the_email_goes_once_it_is_configured(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        monkeypatch.setattr(settings, "smtp_hostname", "")
        _lost(monkeypatch)

        await registration.heartbeat()
        await _page_load_check(sessions)

        assert mailbox.sent == []
        assert await _armed(sessions) is True

        monkeypatch.setattr(settings, "smtp_hostname", "smtp.acme.test")
        await registration.heartbeat()
        assert len(mailbox.sent) == 1


@pytest.mark.asyncio
async def test_without_an_administrator_to_tell_nothing_is_claimed(monkeypatch, mailbox):
    async with _database() as sessions:
        # Only the bootstrap admin, a deactivated administrator and a member: nobody to email.
        await _connected_for_hours(sessions, monkeypatch, hours=25, emails=())
        _lost(monkeypatch)

        await registration.heartbeat()
        await _page_load_check(sessions)

        assert mailbox.sent == []
        assert await _armed(sessions) is True

        async with sessions() as db:
            db.add(User(email="late@acme.test", full_name="Late", role="admin", is_active=True))
            await db.commit()
        await registration.heartbeat()
        assert [email["bcc"] for email in mailbox.sent] == [("late@acme.test",)]


@pytest.mark.parametrize("check", ["heartbeat", "page_load"])
@pytest.mark.asyncio
async def test_a_failing_send_never_fails_the_check_and_is_retried_by_the_next_one(monkeypatch, mailbox, check):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch)
        mailbox.error = EmailDeliveryError("535 bad credentials", permanent=False)

        if check == "heartbeat":
            assert await registration.heartbeat() == STATUS_LOST_CONNECTIVITY
        else:
            await _page_load_check(sessions)

        row = await _row(sessions)
        assert row is not None and (row.status, row.last_check_result) == (STATUS_LOST_CONNECTIVITY, "inactive")
        assert mailbox.sent == []
        # Re-armed: the SMTP server was wrong, the notification is not lost.
        assert await _armed(sessions) is True

        mailbox.error = None
        await registration.heartbeat()
        assert len(mailbox.sent) == 1
        assert await _armed(sessions) is False


@pytest.mark.asyncio
async def test_an_unexpected_error_building_or_sending_never_fails_the_check(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch)
        mailbox.error = RuntimeError("boom")

        assert await registration.heartbeat() == STATUS_LOST_CONNECTIVITY

        assert await _armed(sessions) is True


@pytest.mark.asyncio
async def test_an_uncertain_send_is_never_repeated(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch)
        # The link broke while the message was on its way: it may have been delivered.
        mailbox.error = EmailDeliveryError("connection lost", permanent=False, uncertain=True)

        await registration.heartbeat()
        mailbox.error = None
        await registration.heartbeat()

        assert mailbox.sent == []
        assert await _armed(sessions) is False


@pytest.mark.asyncio
async def test_a_registration_the_hub_forgot_or_a_changed_platform_id_sends_nothing(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=40)
        async with sessions() as db:
            await db.execute(update(XtmHubRegistration).values(platform_id=uuid.uuid4()))
            await db.commit()

        assert await registration.heartbeat() == STATUS_NEEDS_REREGISTRATION
        assert mailbox.sent == []
        assert await _armed(sessions) is True

        await _register(sessions, monkeypatch)
        await _last_success(sessions, 40)
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("not_found"))
        assert await registration.heartbeat() is None

        assert await _row(sessions) is None
        assert mailbox.sent == []


@pytest.mark.asyncio
async def test_a_new_registration_starts_armed_with_a_fresh_clock(monkeypatch, mailbox):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        _lost(monkeypatch)
        await registration.heartbeat()
        assert len(mailbox.sent) == 1 and await _armed(sessions) is False

        await _register(sessions, monkeypatch)

        row = await _row(sessions)
        assert row is not None
        assert datetime.now(UTC) - row.last_check_at < timedelta(minutes=1)
        assert row.xtm_hub_should_send_connectivity_email is True
        _lost(monkeypatch)
        await registration.heartbeat()
        assert len(mailbox.sent) == 1


class _ReadSpy:
    """Records which settings are read through it."""

    def __init__(self, real) -> None:
        self._real = real
        self.read: list[str] = []

    def __getattr__(self, name):
        self.read.append(name)
        return getattr(self._real, name)


@pytest.mark.parametrize("mode", ["copilot", "dev"])
@pytest.mark.asyncio
async def test_copilot_and_dev_modes_send_nothing_and_never_touch_the_new_behaviour(monkeypatch, mailbox, mode):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        monkeypatch.setattr(settings, "platform_mode", mode)
        spy = _ReadSpy(settings)
        monkeypatch.setattr(connectivity, "settings", spy)
        # An armed flag the legacy check must not move, either way.
        async with sessions() as db:
            await db.execute(update(XtmHubRegistration).values(xtm_hub_should_send_connectivity_email=False))
            await db.commit()

        _lost(monkeypatch)
        assert await registration.heartbeat() == STATUS_LOST_CONNECTIVITY
        monkeypatch.setattr(hub, "xtm_hub_graphql", _FakeHub("active"))
        assert await registration.heartbeat() == STATUS_REGISTERED

        assert mailbox.sent == []
        assert await _armed(sessions) is False
        assert "xtm_hub_connectivity_email_enabled" not in spy.read


@pytest.mark.parametrize("mode", ["copilot", "dev"])
@pytest.mark.asyncio
async def test_the_legacy_check_still_stamps_every_check_in_copilot_and_dev_modes(monkeypatch, mailbox, mode):
    async with _database() as sessions:
        await _connected_for_hours(sessions, monkeypatch, hours=25)
        monkeypatch.setattr(settings, "platform_mode", mode)
        _lost(monkeypatch)

        await registration.heartbeat()

        row = await _row(sessions)
        assert row is not None
        assert datetime.now(UTC) - row.last_check_at < timedelta(minutes=1)
        assert row.last_check_result == "inactive"
