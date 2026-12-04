"""Login history against a real PostgreSQL: whose rows are listed, and what outlives the retention window."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.user import User
from app.services.audit_retention import purge_expired_audit_logs
from app.services.login_history import recent_sign_ins
from tests.test_provisioning_postgres import _temp_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _user(name: str) -> User:
    return User(id=uuid.uuid4(), email=f"{name}@example.com", full_name=name, hashed_password="x")


def _sign_in(user: User, days_ago: int, method: str | None = "local", entity_type: str = "user") -> AuditLog:
    return AuditLog(
        id=uuid.uuid4(),
        user_id=user.id,
        user_email=user.email,
        action="login",
        entity_type=entity_type,
        summary="login",
        details={"login_method": method} if method else None,
        created_at=NOW - timedelta(days=days_ago),
    )


@pytest.mark.asyncio
async def test_only_ones_own_completed_sign_ins_are_listed_and_kept():
    async with _temp_database("login_history") as sessionmaker:
        alice, bob = _user("alice"), _user("bob")
        first, second, third = _sign_in(alice, 100, "saml"), _sign_in(alice, 200), _sign_in(alice, 300, "oidc")
        unmarked, older_unmarked = _sign_in(alice, 50, None), _sign_in(alice, 400, None)
        consent = _sign_in(alice, 1, "mcp_oauth_session")
        pending = _sign_in(alice, 2, "oidc", entity_type="mfa")
        others = _sign_in(bob, 3)
        async with sessionmaker() as db:
            db.add_all([alice, bob])
            await db.flush()
            db.add_all([first, second, third, unmarked, older_unmarked, consent, pending, others])
            await db.commit()

        async with sessionmaker() as db:
            listed = await recent_sign_ins(db, alice.id, 10)
            assert [row.id for row in listed] == [first.id, second.id, third.id]
            assert [row.method for row in listed] == ["saml", "local", "oidc"]
            assert [row.id for row in await recent_sign_ins(db, alice.id, 1)] == [first.id]
            assert await recent_sign_ins(db, alice.id, 0) == []

        async with sessionmaker() as db:
            await purge_expired_audit_logs(db, 30, keep_sign_ins=2, now=NOW)

        async with sessionmaker() as db:
            left = set((await db.execute(select(AuditLog.id))).scalars().all())
        assert {first.id, second.id, others.id} <= left
        assert third.id not in left
        # Of the sign-ins the history never shows, only the latest outlives the window: here a recent one.
        assert not {unmarked.id, older_unmarked.id} & left
