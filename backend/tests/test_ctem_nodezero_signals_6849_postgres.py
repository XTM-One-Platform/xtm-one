# SPDX-License-Identifier: Apache-2.0

"""#6849 on PostgreSQL: a NodeZero finding recorded as the scheduled read records it, its case, who sees it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from app.integrations.providers.horizon3 import signals as nodezero
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.role import Role
from app.services import capabilities as caps
from app.services.builtin_tools.ctem_signals import reader_scope
from app.services.ctem.cases import case_open
from app.services.ctem.scoping import case_join, opening_pause
from app.services.ctem.signals import signal_sources as ctem_signal_sources
from app.services.ctem.signals import signals
from app.services.ctem.sources import code_findings as ctem_code_findings
from tests import test_ctem_silent_device_6632_postgres as base
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

world = base.world
CVE = "CVE-2021-44228"
ROW = {
    "vuln_id": CVE,
    "vuln_name": "Log4Shell",
    "status": "OPEN",
    "severity": "CRITICAL",
    "affected_asset_name": "srv-1",
    "ip": "10.0.0.5",
    "last_weakness_uuid": "w-1",
}
FINDING = nodezero.series_finding(ROW, {"has_proof": True}, "i-1")
KEY = FINDING["external_id"]
GROUP = KEY.split(":", 1)[0]


@pytest.fixture(autouse=True)
def _included(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _on(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_signal_sources, "excluded_sources", _none)
    monkeypatch.setattr(opening_pause, "is_on", _on)


async def _read(world: base.World, findings: list[dict[str, Any]]) -> dict[str, Any]:
    done = await ctem_code_findings.record_findings(
        world.session,
        {GROUP: findings},
        organization_id=world.org,
        spec=nodezero.SPECS["proven_cve"],
        integration_id="i-1",
    )
    assert "error" not in done, done
    await world.session.commit()
    world.session.expire_all()
    return done


async def _signal(world: base.World) -> CtemSignal:
    found: CtemSignal = (await world.session.execute(select(CtemSignal))).scalar_one()
    return found


async def test_a_proven_cve_joins_the_case_another_source_opened_on_it(world: base.World) -> None:
    assert (await _read(world, [FINDING]))["recorded"] == 1
    signal = await _signal(world)
    assert (signal.source_provider, signal.trigger_path, signal.subject_ref) == ("horizon3", "proven_exploitable", CVE)
    assert signal.evidence["integration_id"] == "i-1"
    case = CtemCase(
        organization_id=world.org,
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=[f"patch:vulnerability/{CVE.lower()}"],
        state="analyzing",
    )
    world.session.add(case)
    await world.session.flush()
    signal.state, signal.decision = "confirmed", {**(signal.decision or {}), "outcome": "case", "state": "confirmed"}
    covering = await case_join.covering_case(world.session, signal)
    assert covering is not None and covering.id == case.id
    assert await case_open.join_case(world.session, signal, case)
    members = (await world.session.execute(select(CtemCaseIssue.external_id))).scalars().all()
    assert signal.case_id == case.id and list(members) == [str(signal.id)]
    assert (await world.session.execute(select(CtemCase.id))).scalars().all() == [case.id]


async def test_a_verified_fix_closes_the_member_and_a_new_sighting_reopens_it(world: base.World) -> None:
    await _read(world, [FINDING])
    await world.open_case(KEY)
    assert (await _read(world, []))["closed"] == 1
    assert not await world.member()
    assert (await _read(world, [FINDING]))["reopened"] == 1
    assert await world.member()


async def test_the_findings_layer_files_it_under_the_machine(world: base.World) -> None:
    """UX round 1, B1: its row names the machine, a second one closes nothing, a proven fix closes it alone."""
    other = nodezero.series_finding({**ROW, "vuln_id": "CVE-2020-1472"}, {}, "i-1")

    async def _rows() -> dict[str, tuple[str, str]]:
        found = await world.session.execute(select(ExposureFinding))
        return {r.external_id: (r.asset_key, r.state) for r in found.scalars().all()}

    async def _record(groups: dict[str, list[dict[str, Any]]]) -> None:
        done = await ctem_code_findings.record_findings(
            world.session, groups, organization_id=world.org, spec=nodezero.SPECS["unproven_cve"], integration_id="i-1"
        )
        assert "error" not in done, done
        await world.session.commit()
        world.session.expire_all()

    await _record({GROUP: [FINDING]})
    await _record({other["external_id"].split(":", 1)[0]: [other]})
    assert await _rows() == {KEY: ("10.0.0.5", "open"), other["external_id"]: ("10.0.0.5", "open")}
    # The host is named by a later read: the finding moves to that name, the other one stays.
    named = nodezero.series_finding(ROW, {"affected_host": {"host_name": "srv-1"}}, "i-1")
    await _record({GROUP: [named]})
    found = (await world.session.execute(select(ExposureFinding.asset_key, ExposureFinding.state))).all()
    assert sorted(map(tuple, found)) == [("10.0.0.5", "fixed"), ("10.0.0.5", "open"), ("srv-1", "open")]
    await _record({GROUP: []})
    open_rows = {k for k, (_asset, state) in (await _rows()).items() if state == "open"}
    assert open_rows == {other["external_id"]}


async def test_a_person_without_a_ctem_right_reads_none_of_it(world: base.World) -> None:
    await _read(world, [FINDING])
    # The default role carries no CTEM right here.
    world.session.add(
        Role(name="Default", capabilities=["chat.use"], builtin_key=caps.DEFAULT_KEY, platform_default=True)
    )
    await world.session.commit()
    caps.invalidate_cache()
    seen: dict[bool, int] = {}
    for is_admin in (True, False):
        user = await _make_user(world.session, email=f"{uuid.uuid4().hex[:8]}@example.com", is_admin=is_admin)
        await world.session.commit()
        whole, block = await reader_scope(world.session, user.id, agent_reach=False)
        assert whole is is_admin, block
        _rows, total, _by = await signals.list_signals(
            world.session, organization_id=world.org, recorded_by=None if whole else str(user.id)
        )
        seen[is_admin] = total
    assert seen == {True: 1, False: 0}
