# SPDX-License-Identifier: Apache-2.0

"""#5584 reopen 3: a control case whose readings carry a count alone takes its failing devices from the source.

On ctem.one after #5634 the ``restore_control:control/scid-5091`` case held 1 member while Defender
reports 165 Macs failing the check, and the ``sensor-health-nosensordata`` case 1 member out of 6
NoSensorData machines: their readings gave a count, never a device list, so
``_record_control_members`` added nobody. Now the devices are read from Defender (the configuration
assessment, the machines in that health state) and each is recorded as a member.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.defender import control_members
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import control_members as ctem_control_members
from app.services.ctem.cases import side_finding_record, source_control_reads
from app.services.ctem.scoping import case_fix, control_signals
from app.services.ctem.sources import control_source_members as source

NOW = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)
SCID_KEY = "restore_control:control/scid-5091"
HEALTH_KEY = "restore_control:control/sensor-health-nosensordata"


@pytest.fixture(autouse=True)
def _no_cache() -> Iterator[None]:
    # The reads here run on a fake clock (now=0.0, 1.0, ...): an entry left behind would be served to a later
    # test reading on time.monotonic() while the runner's uptime is below its fake expiry (#6308 ejection).
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()
    yield
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()


def _answer(devices: list[str], name: str = "") -> source_control_reads.SourceRead:
    return source_control_reads.SourceRead(devices=devices, name=name, tried_at="2026-12-15T17:00:00+00:00")


def _case(keys: list[str]) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        keys=keys,
        remediation_kind="restore_control",
        trigger_path="control_decay",
        title="Restore the control scid-5091",
        created_at=NOW,
        state="new",
        vertical="cyber",
    )


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)

    async def execute(self, *_a: Any, **_k: Any) -> _Rows:
        return _Rows(self.answers.pop(0) if self.answers else [])


# --- The source read ------------------------------------------------------------


def test_source_control_names_the_controls_the_source_lists() -> None:
    assert source_control_reads.source_control(SCID_KEY) == ("scid", "scid-5091")
    assert source_control_reads.source_control(HEALTH_KEY) == ("health", "nosensordata")
    assert source_control_reads.source_control("restore_control:fix/intune policy") is None
    assert source_control_reads.source_control("restore_control:control/ctrl-7") is None
    assert source_control_reads.source_control("restore_control:control/sensor-health-active") is None
    assert source_control_reads.source_control("restore_control:asset/mac-1") is None


@pytest.mark.parametrize("key", [SCID_KEY, HEALTH_KEY])
def test_member_evidence_names_the_same_control(key: str) -> None:
    evidence = source_control_reads.member_evidence(key)
    assert evidence is not None and evidence["member_of_control_reading"] is True
    fix = control_signals.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
    assert fix is not None and fix.key == key


def test_the_assessment_query_reads_the_latest_failing_assessment_per_device() -> None:
    query = control_members.assessment_query("scid-5091")
    assert 'ConfigurationId == "scid-5091"' in query
    assert "arg_max(Timestamp, *) by DeviceId" in query
    assert "IsApplicable == 1 and IsCompliant == 0" in query
    with pytest.raises(ValueError):
        control_members.assessment_query('scid-1" | take 1')


class _Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Http:
    def __init__(self, post: _Resp | None = None, get: _Resp | None = None) -> None:
        self._post, self._get = post, get
        self.posted: list[dict[str, Any]] = []
        self.got: list[str] = []

    async def post(self, url: str, *, headers: Any, json: dict[str, Any]) -> _Resp:
        self.posted.append({"url": url, **json})
        assert self._post is not None
        return self._post

    async def get(self, url: str, *, headers: Any) -> _Resp:
        self.got.append(url)
        assert self._get is not None
        return self._get


async def test_a_configuration_check_reads_its_failing_devices() -> None:
    name = "Enable Gatekeeper"
    rows = [{"DeviceName": f"mac-{n}.corp", "ConfigurationName": name} for n in range(165)]
    rows.append({"DeviceName": "mac-0.corp", "ConfigurationName": name})
    http = _Http(post=_Resp(200, {"Results": rows}))
    answer = await control_members.read_defender("t", "scid", "scid-5091", client=http)
    assert answer.read and len(answer.devices) == 165 and answer.name == name
    assert http.posted[0]["url"].endswith("/advancedqueries/run")


async def test_a_health_state_reads_its_machines() -> None:
    machines = [{"id": f"m{n}", "computerDnsName": f"mac-{n}.corp", "osPlatform": "macOS"} for n in range(6)]
    http = _Http(get=_Resp(200, {"value": machines}))
    answer = await control_members.read_defender("t", "health", "nosensordata", client=http)
    assert answer.read and answer.devices == [f"mac-{n}.corp" for n in range(6)]
    assert "healthStatus%20eq%20%27NoSensorData%27" in http.got[0]


async def test_a_refused_query_and_export_name_both_permissions() -> None:
    http = _Http(post=_Resp(403, {}), get=_Resp(403, {}))
    answer = await control_members.read_defender("t", "scid", "scid-5091", client=http)
    assert answer.devices == [] and not answer.read
    assert "AdvancedQuery.Read.All" in answer.error and "HTTP 403" in answer.error


async def test_a_refused_query_falls_back_on_the_configuration_export() -> None:
    """#5584 reopen 4: AdvancedQuery.Read.All missing, the export (Vulnerability.Read.All) still lists the devices."""
    page = [
        {
            "configurationId": "scid-5091",
            "isApplicable": True,
            "isCompliant": False,
            "deviceName": f"mac-{n}",
            "configurationName": "Enable Gatekeeper",
        }
        for n in range(165)
    ]
    page += [
        {"configurationId": "scid-5091", "isApplicable": True, "isCompliant": True, "deviceName": "mac-ok"},
        {"configurationId": "scid-9", "isApplicable": True, "isCompliant": False, "deviceName": "mac-other"},
    ]
    http = _Http(post=_Resp(403, {}), get=_Resp(200, {"value": page}))
    answer = await control_members.read_defender("t", "scid", "scid-5091", client=http)
    assert answer.read and len(answer.devices) == 165 and answer.name == "Enable Gatekeeper"
    assert "mac-ok" not in answer.devices and "mac-other" not in answer.devices
    assert "SecureConfigurationsAssessmentByMachine" in http.got[0]


