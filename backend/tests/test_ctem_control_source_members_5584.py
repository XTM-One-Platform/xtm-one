# SPDX-License-Identifier: Apache-2.0

"""#5584 reopen 3: a control case whose readings carry a count alone takes its failing devices from the source.

On ctem.one after #5634 the ``restore_control:control/scid-5091`` case held 1 member while Defender
reports 165 Macs failing the check, and the ``sensor-health-nosensordata`` case 1 member out of 6
NoSensorData machines: their readings gave a count, never a device list, so
``_record_control_members`` added nobody. Now the devices are read from Defender (the configuration
assessment, the machines in that health state) and each is recorded as a member.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_loop as loop
from app.services import ctem_case_side_findings as side
from app.services import ctem_control_source_members as source

NOW = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)
SCID_KEY = "restore_control:control/scid-5091"
HEALTH_KEY = "restore_control:control/sensor-health-nosensordata"


@pytest.fixture(autouse=True)
def _no_cache() -> None:
    source._CACHE.clear()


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
    assert source.source_control(SCID_KEY) == ("scid", "scid-5091")
    assert source.source_control(HEALTH_KEY) == ("health", "nosensordata")
    assert source.source_control("restore_control:fix/intune policy") is None
    assert source.source_control("restore_control:control/ctrl-7") is None
    assert source.source_control("restore_control:control/sensor-health-active") is None
    assert source.source_control("restore_control:asset/mac-1") is None


@pytest.mark.parametrize("key", [SCID_KEY, HEALTH_KEY])
def test_member_evidence_names_the_same_control(key: str) -> None:
    evidence = source.member_evidence(key)
    assert evidence is not None and evidence["member_of_control_reading"] is True
    fix = loop.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
    assert fix is not None and fix.key == key


def test_the_assessment_query_reads_the_latest_failing_assessment_per_device() -> None:
    query = source.assessment_query("scid-5091")
    assert 'ConfigurationId == "scid-5091"' in query
    assert "arg_max(Timestamp, *) by DeviceId" in query
    assert "IsApplicable == 1 and IsCompliant == 0" in query
    with pytest.raises(ValueError):
        source.assessment_query('scid-1" | take 1')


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
    rows = [{"DeviceName": f"mac-{n}.corp"} for n in range(165)] + [{"DeviceName": "mac-0.corp"}]
    http = _Http(post=_Resp(200, {"Results": rows}))
    devices, err = await source.read_defender("t", "scid", "scid-5091", client=http)
    assert err == "" and len(devices) == 165
    assert http.posted[0]["url"].endswith("/advancedqueries/run")


async def test_a_health_state_reads_its_machines() -> None:
    machines = [{"id": f"m{n}", "computerDnsName": f"mac-{n}.corp", "osPlatform": "macOS"} for n in range(6)]
    http = _Http(get=_Resp(200, {"value": machines}))
    devices, err = await source.read_defender("t", "health", "nosensordata", client=http)
    assert err == "" and devices == [f"mac-{n}.corp" for n in range(6)]
    assert "healthStatus%20eq%20%27NoSensorData%27" in http.got[0]


async def test_a_refused_read_answers_no_device_and_the_reason() -> None:
    http = _Http(post=_Resp(403, {}))
    devices, err = await source.read_defender("t", "scid", "scid-5091", client=http)
    assert devices == [] and err


async def test_failing_devices_is_cached_and_a_failure_is_retried_later(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read(_bearer: str, kind: str, value: str, **_k: Any) -> tuple[list[str], str]:
        calls.append(value)
        return (["mac-1"], "") if len(calls) > 1 else ([], "defender: HTTP 500")

    monkeypatch.setattr(source, "_bearers", bearers)
    monkeypatch.setattr(source, "read_defender", read)
    assert await source.failing_devices(None, SCID_KEY, now=0.0) == []  # type: ignore[arg-type]
    assert await source.failing_devices(None, SCID_KEY, now=1.0) == []  # type: ignore[arg-type]
    assert len(calls) == 1
    later = source.RETRY_SECONDS + 1
    assert await source.failing_devices(None, SCID_KEY, now=later) == ["mac-1"]  # type: ignore[arg-type]
    assert await source.failing_devices(None, SCID_KEY, now=later + 1) == ["mac-1"]  # type: ignore[arg-type]
    assert len(calls) == 2


async def test_no_connected_defender_answers_no_device(monkeypatch: pytest.MonkeyPatch) -> None:
    async def bearers(_db: Any) -> list[str]:
        return []

    monkeypatch.setattr(source, "_bearers", bearers)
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
    fix = loop.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    reading = {"check_id": "scid-5091", "summary": "165 of 165 Macs fail scid-5091"}
    session = _Session([[(reading, "mac-1")], []])
    macs = [f"mac-{n}" for n in range(1, 166)]

    async def failing(_db: Any, key: str, **_k: Any) -> list[str]:
        assert key == SCID_KEY
        return macs

    recorded: list[Any] = []
    monkeypatch.setattr(source, "failing_devices", failing)
    monkeypatch.setattr(side, "record", _record_into(recorded))
    monkeypatch.setattr(loop, "CONTROL_MEMBERS_PER_FOLD", 1000)
    count = await loop._record_control_members(session, case, fix, now=NOW)  # type: ignore[arg-type]
    # mac-1 is the case's own device: 164 new members, one per failing device.
    assert count == 164
    assert [f.subject for f in recorded] == macs[1:]
    for finding in recorded:
        assert finding.trigger_path == "control_decay" and finding.subject_kind == "asset"
        named = loop.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=finding.evidence))
        assert named is not None and named.key == SCID_KEY


async def test_a_silent_sensor_case_takes_every_machine_in_its_health_state(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([HEALTH_KEY, "restore_control:asset/mac-a"])
    fix = loop.CaseFix(key=HEALTH_KEY, kind="restore_control", title="Restore the EDR sensors: no sensor data")
    session = _Session([[({"summary": "health NoSensorData"}, "mac-a")], []])

    async def failing(_db: Any, _key: str, **_k: Any) -> list[str]:
        return ["mac-a", "mac-b", "mac-c", "mac-d", "mac-e", "mac-f"]

    recorded: list[Any] = []
    monkeypatch.setattr(source, "failing_devices", failing)
    monkeypatch.setattr(side, "record", _record_into(recorded))
    assert await loop._record_control_members(session, case, fix, now=NOW) == 5  # type: ignore[arg-type]
    assert {f.subject for f in recorded} == {"mac-b", "mac-c", "mac-d", "mac-e", "mac-f"}


async def test_a_reading_device_list_wins_over_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case([SCID_KEY])
    fix = loop.CaseFix(key=SCID_KEY, kind="restore_control", title=case.title)
    session = _Session([[({"check_id": "scid-5091", "devices": ["mac-1", "mac-2"]}, None)], []])

    async def failing(*_a: Any, **_k: Any) -> list[str]:
        raise AssertionError("the reading lists its devices: no source read")

    recorded: list[Any] = []
    monkeypatch.setattr(source, "failing_devices", failing)
    monkeypatch.setattr(side, "record", _record_into(recorded))
    assert await loop._record_control_members(session, case, fix, now=NOW) == 2  # type: ignore[arg-type]


async def test_a_fix_case_has_no_source_read(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "restore_control:fix/intune pua policy"
    case = _case([key])
    fix = loop.CaseFix(key=key, kind="restore_control", title="Restore the control: Intune PUA policy")
    session = _Session([[({"fix": "Intune PUA policy", "summary": "165 Macs"}, None)], []])

    async def failing(*_a: Any, **_k: Any) -> list[str]:
        raise AssertionError("a fix key has no source read")

    monkeypatch.setattr(source, "failing_devices", failing)
    assert await loop._record_control_members(session, case, fix, now=NOW) == 0  # type: ignore[arg-type]
