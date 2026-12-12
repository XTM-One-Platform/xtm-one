# SPDX-License-Identifier: Apache-2.0

"""#5043 PR 2: the organization name of Settings is the primary organization's, read and renamed there.

The primary organization is created at startup with a neutral name; Settings > Organization shows
that name in its name field before any profile is saved, and a save of the name alone (every
other field empty) renames the primary rather than leaving the startup name behind.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.v1 import organization_context as route
from app.services import organization_context as org_context
from app.services import organizations as orgs


async def _counts(_db: Any, _organization_id: Any) -> dict[str, int]:
    return {}


async def test_the_name_field_shows_the_primary_name_before_any_save(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_version(_db: Any, _organization_id: Any = None) -> Any:
        return None, org_context.parse_profile({})

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4(), name="My organization")

    monkeypatch.setattr(org_context, "current_profile", no_version)
    monkeypatch.setattr(org_context, "asset_list_counts", _counts)
    monkeypatch.setattr(route, "get_primary_organization", primary)
    answer = await route.get_organization_context(db=None, _user=None)  # type: ignore[arg-type]
    assert answer.profile["name"] == "My organization"
    assert answer.revision is None


async def test_a_saved_name_wins_over_the_primary_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def saved(_db: Any, _organization_id: Any = None) -> Any:
        return None, org_context.parse_profile({"name": "Acme"})

    async def must_not_read(_db: Any) -> Any:
        raise AssertionError("a saved name is answered as saved")

    monkeypatch.setattr(org_context, "current_profile", saved)
    monkeypatch.setattr(org_context, "asset_list_counts", _counts)
    monkeypatch.setattr(route, "get_primary_organization", must_not_read)
    answer = await route.get_organization_context(db=None, _user=None)  # type: ignore[arg-type]
    assert answer.profile["name"] == "Acme"


@pytest.mark.integration
async def test_a_name_only_save_renames_the_startup_primary() -> None:
    from sqlalchemy import select

    from app.models.organization import Organization
    from tests.scratch_database import ALL_TABLES, scratch_database

    # save_version reads the asset records and imports of the organization: the whole schema.
    async with scratch_database("primaryname5043", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            startup = await orgs.ensure_primary(session)
            await session.commit()
        async with db.sessions() as session:
            row = await org_context.save_version(
                session, org_context.parse_profile({"name": "  Acme  "}), source="form", author_user_id=None
            )
            await session.commit()
            assert row.organization_id == startup.id
        async with db.sessions() as session:
            names = (await session.execute(select(Organization.name).where(Organization.role == "primary"))).all()
            assert [n for (n,) in names] == ["Acme"]