def test_export_failing_keeps_the_applicable_non_compliant_rows_of_its_check() -> None:
    rows = [
        {"configurationId": "SCID-5091", "isApplicable": True, "isCompliant": False, "deviceName": "a"},
        {"configurationId": "scid-5091", "isApplicable": False, "isCompliant": False, "deviceName": "b"},
        {"configurationId": "scid-5091", "isApplicable": True, "isCompliant": None, "deviceName": "c"},
    ]
    assert control_members.export_failing(rows, "scid-5091") == (["a"], "")


async def test_a_slow_read_carries_over_to_the_next_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5584 reopen 4: the sweep waits SWEEP_WAIT_SECONDS; the read goes on and the next sweep takes it."""
    gate = asyncio.Event()

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read(_bearer: str, kind: str, value: str, **_k: Any) -> source_control_reads.SourceRead:
        await gate.wait()
        return _answer(["mac-1", "mac-2"])

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    monkeypatch.setattr(control_members, "CONTROL", dataclasses.replace(control_members.CONTROL, read=read))
    monkeypatch.setattr(source_control_reads, "SWEEP_WAIT_SECONDS", 0.01)
    first = await source_control_reads.read_source(None, SCID_KEY, now=0.0)  # type: ignore[arg-type]
    assert first is not None and first.pending and not first.read
    gate.set()
    await asyncio.sleep(0)
    second = await source_control_reads.read_source(None, SCID_KEY, now=1.0)  # type: ignore[arg-type]
    assert second is not None and second.read and second.devices == ["mac-1", "mac-2"]


async def test_a_failed_read_says_why_and_when(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bearers(_db: Any) -> list[str]:
        return []

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    answer = await source_control_reads.read_source(None, SCID_KEY, now=0.0)  # type: ignore[arg-type]
    assert answer is not None and not answer.read and answer.tried_at
    text_ = ctem_control_members.source_read_text(SCID_KEY, answer)
    assert "could not be read from Microsoft Defender for Endpoint" in text_ and "Last tried" in text_


async def test_failing_devices_is_cached_and_a_failure_is_retried_later(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read(_bearer: str, kind: str, value: str, **_k: Any) -> source_control_reads.SourceRead:
        calls.append(value)
        return _answer(["mac-1"]) if len(calls) > 1 else source_control_reads.SourceRead(error="defender: HTTP 500")

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    monkeypatch.setattr(control_members, "CONTROL", dataclasses.replace(control_members.CONTROL, read=read))
    assert await source.failing_devices(None, SCID_KEY, now=0.0) == []  # type: ignore[arg-type]
    assert await source.failing_devices(None, SCID_KEY, now=1.0) == []  # type: ignore[arg-type]
    assert len(calls) == 1
    later = source_control_reads.RETRY_SECONDS + 1
    assert await source.failing_devices(None, SCID_KEY, now=later) == ["mac-1"]  # type: ignore[arg-type]
    assert await source.failing_devices(None, SCID_KEY, now=later + 1) == ["mac-1"]  # type: ignore[arg-type]
    assert len(calls) == 2


async def test_no_connected_defender_answers_no_device(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bearers(_db: Any) -> list[str]:
        return []

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    assert await source.failing_devices(None, HEALTH_KEY, now=0.0) == []  # type: ignore[arg-type]
    assert await source.failing_devices(None, "restore_control:fix/x", now=0.0) == []  # type: ignore[arg-type]


# --- The members of the case ------------------------------------------------------


def _record_into(recorded: list[Any]) -> Any:
    async def record(_db: Any, _on: Any, finding: Any, **_k: Any) -> tuple[Any, None]:
        recorded.append(finding)
        return object(), None

    return record


async def test_a_count_only_reading_takes_its_members_from_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([SCID_KEY, "restore_control:asset/mac-1"])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    reading = {"check_id": "scid-5091", "summary": "165 of 165 Macs fail scid-5091"}
    session = _Session([[(reading, "mac-1")], []])
    macs = [f"mac-{n}" for n in range(1, 166)]

    async def failing(_db: Any, key: str, **_k: Any) -> source_control_reads.SourceRead:
        assert key == SCID_KEY
        return _answer(macs, "Enable Gatekeeper")

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    _quiet_case_writes(monkeypatch)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    monkeypatch.setattr(ctem_control_members, "CONTROL_MEMBERS_PER_FOLD", 1000)
    count = await ctem_control_members.record_control_members(session, case, fix, now=NOW)  # type: ignore[arg-type]
    # mac-1 is the case's own device: 164 new members, one per failing device.
    assert count.came == 164
    assert [f.subject for f in recorded] == macs[1:]
    for finding in recorded:
        assert finding.trigger_path == "control_decay" and finding.subject_kind == "asset"
        named = control_signals.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=finding.evidence))
        assert named is not None and named.key == SCID_KEY


async def test_165_source_devices_are_recorded_within_the_fold_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5584 reopen 4: the 165 failing Macs land in one pass when the fold has time left."""
    case = _case([SCID_KEY, "restore_control:asset/mac-1"])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091"}, "mac-1")], []])
    macs = [f"mac-{n}" for n in range(1, 166)]

    async def failing(_db: Any, _key: str, **_k: Any) -> source_control_reads.SourceRead:
        return _answer(macs, "Enable Gatekeeper")

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    _quiet_case_writes(monkeypatch)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    deadline = time.monotonic() + 30
    count = await ctem_control_members.record_control_members(session, case, fix, now=NOW, deadline=deadline)  # type: ignore[arg-type]
    assert count.came == 164


