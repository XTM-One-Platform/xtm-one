# SPDX-License-Identifier: Apache-2.0

"""#6724 on PostgreSQL: the closing line names what the pass that closes the case waits for, on the case and beside it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.cases import case_unaffected_close as close
from tests.test_asset_identity_replaced_edr_record_6627_postgres import _organization
from tests.test_ctem_old_reading_6723_postgres import BELOW, NOW, ON_FIX, WINDOWS, _at, _host, _sync, _table
from tests.test_ctem_unaffected_close_hold_6661_postgres import _case, _settle

pytestmark = pytest.mark.integration


async def _unnamed_finding(session: Any, org: uuid.UUID, case: Any, device: str, *, is_open: bool = True) -> Any:
    """A signal of *case* that names no device, whose finding is open on *device*."""
    signal = CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="defender",
        source_external_id="f1",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1001",
        dedupe_key=uuid.uuid4().hex,
        evidence={"cve": "CVE-2026-1001"},
        state="case_opened",
        decision={"outcome": "case"},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=_at(4),
        last_seen_at=_at(0.1),
        seen_count=1,
        case_id=case.id,
    )
    finding = ExposureFinding(
        organization_id=org,
        source_provider="defender",
        asset_key=device,
        main_value=device,
        finding_key="CVE-2026-1001",
        kind="vulnerability",
        software_vendor="microsoft",
        software_product="windows_11",
        external_id="f1",
        state="open",
        first_seen_at=_at(4),
        last_seen_at=_at(0.1),
    )
    session.add_all([signal, finding])
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=is_open))
    await session.flush()
    return finding


@pytest.mark.parametrize("is_open", [True, False], ids=["open-member", "member-closed-since"])
async def test_the_pass_waits_for_an_open_finding_on_a_device_no_member_names(is_open: bool) -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("ws", "ws-1", 0.1, ON_FIX), _host("lap", "lap-9", 0.1, ON_FIX))
        case = await _case(session, org, "ws-1", **WINDOWS)
        finding = await _unnamed_finding(session, org, case, "lap-9", is_open=is_open)
        await session.commit()
        table = await _table(session, case, "ws-1")
        assert (table["total"], table["added"]["total"], table["finding_only_count"]) == (1, 1, 1)
        assert table["closing"]["added_holding"] == 1
        assert table["closing"]["text"].endswith("not on this case: 1 a finding is still open on.")
        assert await _settle(session, case, NOW) is False and case.state == "waiting_decision"

        finding.state, finding.fixed_at = "fixed", _at(0.05)
        await session.commit()
        assert (await _table(session, case, "ws-1"))["closing"]["added_holding"] == 0
        assert await _settle(session, case, NOW) is True and case.resolution_kind == close.RESOLUTION


async def test_the_pass_does_not_wait_for_a_host_only_a_validation_ran_on() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("ws", "ws-1", 0.1, ON_FIX))
        ran: dict[str, Any] = {"provider": "scan", "ref": "r1", "result": "inconclusive", "at": _at(5).isoformat()}
        ran["assets"] = [{"asset_id": str(uuid.uuid4()), "name": "lab-1", "provenance": "decision"}]
        case = await _case(session, org, "ws-1", validations=[ran], **WINDOWS)
        table = await _table(session, case, "ws-1")
        assert (table["total"], table["added"]["to_act_on"], table["validation_only_count"]) == (1, 1, 1)
        assert table["closing"]["added_holding"] == 0
        assert table["closing"]["text"].endswith("1 device not on this case does not hold the close.")
        assert await _settle(session, case, NOW) is True


async def test_the_pass_waits_for_the_devices_the_inventory_adds() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, "s1", _host("ws", "ws-1", 0.1, ON_FIX), _host("lap", "lap-9", 0.1, BELOW))
        case = await _case(session, org, "ws-1", **WINDOWS)
        table = await _table(session, case, "ws-1")
        assert (table["total"], table["joined_count"], table["closing"]["added_holding"]) == (1, 1, 1)
        assert await _settle(session, case, NOW) is False


async def test_an_owner_reason_in_the_older_wording_is_no_other_reason() -> None:
    """The sweep writes no event for a wording: only another count is another reason."""
    async with _organization() as (sessions, org), sessions() as session:
        case = await _case(session, org, "ws-1", **WINDOWS)
        event = {"case_id": case.id, "actor": "system", "at": NOW, "kind": "owner", "evidence": "{}"}
        session.add(CtemCaseEvent(**event, reason="asset owner (6 of 6 affected assets)"))
        await session.commit()
        for count, moved in ((6, False), (5, True)):
            route = owner_of.Route(uuid.uuid4(), f"asset owner ({count} of {count} devices of the case)")
            assert await owner_of._basis_changed(session, case.id, route, "system") is moved
