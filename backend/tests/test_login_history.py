"""Login history: the number shown, the licence, and what is recorded as a sign-in (no database)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.api import auth_sso
from app.api.deps import require_agentic_ai_licensed
from app.api.v1 import login_history as routes
from app.services import login_history, mfa


@pytest.mark.parametrize(("stored", "effective"), [(None, 5), (0, 0), (7, 7), (-3, 0), (999, 50)])
def test_the_number_shown_defaults_and_is_clamped(stored, effective):
    assert login_history.login_history_count(stored) == effective


@pytest.mark.parametrize("count", [-1, 51])
def test_a_number_out_of_bounds_is_refused(count):
    with pytest.raises(ValidationError):
        routes.LoginHistorySettings(count=count)


def test_every_route_requires_enterprise_edition():
    assert [d.dependency for d in routes.router.dependencies] == [require_agentic_ai_licensed]


@pytest.mark.asyncio
@pytest.mark.parametrize(("licensed", "stored", "kept"), [(False, 20, 1), (True, 20, 20), (True, 0, 1), (True, None, 5)])
async def test_the_purge_keeps_what_the_history_shows_where_licensed(monkeypatch, licensed, stored, kept):
    async def _licensed(_db):
        return licensed

    monkeypatch.setattr("app.api.v1.platform.is_agentic_ai_licensed", _licensed)
    assert await login_history.sign_ins_to_keep(object(), stored) == kept  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(("enrolled", "entity_type"), [(False, "user"), (True, "mfa")])
async def test_an_sso_sign_in_awaiting_its_second_factor_is_not_a_sign_in_yet(monkeypatch, enrolled, entity_type):
    written: dict = {}

    async def _log_audit(_db, **kwargs):
        written.update(kwargs)

    monkeypatch.setattr(auth_sso, "log_audit", _log_audit)
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="a@example.com",
        full_name="A",
        mfa_enabled=enrolled,
        mfa_secret=mfa.encrypt_secret(mfa.generate_secret()) if enrolled else None,
    )

    await auth_sso._audit_sso_sign_in(None, user, method="oidc", provider_label="OIDC", request=None)  # type: ignore[arg-type]

    assert written["entity_type"] == entity_type
    assert written["details"]["login_method"] == "oidc"
