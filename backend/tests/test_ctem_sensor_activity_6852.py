# SPDX-License-Identifier: Apache-2.0

"""#6852: only sensor activity, never a status row, takes a device out of a sensor health case.

Defender keeps writing ``DeviceInfo`` rows for a device whose sensor sends nothing. Read as activity, they closed
silent devices as recovered and kept most of them out of the case. The read now asks the tables the sensor fills,
and each organization's ``stale_after_days`` decides which devices are idle and which are silent.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.defender import control_members
from app.services.ctem.assets import live_devices
from app.services.ctem.cases import control_members as ctem_control_members
from app.services.ctem.cases import side_finding_record, source_control_reads
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import accepted_risk_fixed as accepted
from app.services.ctem.scoping import case_fix
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
NO_DATA_KEY = "restore_control:control/sensor-health-nosensordata"
INACTIVE_KEY = "restore_control:control/sensor-health-inactive"
IMPAIRED_KEY = "restore_control:control/sensor-health-impairedcommunication"
NAMES = ["mac-0", "mac-1", "mac-2"]
IDS = {name: f"{n:040x}" for n, name in enumerate(NAMES)}


def _ago(**delta: int) -> str:
    # Defender writes seven fraction digits and a Z.
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")


@pytest.fixture(autouse=True)
def _no_cache() -> Iterator[None]:
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()
    yield
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class _Defender:
    """The machines API lists every device, each checked in 5 minutes ago; the query answers *activity*."""

    def __init__(self, activity: dict[str, str], *, status: int = 200, delay: float = 0, body: Any = None) -> None:
        rows = [{"DeviceId": IDS[name], "LastEvent": at} for name, at in activity.items()]
        self._answer = _Resp(status, {"Results": rows} if body is None else body)
        self._delay = delay
        self.queries: list[str] = []

    async def get(self, url: str, *, headers: Any) -> _Resp:
        return _Resp(200, {"value": [{"id": IDS[n], "computerDnsName": n, "lastSeen": _ago(minutes=5)} for n in NAMES]})

    async def post(self, url: str, *, headers: Any, json: dict[str, Any]) -> _Resp:
        self.queries.append(json["Query"])
        await asyncio.sleep(self._delay)
        return self._answer


async def _read(http: _Defender, state: str = "nosensordata") -> source_control_reads.SourceRead:
    answer = await control_members.read_defender("t", "health", state, client=http)
    answer.tried_at = NOW.isoformat()
    return answer


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Rows:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _Db:
    def __init__(self, *answers: list[Any]) -> None:
        self.answers = list(answers)
        self.added: list[Any] = []

    async def execute(self, *_a: Any, **_k: Any) -> _Rows:
        return _Rows(self.answers.pop(0) if self.answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case(key: str = NO_DATA_KEY) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4(), keys=[key], title="Restore the EDR sensors")


def _members(*closed: str, state: str = "nosensordata") -> tuple[list[Any], list[Any]]:
    signals = [
        SimpleNamespace(
            id=uuid.uuid4(),
            trigger_path="control_decay",
            subject_ref=name,
            subject_kind="asset",
            evidence={"health_status": state},
        )
        for name in NAMES
    ]
    issues = [
        SimpleNamespace(external_id=str(s.id), source=SIGNAL_SOURCE, open=s.subject_ref not in closed) for s in signals
    ]
    return signals, issues


def _open(signals: list[Any], issues: list[Any]) -> list[str]:
    return [s.subject_ref for s, m in zip(signals, issues, strict=True) if m.open]


# --- The query -----------------------------------------------------------------------


def test_the_query_reads_the_tables_the_sensor_fills_and_no_status_table() -> None:
    query = control_members.telemetry_query([IDS["mac-0"]])
    assert "DeviceInfo" not in query and "DeviceNetworkInfo" not in query
    for table in ("Process", "Network", "File", "Logon", "ImageLoad", "Registry"):
        assert f"Device{table}Events" in query
    assert "DeviceEvents" in query
    assert f"ago({control_members.ACTIVITY_LOOKBACK_DAYS}d)" in query


# --- Who is a member -----------------------------------------------------------------


async def test_a_fresh_status_row_and_no_activity_keeps_the_device_and_its_open_issue() -> None:
    answer = source_control_reads.within_threshold(
        await _read(_Defender({"mac-1": _ago(days=2)})), NO_DATA_KEY, 7, now=NOW
    )
    assert answer.devices == ["mac-0", "mac-2"]
    assert answer.left_out == ["mac-1"]
    signals, issues = _members()
    db = _Db(signals, issues)
    await ctem_control_members._reconcile_control_members(db, _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == ["mac-0", "mac-2"]
    assert signals[0].evidence["sensor_activity"] == "none in the last 30 days"
    assert "days_silent" not in signals[0].evidence


async def test_activity_within_the_threshold_closes_the_issue_with_its_time() -> None:
    at = _ago(days=3)
    answer = source_control_reads.within_threshold(await _read(_Defender({"mac-1": at})), NO_DATA_KEY, 7, now=NOW)
    signals, issues = _members()
    db = _Db(signals, issues)
    await ctem_control_members._reconcile_control_members(db, _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    (event,) = [e for e in db.added if e.kind == "issue_closed"]
    assert event.reason.startswith(ctem_control_members.SENSOR_MEMBER_LEFT)
    assert at in event.reason and "7-day silence threshold" in event.reason
    # Idle for 3 days is not a repaired sensor.
    assert "recovered" not in event.reason and "reporting" not in event.reason


async def test_activity_older_than_the_threshold_is_silence_counted_from_it() -> None:
    answer = source_control_reads.within_threshold(
        await _read(_Defender({"mac-0": _ago(days=9, hours=1)})), NO_DATA_KEY, 7, now=NOW
    )
    assert "mac-0" in answer.devices
    signals, issues = _members()
    signals[0].evidence["days_silent"] = 0  # an earlier read counted from the check-in
    await ctem_control_members._reconcile_control_members(_Db(signals, issues), _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert signals[0].evidence["days_silent"] == 9
    assert "sensor_activity" not in signals[0].evidence


async def test_an_issue_closed_on_a_status_row_reopens_at_the_next_read() -> None:
    answer = source_control_reads.within_threshold(await _read(_Defender({})), NO_DATA_KEY, 7, now=NOW)
    signals, issues = _members("mac-0")
    before = (
        f"{ctem_control_members.CONTROL_MEMBER_RECOVERED}: read at 11:11 shows mac-0 reporting (last EDR event 11:06)"
    )
    db = _Db(signals, issues, [(f"{SIGNAL_SOURCE}:{signals[0].id}", before)])
    await ctem_control_members._reconcile_control_members(db, _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == NAMES
    assert [e.kind for e in db.added] == ["issue_reopened"]


async def test_an_issue_closed_on_activity_reopens_once_the_device_is_silent() -> None:
    answer = source_control_reads.within_threshold(
        await _read(_Defender({"mac-0": _ago(days=8)})), NO_DATA_KEY, 7, now=NOW
    )
    signals, issues = _members("mac-0")
    db = _Db(
        signals, issues, [(f"{SIGNAL_SOURCE}:{signals[0].id}", f"{ctem_control_members.SENSOR_MEMBER_LEFT}: earlier")]
    )
    await ctem_control_members._reconcile_control_members(db, _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == NAMES


async def test_a_read_at_the_cap_closes_nobody_even_with_devices_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_control_reads, "MAX_DEVICES", 3)
    answer = source_control_reads.within_threshold(
        await _read(_Defender({"mac-1": _ago(days=1)})), NO_DATA_KEY, 7, now=NOW
    )
    signals, issues = _members()
    await ctem_control_members._reconcile_control_members(_Db(signals, issues), _case(), NO_DATA_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == NAMES


# --- The threshold is the organization's ---------------------------------------------


async def test_two_organizations_apply_their_own_threshold_to_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    http = _Defender({"mac-0": _ago(days=5), "mac-1": _ago(days=1)})
    reads = 0

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read_all(_bearers: Any, _found: Any) -> source_control_reads.SourceRead:
        nonlocal reads
        reads += 1
        return await _read(http)

    strict, lenient = _case(), _case()
    days = {strict.organization_id: 2, lenient.organization_id: 7}

    async def threshold(_db: Any, organization_id: uuid.UUID) -> int:
        return days[organization_id]

    recorded: list[Any] = []

    async def record(_db: Any, case: Any, finding: Any, **_k: Any) -> tuple[None, None]:
        recorded.append((case, finding.subject))
        return None, None

    async def join(*_a: Any, **_k: Any) -> set[str]:
        return set()

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    monkeypatch.setattr(source_control_reads, "_read_all", read_all)
    monkeypatch.setattr(live_devices, "stale_after_days", threshold)
    monkeypatch.setattr(side_finding_record, "record", record)
    monkeypatch.setattr(ctem_control_members, "join_loose_control_signals", join)
    fix = case_fix.CaseFix(key=NO_DATA_KEY, kind="restore_control", title="t")
    for case in (strict, lenient, strict):
        await ctem_control_members.record_control_members(_Db(), case, fix, now=NOW)  # type: ignore[arg-type]
    # One read per control of the case (#7319), shared by both organizations.
    assert reads == 2
    members = [subject for case, subject in recorded if case is strict]
    assert members == ["mac-0", "mac-2", "mac-0", "mac-2"]
    assert [subject for case, subject in recorded if case is lenient] == ["mac-2"]


async def test_a_threshold_longer_than_the_lookback_never_leaves_out_a_device_on_a_guess() -> None:
    http = _Defender({"mac-0": _ago(days=29)})
    answer = source_control_reads.within_threshold(await _read(http), NO_DATA_KEY, 90, now=NOW)
    assert answer.left_out == ["mac-0"] and answer.devices == ["mac-1", "mac-2"]
    text = ctem_control_members.source_read_text(NO_DATA_KEY, answer)
    assert "The silence threshold is 90 days, but only 30 days of activity are kept" in text


# --- A query that does not answer -----------------------------------------------------


@pytest.mark.parametrize(
    ("http", "why"),
    [
        (_Defender({}, status=403), control_members.ADVANCED_QUERY_PERMISSION),
        (_Defender({}, status=429), "HTTP 429"),
        (_Defender({"mac-0": _ago(days=1)}, delay=5), "took too long"),
        (_Defender({}, body={}), "failed (KeyError)"),
        (_Defender({"mac-0": "yesterday"}), "an unreadable time"),
    ],
    ids=["refused", "throttled", "slow", "unreadable", "unreadable-time"],
)
async def test_an_activity_query_that_does_not_answer_judges_no_device(
    monkeypatch: pytest.MonkeyPatch, http: _Defender, why: str
) -> None:
    monkeypatch.setattr(source_control_reads, "READ_TIMEOUT_SECONDS", control_members.ACTIVITY_MARGIN_SECONDS + 0.2)
    answer = source_control_reads.within_threshold(await _read(http), NO_DATA_KEY, 7, now=NOW)
    assert answer.read and answer.devices == NAMES and answer.left_out == []
    assert why in answer.telemetry_error
    text = ctem_control_members.source_read_text(NO_DATA_KEY, answer)
    # The history row shows the first sentence alone: the reason is in it.
    assert "3 not judged" in text.split(". ")[0] and why in text
    assert source_control_reads.silence_not_read(answer, NO_DATA_KEY)
    facts = ctem_control_members.control_device_facts(
        {"health_status": "nosensordata"}, answer.details["mac-0"], now=NOW
    )
    assert facts["sensor_activity"] == "not known" and "days_silent" not in facts


# --- The other health states ----------------------------------------------------------


async def test_a_device_in_impaired_communication_stays_whatever_it_sent() -> None:
    http = _Defender({name: _ago(minutes=5) for name in NAMES})
    answer = source_control_reads.within_threshold(await _read(http, "impairedcommunication"), IMPAIRED_KEY, 7, now=NOW)
    assert answer.devices == NAMES and answer.left_out == []
    signals, issues = _members(state="impairedcommunication")
    await ctem_control_members._reconcile_control_members(
        _Db(signals, issues), _case(IMPAIRED_KEY), IMPAIRED_KEY, answer, now=NOW
    )  # type: ignore[arg-type]
    assert _open(signals, issues) == NAMES


async def test_a_refused_query_changes_nothing_for_impaired_communication() -> None:
    answer = await _read(_Defender({}, status=429), "impairedcommunication")
    assert not source_control_reads.silence_not_read(answer, IMPAIRED_KEY)
    signals, issues = _members("mac-0", state="impairedcommunication")
    left = f"{ctem_control_members.SENSOR_MEMBER_LEFT}: earlier"
    db = _Db(signals, issues, [(f"{SIGNAL_SOURCE}:{signals[0].id}", left)])
    await ctem_control_members._reconcile_control_members(db, _case(IMPAIRED_KEY), IMPAIRED_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == NAMES


async def test_a_refused_query_reopens_no_inactive_device() -> None:
    answer = await _read(_Defender({}, status=429), "inactive")
    signals, issues = _members("mac-0", state="inactive")
    left = f"{ctem_control_members.SENSOR_MEMBER_LEFT}: earlier"
    db = _Db(signals, issues, [(f"{SIGNAL_SOURCE}:{signals[0].id}", left)])
    await ctem_control_members._reconcile_control_members(db, _case(INACTIVE_KEY), INACTIVE_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert _open(signals, issues) == ["mac-1", "mac-2"] and db.added == []


@pytest.mark.parametrize(("refused", "kept"), [(True, 600.0), (False, 1800.0)], ids=["refused", "read"])
async def test_an_answer_without_the_activity_is_read_again_sooner(
    monkeypatch: pytest.MonkeyPatch, refused: bool, kept: float
) -> None:
    reads = 0

    async def bearers(_db: Any) -> list[str]:
        return ["t"]

    async def read_all(_bearers: Any, _found: Any) -> source_control_reads.SourceRead:
        nonlocal reads
        reads += 1
        return await _read(_Defender({}, status=429 if refused else 200))

    monkeypatch.setattr(source_control_reads, "_bearers", bearers)
    monkeypatch.setattr(source_control_reads, "_read_all", read_all)
    for clock, expected in ((0.0, 1), (kept - 1, 1), (kept + 1, 2)):
        await source_control_reads.read_source(None, NO_DATA_KEY, now=clock)  # type: ignore[arg-type]
        assert reads == expected


async def test_an_inactive_device_follows_the_threshold() -> None:
    http = _Defender({"mac-0": _ago(days=8), "mac-1": _ago(days=20)})
    answer = source_control_reads.within_threshold(await _read(http, "inactive"), INACTIVE_KEY, 14, now=NOW)
    assert answer.left_out == ["mac-0"] and answer.devices == ["mac-1", "mac-2"]


# --- An accepted risk (#6841) ---------------------------------------------------------


@pytest.mark.parametrize(
    "lead", [ctem_control_members.SENSOR_MEMBER_LEFT, ctem_control_members.CONTROL_MEMBER_RECOVERED]
)
def test_a_control_read_close_never_proves_an_accepted_risk_fixed(lead: str) -> None:
    event = SimpleNamespace(kind="issue_closed", actor=SYSTEM_ACTOR, reason=f"{lead}: mac-0", evidence=None, at=NOW)
    signal = SimpleNamespace(evidence={"health_status": "nosensordata"}, decision={})
    assert accepted.is_proof(event, signal) is False


# --- What the case says ---------------------------------------------------------------


async def test_the_note_gives_the_listed_left_out_and_silent_counts() -> None:
    http = _Defender({"mac-0": _ago(days=1), "mac-1": _ago(days=2)})
    answer = source_control_reads.within_threshold(await _read(http), NO_DATA_KEY, 7, now=NOW)
    text = ctem_control_members.source_read_text(NO_DATA_KEY, answer)
    assert "3 listed, 2 left out with sensor activity in the last 7 days, 1 silent." in text