async def test_member_records_stop_past_the_fold_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5584 reopen 4: past its deadline and floor the fold stops after a few records, so the sweep commits them."""
    case = _case([SCID_KEY, "restore_control:asset/mac-1"])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091"}, "mac-1")], []])
    macs = [f"mac-{n}" for n in range(1, 166)]

    async def failing(_db: Any, _key: str, **_k: Any) -> source_control_reads.SourceRead:
        return _answer(macs, "Enable Gatekeeper")

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    _quiet_case_writes(monkeypatch)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    monkeypatch.setattr(ctem_control_members, "CONTROL_MEMBER_SECONDS", 0.0)
    count = await ctem_control_members.record_control_members(  # type: ignore[arg-type]
        session, case, fix, now=NOW, deadline=time.monotonic() - 1
    )
    assert count.came == ctem_control_members.CONTROL_MEMBERS_PAST_DEADLINE
    assert [f.subject for f in recorded] == macs[1 : 1 + ctem_control_members.CONTROL_MEMBERS_PAST_DEADLINE]


async def test_a_silent_sensor_case_takes_every_machine_in_its_health_state(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([HEALTH_KEY, "restore_control:asset/mac-a"])
    fix = case_fix.CaseFix(key=HEALTH_KEY, kind="restore_control", title="Restore the EDR sensors: no sensor data")
    session = _Session([[({"summary": "health NoSensorData"}, "mac-a")], []])

    async def failing(_db: Any, _key: str, **_k: Any) -> source_control_reads.SourceRead:
        return _answer(["mac-a", "mac-b", "mac-c", "mac-d", "mac-e", "mac-f"])

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    _quiet_case_writes(monkeypatch)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    assert (await ctem_control_members.record_control_members(session, case, fix, now=NOW)).came == 5  # type: ignore[arg-type]
    assert {f.subject for f in recorded} == {"mac-b", "mac-c", "mac-d", "mac-e", "mac-f"}


async def test_a_reading_device_list_wins_over_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([SCID_KEY])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091", "devices": ["mac-1", "mac-2"]}, None)], []])

    async def failing(*_a: Any, **_k: Any) -> source_control_reads.SourceRead:
        raise AssertionError("the reading lists its devices: no source read")

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    assert (await ctem_control_members.record_control_members(session, case, fix, now=NOW)).came == 2  # type: ignore[arg-type]


async def test_a_fix_case_has_no_source_read(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "restore_control:fix/intune pua policy"
    case = _case([key])
    fix = case_fix.CaseFix(key=key, kind="restore_control", title="Restore the control: Intune PUA policy")
    session = _Session([[({"fix": "Intune PUA policy", "summary": "165 Macs"}, None)], []])

    async def failing(*_a: Any, **_k: Any) -> source_control_reads.SourceRead:
        raise AssertionError("a fix key has no source read")

    monkeypatch.setattr(source_control_reads, "read_source", failing)
    assert (await ctem_control_members.record_control_members(session, case, fix, now=NOW)).came == 0  # type: ignore[arg-type]


def _quiet_case_writes(monkeypatch: pytest.MonkeyPatch, notes: list[Any] | None = None) -> None:
    async def note(_db: Any, _case: Any, key: str, answer: Any, **_k: Any) -> None:
        if notes is not None:
            notes.append(ctem_control_members.source_read_text(key, answer))

    async def retitle(_db: Any, case: Any, key: str, answer: Any, **_k: Any) -> None:
        case.title = ctem_control_members.control_case_title(key, answer)

    monkeypatch.setattr(ctem_control_members, "_note_source_read", note)
    monkeypatch.setattr(ctem_control_members, "_retitle_control_case", retitle)


async def test_a_refused_member_is_recorded_again_a_recorded_one_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    """#5584 reopen 4: only RECORDED side-finding events count as members; an UNRECORDED one is retried."""
    case = _case([SCID_KEY])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    history = [
        (json.dumps({"source": ctem_control_members.CONTROL_MEMBER_SOURCE, "subject": "mac-1"}), side.RECORDED),
        (json.dumps({"source": ctem_control_members.CONTROL_MEMBER_SOURCE, "subject": "mac-2"}), side.UNRECORDED),
        *[(json.dumps({"source": ctem_control_members.CONTROL_MEMBER_SOURCE, "subject": "mac-3"}), side.UNRECORDED)]
        * 3,
    ]
    session = _Session([[({"check_id": "scid-5091"}, None)], history])

    async def failing(*_a: Any, **_k: Any) -> source_control_reads.SourceRead:
        return _answer(["mac-1", "mac-2", "mac-3", "mac-4"])

    recorded: list[Any] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    monkeypatch.setattr(side_finding_record, "record", _record_into(recorded))
    _quiet_case_writes(monkeypatch)
    assert (await ctem_control_members.record_control_members(session, case, fix, now=NOW)).came == 2  # type: ignore[arg-type]
    # mac-1 recorded already; mac-3 refused CONTROL_MEMBER_RETRIES times is left out.
    assert [f.subject for f in recorded] == ["mac-2", "mac-4"]


