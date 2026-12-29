"""A re-route to the same owner on another basis records it (#5125).

After a routing version bump, an open case whose owner is unchanged but whose
basis now reads its own assets gets one ``owner`` event with the new reason, so
the case (and a decision worded from it) never keeps the basis of another case's
assets. The same owner for the same reason still records nothing (#3892).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.cases import case_owner as owner_of
from tests.test_ctem_case_owner import Session, _sweep

SAM = uuid.uuid4()
STALE = "asset group: All endpoints (15 of 15 affected assets)"
OWN = "asset group: All endpoints (1 of 1 devices of the case)"


def _case() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM, owner_group_id=None)


def test_the_routing_version_moved_so_the_stale_bases_are_read_again() -> None:
    assert owner_of.ROUTE_VERSION >= 5 and f"v{owner_of.ROUTE_VERSION}" == owner_of.ROUTED


@pytest.mark.asyncio
async def test_a_same_owner_reroute_on_another_basis_writes_one_owner_event(monkeypatch: pytest.MonkeyPatch) -> None:
    _sweep(monkeypatch, owner_of.Route(SAM, OWN), [])
    case = _case()
    # Reads: the open cases, the case's signals, the newest system owner event's reason and evidence.
    db = Session([case], [], [(STALE, None)])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    events = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert len(events) == 1
    event = events[0]
    assert (event.from_value, event.to_value, event.reason) == (str(SAM), str(SAM), OWN)
    evidence = json.loads(event.evidence or "{}")
    assert evidence["route"] == owner_of.ROUTE_VERSION
    assert evidence["basis"] == {"kind": "asset_group", "name": "All endpoints", "assets": 1, "affected": 1}
    assert owner_of.owner_details([event])["owner_reason"] == OWN
    assert case.owner_user_id == SAM and case.owner_routed == owner_of.ROUTED


@pytest.mark.asyncio
async def test_a_same_owner_reroute_for_the_same_reason_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _sweep(monkeypatch, owner_of.Route(SAM, OWN), [])
    case = _case()
    db = Session([case], [], [(OWN, None)])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert db.added == [] and case.owner_routed == owner_of.ROUTED


@pytest.mark.asyncio
async def test_a_case_with_no_system_owner_event_gets_none_for_the_same_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    _sweep(monkeypatch, owner_of.Route(SAM, OWN), [])
    db = Session([_case()], [], [])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert db.added == []


@pytest.mark.asyncio
async def test_a_kept_owner_never_reads_or_records_a_basis(monkeypatch: pytest.MonkeyPatch) -> None:
    _sweep(monkeypatch, owner_of.Route(), [])
    # The third read would answer a stale reason: a kept owner must not reach it.
    db = Session([_case()], [], [(STALE, None)])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 0
    assert db.added == [] and db.reads == [[(STALE, None)]]
