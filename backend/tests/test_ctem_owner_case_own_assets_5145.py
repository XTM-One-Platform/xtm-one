# SPDX-License-Identifier: Apache-2.0
"""#5145: the owner route reads the case's own assets, the gate decision's matched hosts included.

A Defender signal names its host only in its gate decision (``reconcile.assets``), its subject
being the software. The case page shows that host as the case's one asset; the owner route read
the subject and the scope sources only, found nothing and fell back to every install of the
product (#5114), so a one-desktop case kept "All endpoints (15 of 15 affected assets)" and a
re-route to the same owner for the same reason recorded nothing (#5125).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_case_owner as owner_of
from tests.test_ctem_case_owner import Session, _no_decider, _signal

SAM = uuid.uuid4()
INSTALLS = [f"lapt-fili-{i}" for i in range(15)]
STALE = "asset group: All endpoints (15 of 15 affected assets)"
OWN = "asset group: All endpoints (1 of 1 affected assets)"


def _defender(**kw: Any) -> SimpleNamespace:
    """A Defender signal: the software is the subject, the host only in the gate decision."""
    base: dict[str, Any] = {
        "subject_kind": "software",
        "subject_ref": "7-zip",
        "decision": {"reconcile": {"assets": ["DESKTOP-QN6L1C3"]}, "scope": {"sources": []}},
    }
    base.update(kw)
    return _signal(**base)


def test_the_routing_version_moved_so_open_cases_route_on_their_own_assets() -> None:
    assert owner_of.ROUTE_VERSION >= 6 and f"v{owner_of.ROUTE_VERSION}" == owner_of.ROUTED


def test_a_defender_signal_gives_its_case_the_host_its_decision_matched() -> None:
    signal = _defender()
    assert owner_of.asset_names(signal) == []
    assert owner_of.case_signal_asset_names(signal) == ["desktop-qn6l1c3"]


def test_an_openaev_finding_id_is_never_an_asset_of_the_case() -> None:
    signal = _defender(decision={"reconcile": {"assets": ["openaev finding 1234", "web-01"]}})
    assert owner_of.case_signal_asset_names(signal) == ["web-01"]


def test_the_subject_and_scope_come_first_then_the_matched_hosts_once() -> None:
    decision = {
        "scope": {"sources": [{"from": "asset", "name": "db-02"}]},
        "reconcile": {"assets": ["DB-02", "app-03"]},
    }
    signal = _signal(decision=decision)
    assert owner_of.case_signal_asset_names(signal) == ["web-01", "db-02", "app-03"]


@pytest.mark.asyncio
async def test_case_asset_names_reads_the_matched_host_not_the_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_case_versions

    async def _installs(_db: Any, _case: Any) -> list[str]:
        return list(INSTALLS)

    monkeypatch.setattr(ctem_case_versions, "running_asset_names", _installs)
    case = object()
    assert await owner_of.case_asset_names(cast("Any", None), _defender(), case) == ["desktop-qn6l1c3"]
    # A signal naming no asset anywhere still reads the product's installs.
    bare = _defender(decision={"reconcile": {"assets": []}})
    assert len(await owner_of.case_asset_names(cast("Any", None), bare, case)) == 15


@pytest.mark.asyncio
async def test_an_open_defender_case_reroutes_on_its_own_host_and_records_the_new_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    async def routed(_db: Any, org: Any, names: Any, primaries: Any, **kw: Any) -> owner_of.Route:
        calls.append(list(names))
        return owner_of.Route(SAM, OWN if list(names) == ["desktop-qn6l1c3"] else STALE)

    async def installs(_db: Any, _signal: Any, _case: Any = None) -> list[str]:
        raise AssertionError("a case whose signal matched its host never reads the product's installs")

    async def owners(_db: Any, _org: Any) -> dict[str, str]:
        return {}

    async def no_marks(_db: Any, _open: Any) -> dict[Any, str]:
        return {}

    async def no_default(_db: Any, _org: Any) -> str:
        return ""

    monkeypatch.setattr(owner_of, "route_case", routed)
    monkeypatch.setattr(owner_of, "case_asset_names", installs)
    monkeypatch.setattr(owner_of, "primary_asset_owners", owners)
    monkeypatch.setattr(owner_of, "_fallback_marks", no_marks)
    monkeypatch.setattr(owner_of, "default_owner", no_default)
    _no_decider(monkeypatch, (SAM, "fallback: CTEM decider (administrator)"))
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), owner_user_id=SAM, owner_group_id=None)
    # Reads: the open cases, the case's signals, the newest system owner event's reason.
    db = Session([case], [_defender()], [STALE])
    assert await owner_of.route_open_cases(cast("Any", db), now=datetime.now(UTC)) == 1
    assert calls == [["desktop-qn6l1c3"]]
    events = [r for r in db.added if isinstance(r, CtemCaseEvent)]
    assert len(events) == 1 and events[0].reason == OWN
    assert case.owner_user_id == SAM and case.owner_routed == owner_of.ROUTED
