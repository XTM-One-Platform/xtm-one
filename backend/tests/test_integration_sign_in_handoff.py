"""Sign-in handoffs: one designated person signs an integration in (#6106).

What these pin:

* only the integration's owner or an administrator hands its sign-in, and
  only on an OAuth integration, to an active account;
* the expiry is 7 days by default, refused outside 1..30, and the message is
  bounded;
* a request notifies the signer with a link and audits it; a second request
  replaces the first (the earlier signer is told);
* the designated signer's sign-in closes the handoff: row deleted in the
  caller's transaction, the token recorded as the signer's, the requester
  notified; anyone else's sign-in leaves it pending;
* ``integration.connected`` carries the integration, the signer and the
  requesting agent as participant;
* the event is declared in the catalog and labelled in the frontend.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.audit as audit
import app.services.integration_sign_in_handoff as handoff
import app.services.notify as notify
from app.models.integration_sign_in_handoff import IntegrationSignInHandoff


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return self._value or []

    def scalars(self):
        return iter([self._value] if self._value is not None else [])


class _Db:
    """A session holding at most one handoff row."""

    def __init__(self, row=None, users=None):
        self.row = row
        self.users = users or {}
        self.added: list = []
        self.deleted = 0

    async def execute(self, statement):
        text = str(statement).lower()
        if text.startswith("delete"):
            self.deleted += 1
            self.row = None
            return _Result(None)
        if "from users" in text:
            return _Result([(u.id, u.full_name, u.email) for u in self.users.values()])
        return _Result(self.row)

    def add(self, obj):
        self.added.append(obj)
        self.row = obj

    async def flush(self):
        return None

    async def get(self, _model, key):
        return self.users.get(key)


def _user(name: str, *, role: str = "user", active: bool = True):
    return SimpleNamespace(
        id=uuid.uuid4(), full_name=name.title(), email=f"{name}@example.com", role=role, is_active=active
    )


def _integration(owner, *, auth_type: str = "oauth"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Signature service",
        provider="example",
        auth_type=auth_type,
        user_id=owner.id if owner else None,
        oauth_token_owner_id=None,
    )


@pytest.fixture
def sent(monkeypatch) -> dict[str, list]:
    calls: dict[str, list] = {"notify": [], "audit": []}

    async def _notify(_db, user_id, **kw):
        calls["notify"].append((str(user_id), kw))

    async def _audit(_db, **kw):
        calls["audit"].append(kw)

    monkeypatch.setattr(notify, "notify_web_user", _notify)
    monkeypatch.setattr(audit, "log_audit", _audit)
    return calls


def test_may_request_owner_or_admin_only():
    owner, other, admin = _user("owner"), _user("other"), _user("root", role="admin")
    integration = _integration(owner)
    assert handoff.may_request(owner, integration)
    assert handoff.may_request(admin, integration)
    assert not handoff.may_request(other, integration)
    assert not handoff.may_request(None, integration)


@pytest.mark.parametrize(("value", "days"), [(None, 7), ("", 7), (1, 1), ("30", 30)])
def test_expiry_days_default_and_bounds(value, days):
    assert handoff.expiry_days(value) == days


@pytest.mark.parametrize("value", [0, 31, "x", -2])
def test_expiry_days_refused_outside_bounds(value):
    with pytest.raises(handoff.HandoffRefusedError):
        handoff.expiry_days(value)


async def test_request_refused_for_non_owner(sent):
    owner, other, signer = _user("owner"), _user("other"), _user("signer")
    db = _Db()
    with pytest.raises(handoff.HandoffRefusedError, match="owner or an administrator"):
        await handoff.request_handoff(db, integration=_integration(owner), actor=other, signer=signer)
    assert db.added == [] and sent["notify"] == []


async def test_request_refused_on_non_oauth_and_inactive_signer(sent):
    owner = _user("owner")
    with pytest.raises(handoff.HandoffRefusedError, match="OAuth"):
        await handoff.request_handoff(
            _Db(), integration=_integration(owner, auth_type="api_key"), actor=owner, signer=_user("s")
        )
    with pytest.raises(handoff.HandoffRefusedError, match="active account"):
        await handoff.request_handoff(
            _Db(), integration=_integration(owner), actor=owner, signer=_user("s", active=False)
        )


async def test_request_refuses_a_long_message(sent):
    owner = _user("owner")
    with pytest.raises(handoff.HandoffRefusedError, match="limited"):
        await handoff.request_handoff(
            _Db(), integration=_integration(owner), actor=owner, signer=_user("s"), message="x" * 1001
        )


async def test_request_notifies_the_signer_with_a_link(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db()
    row = await handoff.request_handoff(
        db,
        integration=integration,
        actor=owner,
        signer=signer,
        message="For the vendor document",
        agent_id=uuid.uuid4(),
    )
    assert row.signer_user_id == signer.id and row.requested_by_user_id == owner.id
    assert row.expires_at - row.created_at == timedelta(days=7)
    ((to, kw),) = sent["notify"]
    assert to == str(signer.id)
    assert kw["extra_data"]["path"] == f"/integrations/{integration.id}"
    assert "For the vendor document" in kw["summary"] and "nothing else" in kw["summary"]
    assert sent["audit"][0]["details"]["step"] == "requested"


async def test_second_request_replaces_the_first(sent):
    owner, first, second = _user("owner"), _user("first"), _user("second")
    integration = _integration(owner)
    previous = IntegrationSignInHandoff(
        id=uuid.uuid4(),
        integration_id=integration.id,
        signer_user_id=first.id,
        requested_by_user_id=owner.id,
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db = _Db(row=previous)
    await handoff.request_handoff(db, integration=integration, actor=owner, signer=second)
    assert db.deleted == 1
    recipients = [to for to, _ in sent["notify"]]
    assert recipients == [str(first.id), str(second.id)]
    assert db.row.signer_user_id == second.id


def _pending(integration, signer, requester, *, agent=None, expires_in=timedelta(days=1)):
    return IntegrationSignInHandoff(
        id=uuid.uuid4(),
        integration_id=integration.id,
        signer_user_id=signer.id,
        requested_by_user_id=requester.id,
        requested_by_agent_id=agent,
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + expires_in,
    )


async def test_signer_sign_in_closes_the_handoff(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    agent = uuid.uuid4()
    db = _Db(row=_pending(integration, signer, owner, agent=agent), users={signer.id: signer})
    done = await handoff.complete_on_sign_in(db, integration, str(signer.id))
    assert done is not None and db.deleted == 1 and db.row is None
    assert integration.oauth_token_owner_id == signer.id
    ((to, kw),) = sent["notify"]
    assert to == str(owner.id) and "signed in" in kw["title"]
    assert sent["audit"][0]["details"]["step"] == "connected_and_revoked"
    data = handoff.connected_data(done)
    assert data["signer"] == str(signer.id) and data["integration_id"] == str(integration.id)
    assert data["participant_agent_ids"] == [str(agent)]


async def test_anyone_else_sign_in_leaves_it_pending(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db(row=_pending(integration, signer, owner))
    assert await handoff.complete_on_sign_in(db, integration, str(owner.id)) is None
    assert db.deleted == 0 and sent["notify"] == []


async def test_an_expired_handoff_grants_nothing(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db(row=_pending(integration, signer, owner, expires_in=timedelta(seconds=-1)))
    assert await handoff.signer_handoff(db, signer.id, integration.id) is None
    assert await handoff.complete_on_sign_in(db, integration, str(signer.id)) is None


async def test_describe_many_carries_the_pending_handoff_for_the_list(sent):
    # The integration page reads its row from the list: the list must carry
    # the pending request or the owner never sees it (UX round 1, B1).
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db(row=_pending(integration, signer, owner), users={signer.id: signer, owner.id: owner})
    described = await handoff.describe_many(db, [integration.id, uuid.uuid4()], owner.id)
    assert list(described) == [str(integration.id)]
    entry = described[str(integration.id)]
    assert entry["signer_name"] == "Signer" and entry["requested_by_name"] == "Owner"
    assert entry["is_viewer_signer"] is False
    assert await handoff.describe_many(db, [], owner.id) == {}


def test_a_signer_who_already_sees_the_row_is_shown_the_request() -> None:
    # A company-managed integration or a read-only share: the designated signer
    # reads the row normally, so the row must carry the request and Connect.
    as_signer: dict[str, object] = {"signer_user_id": "u-2", "is_viewer_signer": True}
    as_other: dict[str, object] = {"signer_user_id": "u-2", "is_viewer_signer": False}
    assert handoff.shown_to_viewer(as_signer, manages=False) is as_signer
    assert handoff.shown_to_viewer(as_other, manages=False) is None
    assert handoff.shown_to_viewer(as_other, manages=True) is as_other
    assert handoff.shown_to_viewer(None, manages=True) is None


async def test_describe_many_skips_an_expired_handoff(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db(row=_pending(integration, signer, owner, expires_in=timedelta(seconds=-1)))
    assert await handoff.describe_many(db, [integration.id], owner.id) == {}


async def test_cancel_tells_the_signer(sent):
    owner, signer = _user("owner"), _user("signer")
    integration = _integration(owner)
    db = _Db(row=_pending(integration, signer, owner))
    assert await handoff.cancel_handoff(db, integration=integration, actor=owner) is True
    assert db.deleted == 1
    assert [to for to, _ in sent["notify"]] == [str(signer.id)]
    with pytest.raises(handoff.HandoffRefusedError):
        await handoff.cancel_handoff(db, integration=integration, actor=_user("other"))


def test_sign_in_only_view_carries_nothing_but_connect():
    from app.api.v1.integrations import _sign_in_only_response

    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid.uuid4(),
        provider="example",
        auth_type="oauth",
        status="disconnected",
        name="Signature service",
        client_id_enc="enc",
        created_at=now,
        updated_at=now,
    )
    view = _sign_in_only_response(row, {"is_viewer_signer": True})
    assert view.sign_in_only and view.can_authorize and not view.can_manage and view.has_client_id
    assert view.scopes is None and view.shared_user_ids is None and view.user_id is None


def test_connected_event_is_declared_and_labelled():
    from app.services.platform_events import PLATFORM_EVENTS

    assert handoff.INTEGRATION_CONNECTED_EVENT in PLATFORM_EVENTS
    labels = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "platform-events.ts"
    if labels.exists():
        assert labels.read_text().count('"integration.connected"') == 2
