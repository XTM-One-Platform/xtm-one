"""#3611: the remediation decision gate reads the autonomy of the fleet that owns the case.

The caller's home fleet is read only for a case no fleet owns; nothing resolved waits
(fail closed) with a reason that says so.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pytest import MonkeyPatch

from tests.test_ctem_case_tools import _REMEDIATION_OPTIONS, AGENT, SUMMARY, env  # noqa: F401 - fixture

OWNER = str(uuid.uuid4())
CALLER = uuid.uuid4()


def _fleets(
    monkeypatch: pytest.MonkeyPatch, *, owner_level: str | None, caller_level: str | None
) -> list[dict[str, Any]]:
    """The owner of the case, the caller's home fleet and their levels, faked; no threshold set."""
    from app.services import fleet_autonomy, fleet_runs
    from app.services import work_item as work_item_module
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq
    from app.services.organization import profile as organization_context

    levels = {OWNER: owner_level, str(CALLER): caller_level}

    async def _owner(_db: object, _case: object) -> dict[str, Any]:
        if owner_level is None:
            return {"slug": "ctem-loop", "name": "CTEM loop", "active": False, "fleet_id": None}
        return {"slug": "ctem-loop", "name": "CTEM loop", "active": True, "fleet_id": OWNER}

    async def _homes(_db: object, _agents: object) -> dict[uuid.UUID, SimpleNamespace]:
        return {uuid.UUID(AGENT): SimpleNamespace(fleet_id=CALLER)} if caller_level else {}

    async def _autonomy(_db: object, fleet: object) -> tuple[str, list[dict[str, str]]] | None:
        level = levels.get(str(fleet))
        if level is None:
            return None
        return level, [{"key": "ctem.remediation.decision", "impact": "high"}]

    async def _connection(_db: object, _user: object) -> tuple[str, dict[str, str]]:
        return "https://crq", {}

    async def _version(_db: object, _org: object = None) -> SimpleNamespace:
        return SimpleNamespace(profile={"risk_appetite": {"approval_threshold": None}})

    created: list[dict[str, Any]] = []

    async def _create(**kw: Any) -> dict[str, str]:
        created.append(kw)
        return {"id": "item-1"}

    monkeypatch.setattr(ctem_case_routing, "owner_view", _owner)
    monkeypatch.setattr(fleet_runs, "home_fleet_defaults_of", _homes)
    monkeypatch.setattr(fleet_autonomy, "fleet_autonomy_for_run", _autonomy)
    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", _connection)
    monkeypatch.setattr(organization_context, "current_version", _version)
    monkeypatch.setattr(work_item_module, "create_work_item", _create)
    return created


async def _decide(env: SimpleNamespace) -> dict[str, Any]:  # noqa: F811
    body: dict[str, Any] = json.loads(
        await env.call(
            "decide_ctem_case_remediation",
            case_id=str(env.case.id),
            summary=SUMMARY,
            options=_REMEDIATION_OPTIONS,
            recommendation="A",
        )
    )
    return body


async def test_no_fleet_caller_waits_on_owner_level(env: SimpleNamespace, monkeypatch: MonkeyPatch) -> None:  # noqa: F811
    created = _fleets(monkeypatch, owner_level="full_gates", caller_level=None)
    body = await _decide(env)
    assert body["decided"] is False and len(created) == 1
    assert "level full_gates, fleet CTEM loop" in body["reason"]
    assert "no fleet catalog read" not in body["reason"]


async def test_autonomous_caller_cannot_pass_owner(env: SimpleNamespace, monkeypatch: MonkeyPatch) -> None:  # noqa: F811
    created = _fleets(monkeypatch, owner_level="full_gates", caller_level="autonomous")
    body = await _decide(env)
    assert body["decided"] is False and len(created) == 1
    assert "level full_gates, fleet CTEM loop" in body["reason"]


async def test_owner_level_wins_over_stricter_caller(env: SimpleNamespace, monkeypatch: MonkeyPatch) -> None:  # noqa: F811
    created = _fleets(monkeypatch, owner_level="autonomous", caller_level="full_gates")
    body = await _decide(env)
    assert body["decided"] is True and body["option"] == "A" and created == []
    assert "level autonomous, fleet CTEM loop" in body["reason"]


async def test_no_owner_no_caller_fleet_waits(env: SimpleNamespace, monkeypatch: MonkeyPatch) -> None:  # noqa: F811
    created = _fleets(monkeypatch, owner_level=None, caller_level=None)
    body = await _decide(env)
    assert body["decided"] is False and len(created) == 1
    assert "no owning fleet resolved" in body["reason"]


async def test_unowned_case_reads_caller_fleet(env: SimpleNamespace, monkeypatch: MonkeyPatch) -> None:  # noqa: F811
    created = _fleets(monkeypatch, owner_level=None, caller_level="full_gates")
    body = await _decide(env)
    assert body["decided"] is False and len(created) == 1
    assert "level full_gates, the caller's home fleet" in body["reason"]
