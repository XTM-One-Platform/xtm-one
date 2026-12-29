# SPDX-License-Identifier: Apache-2.0

"""#6632 on PostgreSQL: Defender reads of a device that goes silent, comes back, or is used every day.

Each read goes through ``record_findings`` as the daily sync does: the findings layer, the routing, the gone findings
and the reopen, with the device dates of the machine row. Only the scope gate is stubbed (the case is opened by hand).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.config import settings
from app.integrations.providers.entra import signals as ctem_identity_risk
from app.integrations.providers.gitlab.code_findings import GITLAB
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.services import exposure_findings
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import case_publish, member_close, signal_admission
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.ctem.signals import signal_sources as ctem_signal_sources
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.exposure_finding_holds import DeviceActivity, activity_of
from app.services.inventory.connectors.microsoft import defender_machine_row
from tests import test_ctem_code_findings, test_ctem_identity_risk, test_ctem_scanner_findings
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

DAY = timedelta(days=1)
START = datetime(2026, 11, 24, 1, 23, tzinfo=UTC)
DEVICE = "m1"
CVE = "CVE-2026-1000"


def _record(n: int = 0, device: str = DEVICE) -> dict[str, Any]:
    cve = f"CVE-2026-{1000 + n}"
    return {
        "external_id": f"{device}:{cve}:apple/macos",
        "cve_id": cve,
        "device_id": device,
        "device_name": f"mac-{device}",
        "vendor": "apple",
        "product": "macos",
        "version": "26.6.2",
    }


KEY = _record()["external_id"]


def _activity(health: str, last_seen: datetime) -> DeviceActivity:
    return activity_of(defender_machine_row({"id": DEVICE, "healthStatus": health, "lastSeen": last_seen.isoformat()}))


@dataclass
class World:
    session: Any
    org: uuid.UUID
    clock: list[datetime]
    engine: Any

    async def read(
        self, at: datetime, records: list[dict[str, Any]], activity: DeviceActivity | None, **kw: Any
    ) -> Any:
        self.clock[0] = at
        done = await ctem_code_findings.record_findings(
            self.session,
            {DEVICE: records},
            organization_id=self.org,
            spec=ctem_code_findings.DEFENDER_TVM,
            integration_id="i1",
            activity={DEVICE: activity} if activity else {},
            **kw,
        )
        assert "error" not in done, done
        await self.session.commit()
        self.session.expire_all()
        return done

    async def open_case(self, *keys: str, state: str = "analyzing") -> uuid.UUID:
        case = CtemCase(organization_id=self.org, title="Upgrade", remediation_kind="upgrade", keys=["k"], state=state)
        self.session.add(case)
        await self.session.flush()
        wanted = CtemSignal.source_external_id.in_(keys or (KEY,))
        for signal in (await self.session.execute(select(CtemSignal).where(wanted))).scalars().all():
            signal.case_id, signal.state = case.id, "case_opened"
            self.session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        await self.session.commit()
        return case.id

    async def finding(self, key: str = KEY) -> ExposureFinding:
        found = await self.session.execute(select(ExposureFinding).where(ExposureFinding.external_id == key))
        finding: ExposureFinding = found.scalar_one()
        return finding

    async def member(self) -> bool:
        return bool((await self.session.execute(select(CtemCaseIssue.open))).scalar_one())

    async def state(self) -> str:
        return str((await self.session.execute(select(CtemCase.state))).scalar_one())


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    clock = [START]

    async def gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def publish(_events: Any) -> int:
        return 0

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", gate)
    monkeypatch.setattr(ctem_scope_gate_store, "prepare_shared_reads", nothing)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    monkeypatch.setattr(exposure_findings, "_now", lambda: clock[0])
    async with (
        scratch_database("ctemsilent", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = uuid.uuid4()
        session.add(Organization(id=org, name="Org", role="primary"))
        await session.commit()
        yield World(session, org, clock, db.engine)


async def _silent(world: World, *, last_read: datetime, contact: datetime) -> None:
    """The finding listed until *last_read*, then gone from the read of the next day, the device last seen *contact*."""
    await world.read(last_read, [_record()], _activity("Inactive", contact))
    await world.open_case()
    await world.read(last_read + DAY, [], _activity("Inactive", contact))


@pytest.mark.parametrize("days", [29, 31])
async def test_a_silent_device_keeps_its_finding_and_its_issue_open(world: World, days: int) -> None:
    contact = START
    await _silent(world, last_read=contact + timedelta(days=days - 1), contact=contact)
    finding = await world.finding()
    assert (finding.state, finding.fixed_at, finding.silent_since) == ("open", None, contact)
    assert finding.held_at == contact + timedelta(days=days)
    assert await world.member() and await world.state() == "analyzing"

    done = await world.read(contact + timedelta(days=days + 1), [], _activity("Inactive", contact))
    assert done["held"] == 1 and done["closed"] == 0
    assert (await world.finding()).held_at == contact + timedelta(days=days), "held since the first read"


async def test_a_fresh_check_in_of_a_silent_sensor_holds(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    done = await world.read(START + DAY, [], _activity("NoSensorData", START + DAY))
    finding = await world.finding()
    assert (finding.state, finding.silent_since, done["closed"]) == ("open", None, 0)
    assert finding.held_at is not None and await world.member()


async def test_a_device_used_daily_and_patched_closes_as_before(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    done = await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    assert (await world.finding()).state == "fixed" and done["closed"] == 1
    assert not await world.member() and await world.state() == "resolved"


async def test_the_first_empty_read_after_a_return_is_not_proof_and_the_second_is(world: World) -> None:
    await _silent(world, last_read=START + 28 * DAY, contact=START)
    back = START + 35 * DAY
    await world.read(back, [], _activity("Active", back - timedelta(hours=1)))
    finding = await world.finding()
    assert (finding.state, finding.returned_at) == ("open", back - timedelta(hours=1)) and await world.member()
    await world.read(back + timedelta(hours=6), [], _activity("Active", back - timedelta(hours=1)))
    assert (await world.finding()).state == "open", "the same data read again"
    await world.read(back + DAY, [], _activity("Active", back + timedelta(hours=22)))
    finding = await world.finding()
    assert (finding.state, finding.held_at, finding.returned_at) == ("fixed", None, None)
    assert not await world.member() and await world.state() == "resolved"


async def test_a_source_close_reopens_when_the_finding_is_listed_again(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    assert await world.state() == "resolved"
    done = await world.read(START + 2 * DAY, [_record()], _activity("Active", START + 2 * DAY))
    assert done["reopened"] == 1 and await world.member() and await world.state() != "resolved"
    again = await world.read(START + 3 * DAY, [_record()], _activity("Active", START + 3 * DAY))
    assert "reopened" not in again


@pytest.mark.parametrize("source", ["gitlab", "tenable", "entra"])
async def test_a_source_that_gives_no_device_dates_still_closes_what_it_no_longer_lists(
    world: World, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    async def none_excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return {}

    # No integration is connected here, which takes some sources off their path.
    monkeypatch.setattr(ctem_signal_sources, "excluded_sources", none_excluded)
    spec, full = {
        "gitlab": (GITLAB, {"77": [test_ctem_code_findings.FINDING]}),
        "tenable": (ctem_scanner_findings.scanner_spec("tenable"), test_ctem_scanner_findings._records()),
        "entra": (ctem_identity_risk.ENTRA_RISK, test_ctem_identity_risk._records()),
    }[source]
    key = next(record["external_id"] for records in full.values() for record in records)
    without = {group: [r for r in records if r["external_id"] != key] for group, records in full.items()}

    async def read(at: datetime, findings: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        world.clock[0] = at
        done = await ctem_code_findings.record_findings(
            world.session, findings, organization_id=world.org, spec=spec, integration_id="i1"
        )
        await world.session.commit()
        world.session.expire_all()
        assert "error" not in done and "held" not in done, done
        return done

    first = await read(START, full)
    assert first["recorded"] == sum(len(records) for records in full.values()), first
    await world.open_case(key)
    assert (await read(START + DAY, without))["closed"] == 1
    assert (await world.finding(key)).state == "fixed" and not await world.member()
    assert (await read(START + 2 * DAY, full))["reopened"] == 1
    assert (await world.finding(key)).state == "open" and await world.member()


async def test_a_member_closed_before_the_mark_existed_reopens(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    signal = (await world.session.execute(select(CtemSignal))).scalar_one()
    signal.decision = {k: v for k, v in (signal.decision or {}).items() if k != CLOSED_AT_SOURCE}
    await world.session.commit()
    await world.read(START + 2 * DAY, [_record()], _activity("Active", START + 2 * DAY))
    assert await world.member()


@pytest.mark.parametrize(
    ("actor", "reason"), [("5a1c3f0e-0000-4000-8000-000000000001", "not relevant"), ("system", "asset retired")]
)
async def test_a_member_closed_by_a_person_or_another_module_stays_closed(
    world: World, actor: str, reason: str
) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    case_id = await world.open_case()
    issue = (await world.session.execute(select(CtemCaseIssue))).scalar_one()
    issue.open = False
    ref = f"signal:{issue.external_id}"
    # An older source close, reopened since: only the newest close speaks.
    for minutes, kind, by, why in (
        (1, "issue_closed", "system", f"closed at source: defender {KEY}"),
        (2, "issue_reopened", "system", "reopened at source"),
        (3, "issue_closed", actor, reason),
    ):
        at = START + timedelta(minutes=minutes)
        world.session.add(CtemCaseEvent(case_id=case_id, at=at, actor=by, kind=kind, issue=ref, reason=why))
    await world.session.commit()
    done = await world.read(START + DAY, [_record()], _activity("Active", START + DAY))
    assert "reopened" not in done and not await world.member()


@pytest.mark.parametrize("state", ["accepted_risk", "resolved"])
async def test_a_case_a_person_settled_keeps_its_state(world: World, state: str) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    case_id = await world.open_case(state="analyzing")
    person = await _make_user(world.session, email="person@example.com")
    settled = {"owner_user_id": person.id, "accepted_reason": "kept offline", "accepted_until": START + 90 * DAY}
    await world.session.execute(update(CtemCase).values(state=state, **settled))
    world.session.add(CtemCaseEvent(case_id=case_id, at=START, actor=str(person.id), kind="state", to_value=state))
    await world.session.commit()
    await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    await world.read(START + 2 * DAY, [_record()], _activity("Active", START + 2 * DAY))
    assert await world.state() == state


async def test_a_finding_an_older_build_closed_on_silence_is_repaired_once(world: World) -> None:
    contact, listed = START, START + 29 * DAY
    await world.read(listed, [_record(), _record(1)], _activity("Inactive", contact))
    await world.open_case()
    # What an older build wrote: both marked fixed, the issue and its case closed at source. The second finding was
    # fixed while the device still sent data.
    await world.session.execute(update(ExposureFinding).values(state="fixed", fixed_at=listed + DAY))
    proven = ExposureFinding.external_id == _record(1)["external_id"]
    await world.session.execute(update(ExposureFinding).where(proven).values(last_seen_at=contact - DAY))
    await member_close.close_signal_members(
        world.session, organization_id=world.org, provider="defender", external_id=KEY
    )
    await world.session.commit()
    assert await world.state() == "resolved"

    done = await world.read(listed + 2 * DAY, [], _activity("Inactive", contact))
    finding = await world.finding()
    assert (finding.state, finding.fixed_at, finding.silent_since) == ("open", None, contact)
    assert (await world.finding(_record(1)["external_id"])).state == "fixed"
    assert done["reopened"] == 1 and await world.member() and await world.state() != "resolved"
    again = await world.read(listed + 3 * DAY, [], _activity("Inactive", contact))
    assert "reopened" not in again and again["closed"] == 0


async def test_a_read_continued_from_a_cut_one_still_reopens(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    cut = datetime.now(UTC) - timedelta(minutes=5)
    # The cut read had routed the finding: its signal was seen since it started.
    await world.session.execute(update(CtemSignal).values(last_seen_at=datetime.now(UTC), recorded_by="system"))
    await world.session.commit()
    done = await world.read(
        START + 2 * DAY, [_record()], _activity("Active", START + 2 * DAY), batch_size=10, resume_after=cut
    )
    assert done["resumed"] == 1 and done["reopened"] == 1 and await world.member()


async def test_a_device_that_could_not_be_written_closes_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()

    async def refused(*_a: Any, **_k: Any) -> tuple[int, int]:
        raise RuntimeError("no")

    monkeypatch.setattr(exposure_findings, "settle_device", refused)
    done = await world.read(START + DAY, [], _activity("Active", START + timedelta(hours=20)))
    assert (done["closed"], done["held"]) == (0, 1) and await world.member()


async def test_a_key_with_no_finding_of_its_own_follows_the_same_rule(world: World) -> None:
    await world.read(START, [_record()], _activity("Active", START))
    await world.open_case()
    seen = START + timedelta(hours=1)
    await world.session.execute(update(CtemSignal).values(last_seen_at=seen))
    await world.session.execute(delete(ExposureFinding))
    await world.session.commit()
    done = await world.read(START + DAY, [], _activity("Inactive", START))
    assert (done["closed"], done["held"]) == (0, 1) and await world.member()
    done = await world.read(START + 2 * DAY, [], _activity("Active", START + DAY))
    assert done["closed"] == 1 and "held" not in done


async def test_the_statements_do_not_grow_with_the_findings(world: World) -> None:
    from app.services import exposure_finding_holds
    from app.services.ctem.cases import source_reopen as ctem_source_reopen

    many = [_record(n) for n in range(60)]
    keys = [r["external_id"] for r in many]
    await world.read(START, many, _activity("Inactive", START))
    await world.open_case(*keys)
    # Closed by a person: read at every pass, never reopened.
    await world.session.execute(update(CtemCaseIssue).values(open=False))
    await world.session.commit()
    statements: list[str] = []
    event.listen(world.engine.sync_engine, "before_cursor_execute", lambda *a: statements.append(a[2]))

    async def cost(wanted: list[str]) -> int:
        statements.clear()
        scope: dict[str, Any] = {"organization_id": world.org, "provider": "defender"}
        reopened = await ctem_source_reopen.reopen_listed(world.session, listed=wanted, **scope)
        assert reopened == 0
        activity = {DEVICE: _activity("Inactive", START)}
        held = await exposure_finding_holds.held_ids(
            world.session, wanted, integration_id="i1", activity=activity, **scope
        )
        assert held == set(wanted)
        rows, _keys = exposure_findings.rows_of_read(
            {DEVICE: []}, ctem_code_findings.defender_signal_fields, trigger_path="new_vulnerability"
        )
        await exposure_findings.record(
            world.session, source_kind="sync", integration_id="i1", rows=rows, activity=activity, **scope
        )
        return len(statements)

    await cost(keys)  # the first one holds them; the next ones change nothing
    assert await cost(keys[:2]) == await cost(keys)
