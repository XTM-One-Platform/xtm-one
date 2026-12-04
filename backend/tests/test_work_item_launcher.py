"""A work-item run acts for whoever started the run that created the item."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1 import helpers
from app.models.assignment import AssignmentRun
from app.models.user import User
from app.services.work_item_launcher import work_item_launcher

LAUNCHER = uuid.uuid4()
ORIGIN = uuid.uuid4()
ASSIGNMENT = SimpleNamespace(id=uuid.uuid4())


def _db(*, launcher_id=LAUNCHER, active=True):
    rows = {
        AssignmentRun: {ORIGIN: SimpleNamespace(triggered_by_user_id=launcher_id)},
        User: {LAUNCHER: SimpleNamespace(id=LAUNCHER, is_active=active, is_admin=False)},
    }
    return SimpleNamespace(get=AsyncMock(side_effect=lambda model, key: rows[model].get(key)))


@pytest.fixture
def reachable(monkeypatch):
    finder = AsyncMock(return_value=object())
    monkeypatch.setattr(helpers, "find_user_assignment", finder)
    return finder


async def test_the_launcher_of_the_origin_run_is_carried(reachable):
    assert await work_item_launcher(_db(), str(ORIGIN), ASSIGNMENT) == LAUNCHER
    assert reachable.await_args.args[1:] == (LAUNCHER, ASSIGNMENT.id)
    assert reachable.await_args.kwargs == {"is_admin": False}


@pytest.mark.parametrize("origin", [None, "", "not-a-uuid", uuid.uuid4()])
async def test_no_origin_run_falls_back(reachable, origin):
    assert await work_item_launcher(_db(), origin, ASSIGNMENT) is None


async def test_an_origin_run_nobody_started_falls_back(reachable):
    assert await work_item_launcher(_db(launcher_id=None), ORIGIN, ASSIGNMENT) is None


async def test_an_inactive_launcher_falls_back(reachable):
    assert await work_item_launcher(_db(active=False), ORIGIN, ASSIGNMENT) is None
    reachable.assert_not_awaited()


async def test_a_launcher_who_cannot_reach_the_assignment_falls_back(reachable):
    reachable.return_value = None
    assert await work_item_launcher(_db(), ORIGIN, ASSIGNMENT) is None