async def test_the_source_read_retitles_the_case_and_notes_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([SCID_KEY, "restore_control:asset/mac-1"])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091"}, "mac-1")], []])

    async def failing(*_a: Any, **_k: Any) -> source_control_reads.SourceRead:
        return _answer([f"mac-{n}" for n in range(1, 166)], "Enable Gatekeeper")

    notes: list[str] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    monkeypatch.setattr(side_finding_record, "record", _record_into([]))
    _quiet_case_writes(monkeypatch, notes)
    await ctem_control_members.record_control_members(session, case, fix, now=NOW)  # type: ignore[arg-type]
    assert case.title == "Restore the control Enable Gatekeeper (165 devices failing)"
    assert "asset/" not in case.title and "mac-1" not in case.title
    assert notes == [
        "Microsoft Defender for Endpoint reports 165 devices failing scid-5091. Last tried 2026-12-15T17:00:00+00:00."
    ]


async def test_a_failed_read_is_noted_and_keeps_the_title(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([SCID_KEY])
    fix = case_fix.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091"}, None)], []])
    refused = source_control_reads.SourceRead(
        error=control_members.refused_message(403, "AdvancedQuery.Read.All"), tried_at="t0"
    )

    async def failing(*_a: Any, **_k: Any) -> source_control_reads.SourceRead:
        return refused

    notes: list[str] = []
    monkeypatch.setattr(source_control_reads, "read_source", failing)
    _quiet_case_writes(monkeypatch, notes)
    assert (await ctem_control_members.record_control_members(session, case, fix, now=NOW)).came == 0  # type: ignore[arg-type]
    assert case.title == "Restore the control scid-5091"
    assert len(notes) == 1 and "AdvancedQuery.Read.All" in notes[0] and "Last tried t0" in notes[0]


def test_the_title_without_a_name_uses_the_control_id_and_the_count() -> None:
    assert (
        ctem_control_members.control_case_title(SCID_KEY, _answer(["a"]))
        == "Restore the control scid-5091 (1 device failing)"
    )
