# SPDX-License-Identifier: Apache-2.0

"""#7563: which connection signal scoring reads, on a real database: none until an administrator turns one on."""

from __future__ import annotations

import json
import uuid
from typing import Any, cast

import pytest
from sqlalchemy import Table

from app.core.security import encrypt_value
from app.models.integration import Integration
from app.models.platform_settings import PlatformSettings
from app.models.user import User
from app.services.ctem.assets import score_enrichment
from app.services.integration_state import INTEGRATION_CONNECTED
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

USER = uuid.UUID(int=7563)


def _connection(**fields: Any) -> Integration:
    values: dict[str, Any] = {
        "id": uuid.UUID(int=1),
        "user_id": USER,
        "provider": "vuln_intel",
        "name": "Vulnerability Intelligence",
        "status": INTEGRATION_CONNECTED,
        "is_company_managed": True,
        "extra_config_enc": encrypt_value(json.dumps({"use_for_signal_scoring": "on"})),
    }
    return Integration(**{**values, **fields})


@pytest.mark.asyncio
async def test_only_a_connected_company_connection_turned_on_is_read() -> None:
    tables = with_referenced_tables([cast(Table, model.__table__) for model in (User, Integration, PlatformSettings)])
    async with scratch_database("scoring_connection_7563", tables=tables) as scratch, scratch.sessions() as db:
        db.add(User(id=USER, email="admin@example.com", full_name="Admin", hashed_password="x", role="admin"))
        platform = PlatformSettings(disabled_integration_providers=[])
        db.add(platform)
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None
        assert await score_enrichment.switched_off_connection(db) is None

        row = _connection(extra_config_enc=None)  # connected before the option existed
        db.add(row)
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None
        off = await score_enrichment.switched_off_connection(db)
        assert off is not None and off.integration.id == row.id

        row.extra_config_enc = encrypt_value(json.dumps({"use_for_signal_scoring": "off"}))
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None
        off = await score_enrichment.switched_off_connection(db)
        assert off is not None and off.integration.id == row.id

        row.extra_config_enc = encrypt_value(json.dumps({"use_for_signal_scoring": "on"}))
        await db.flush()
        chosen = await score_enrichment.scoring_connection(db)
        assert chosen is not None and chosen.provider == "vuln_intel" and chosen.integration.id == row.id
        assert await score_enrichment.switched_off_connection(db) is None

        row.is_company_managed = False  # a person's own connection never scores the platform's signals
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None
        assert await score_enrichment.switched_off_connection(db) is None

        row.is_company_managed, row.status = True, "disconnected"
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None

        row.status, platform.disabled_integration_providers = INTEGRATION_CONNECTED, ["vuln_intel"]
        await db.flush()
        assert await score_enrichment.scoring_connection(db) is None
