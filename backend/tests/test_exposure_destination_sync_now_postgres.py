# SPDX-License-Identifier: Apache-2.0

"""#5058 UX r1 B1: Sync now on a destination whose run is already queued answers the card (200).

The route once rolled back on that path; a rollback expires every row of the session, and the view then
lazy-loaded the sync row outside the greenlet (``MissingGreenlet``, a 500). A mocked session cannot show
it, so the route runs here on a real session of a scratch database.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import cast

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.api.v1 import exposure_findings as route
from app.models.organization_profile import OrganizationContextSync
from app.models.user import User
from app.services import exposure_destinations as dest
from app.services.inventory import sync as osync
from sqlalchemy import Table
from tests.scratch_database import (scratch_database, with_referenced_tables,
                                    with_request_tables)

pytestmark = pytest.mark.integration


async def test_sync_now_on_a_queued_destination_answers_the_card_on_a_real_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_lock(_sync_id: uuid.UUID) -> int | None:
        return None

    async def ready(_db: object, _module: str, _user_id: object) -> tuple[bool, bool, str]:
        return True, True, ""

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(osync, "lock_seconds_left", no_lock)
    monkeypatch.setattr(dest, "readiness", ready)

    tables = with_request_tables(
        with_referenced_tables([cast(Table, OrganizationContextSync.__table__), cast(Table, User.__table__)])
    )
    async with scratch_database("syncnow", tables=tables) as scratch, scratch.sessions() as db:
        user = User(
            id=uuid.uuid4(), email=f"sync-{uuid.uuid4().hex[:8]}@test.local", full_name="Admin", hashed_password="x"
        )
        db.add(user)
        await db.flush()
        db.add(
            OrganizationContextSync(
                section=dest.SECTION,
                source="opencti",
                direction="outbound",
                filters={dest.SWITCH["opencti"]: True},
                owner_user_id=user.id,
                next_run_at=datetime.now(UTC) - timedelta(seconds=5),
            )
        )
        await db.commit()

        answer = await route.sync_destination_module_now("opencti", db=db, user=user)

    assert answer["module"] == "opencti"
    assert answer["state"] == "on"
    assert answer["run_status"] == "queued"
