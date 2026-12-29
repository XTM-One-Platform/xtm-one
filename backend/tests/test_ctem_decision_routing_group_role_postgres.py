"""CTEM case decision routing reads the decide right from the group's roles (#5157).

``groups.ctem_access`` was dropped by ``r5157ctemroles01``: the routing still read
``Group.ctem_access``, raised ``AttributeError`` on every case and fell back to an
empty route ("CTEM decision routing unavailable"). A team whose role carries
``ctem.cases.decide`` now takes its case's cards, and a view-only team does not.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest

from app.services.ctem.cases import decision_route
from app.services.ctem.decisions import decision_routing as routing
from tests.test_work_item_company_recipient_2367_postgres import _decide_group
from tests.test_work_item_workspace_scope_postgres import _make_user, _temp_database

pytestmark = pytest.mark.integration


def _case(group_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), owner_user_id=None, owner_group_id=group_id, organization_id=None)


@pytest.mark.asyncio
async def test_a_team_whose_role_decides_takes_its_case_decision(caplog: pytest.LogCaptureFixture) -> None:
    async with _temp_database() as sessions:
        async with sessions() as session:
            decider = await _make_user(session, email="route-decider@example.com")
            group = await _decide_group(session, decider, decide=True)
            await session.commit()

        async with sessions() as session:
            with caplog.at_level(logging.WARNING, logger=routing.__name__):
                route = await decision_route.route_decision(session, _case(group.id))

    assert "CTEM decision routing unavailable" not in caplog.text
    assert route.via == decision_route.VIA_GROUP_OWNER
    assert route.group_ids == (str(group.id),)
    assert not route.owner_cannot_decide


@pytest.mark.asyncio
async def test_a_view_only_team_does_not_take_its_case_decision(caplog: pytest.LogCaptureFixture) -> None:
    async with _temp_database() as sessions:
        async with sessions() as session:
            viewer = await _make_user(session, email="route-viewer@example.com")
            group = await _decide_group(session, viewer, decide=False)
            await session.commit()

        async with sessions() as session:
            with caplog.at_level(logging.WARNING, logger=routing.__name__):
                route = await decision_route.route_decision(session, _case(group.id))

    assert "CTEM decision routing unavailable" not in caplog.text
    assert route.via != decision_route.VIA_GROUP_OWNER
