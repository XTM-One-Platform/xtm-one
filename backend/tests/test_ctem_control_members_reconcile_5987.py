# SPDX-License-Identifier: Apache-2.0

"""#5987: a folded control case reconciles its members with each control read.

On ctem.one the folded ``sensor-health-nosensordata`` case kept members Defender no longer lists,
never joined devices that newly failed, and its card named the stale list. Now each control read:
closes the member issue of a device the read shows healthy (with the read as evidence), reopens one
it lists again, records and joins the devices it newly lists, and keeps per device the Defender
machine id, lastSeen and its last sensor activity (#6852: ``test_ctem_sensor_activity_6852.py``), and a
name two inventory assets carry resolves by the machine id. The boot repair re-decides the open
folded control cases on the current read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.integrations.providers.defender import control_members
from app.services import ctem_case_assets as case_assets
from app.services import ctem_device_case_fold_repair as repair
from app.services.ctem.cases import case_fold, side_finding_record, source_control_reads
from app.services.ctem.cases import control_members as ctem_control_members
from app.services.ctem.scoping import case_fix
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=UTC)
HEALTH_KEY = "restore_control:control/sensor-health-nosensordata"
IDS = {f"mac-{n}.corp": f"{n:040x}" for n in range(8)}


@pytest.fixture(autouse=True)
def _no_cache() -> Iterator[None]:
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()
    yield
    source_control_reads._CACHE.clear()
    source_control_reads._PENDING.clear()


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        keys=[HEALTH_KEY],
        remediation_kind="restore_control",
        trigger_path="control_decay",
        title="Restore the control sensor-health-nosensordata",
        created_at=NOW,
        state="new",
        vertical="cyber",
    )


class _Scalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    """Answers the two reads of the reconcile (member signals, then member issues) and records adds."""

    def __init__(self, signals: list[Any], issues: list[Any]) -> None:
        self.answers = [signals, issues]
        self.added: list[Any] = []

    async def execute(self, *_a: Any, **_k: Any) -> _Result:
        return _Result(self.answers.pop(0) if self.answers else [])

    def add(self, row: Any) -> None:
        self.added.append(row)


def _members(names: list[str], *, closed: tuple[str, ...] = ()) -> tuple[list[Any], list[Any]]:
    signals, issues = [], []
    for name in names:
        sid = uuid.uuid4()
        signals.append(
            SimpleNamespace(
                id=sid,
                trigger_path="control_decay",
                subject_ref=name,
                subject_kind="asset",
                evidence={"health_status": "nosensordata"},
            )
        )
        issues.append(SimpleNamespace(external_id=str(sid), source=SIGNAL_SOURCE, open=name not in closed))
    return signals, issues


def _read(devices: list[str], **kw: Any) -> source_control_reads.SourceRead:
    details = {d.lower(): {"device_id": IDS.get(d, ""), "last_seen": "2026-12-10T08:00:00+00:00"} for d in devices}
    return source_control_reads.SourceRead(devices=devices, details=details, tried_at="2026-12-16T19:59:00+00:00", **kw)


# --- Reconcile on each read --------------------------------------------------------


async def test_members_the_read_shows_healthy_close_with_the_read_as_evidence() -> None:
    names = [f"mac-{n}.corp" for n in range(5)]
    signals, issues = _members(names)
    db = _Session(signals, issues)
    answer = _read([*names[:3], "mac-5.corp", "mac-6.corp"])
    changed = await ctem_control_members._reconcile_control_members(db, _case(), HEALTH_KEY, answer, now=NOW)  # type: ignore[arg-type]
    assert changed == 2
    assert [m.open for m in issues] == [True, True, True, False, False]
    closed = [e for e in db.added if e.kind == "issue_closed"]
    assert len(closed) == 2
    for event in closed:
        # #6852: a health state no longer listed is not sensor activity, so it is not called recovered.
        assert event.reason.startswith(ctem_control_members.SENSOR_MEMBER_LEFT)
        assert source_control_reads.SOURCE_LABEL in event.reason and "2026-12-16T19:59:00" in event.reason
        assert "sensor-health-nosensordata" in event.reason


async def test_a_closed_member_the_read_lists_again_reopens() -> None:
    names = ["mac-0.corp", "mac-1.corp"]
    signals, issues = _members(names, closed=("mac-1.corp",))
    db = _Session(signals, issues)
    issue = f"{SIGNAL_SOURCE}:{signals[1].id}"
    db.answers.append([(issue, f"{ctem_control_members.CONTROL_MEMBER_RECOVERED}: an earlier read")])
    changed = await ctem_control_members._reconcile_control_members(db, _case(), HEALTH_KEY, _read(names), now=NOW)  # type: ignore[arg-type]
    assert changed == 1 and all(m.open for m in issues)
    assert [e.kind for e in db.added] == ["issue_reopened"]


async def test_a_member_another_pass_closed_stays_closed_when_the_read_lists_it() -> None:
    # A retired host Defender still lists: the retired-asset pass closed it, the read never reopens it.
    names = ["mac-0.corp", "mac-1.corp", "mac-2.corp"]
    signals, issues = _members(names, closed=("mac-1.corp", "mac-2.corp"))
    db = _Session(signals, issues)
    db.answers.append(
        [
            (f"{SIGNAL_SOURCE}:{signals[1].id}", f"{ctem_control_members.CONTROL_MEMBER_RECOVERED}: an earlier read"),
            (f"{SIGNAL_SOURCE}:{signals[1].id}", "Asset retired: mac-1.corp (tag decommissioned)"),
            (f"{SIGNAL_SOURCE}:{signals[2].id}", "Asset retired: mac-2.corp (tag archived)"),
        ]
    )
    changed = await ctem_control_members._reconcile_control_members(db, _case(), HEALTH_KEY, _read(names), now=NOW)  # type: ignore[arg-type]
    assert changed == 0
    assert [m.open for m in issues] == [True, False, False]
    assert db.added == []


async def test_a_listed_member_carries_the_device_id_last_seen_and_days_silent() -> None:
    signals, issues = _members(["mac-0.corp"])
    db = _Session(signals, issues)
    answer = _read(["mac-0.corp"])
    # #6852: the silence counts from the last activity, never from lastSeen.
    answer.details["mac-0.corp"]["sensor_last_event"] = "2026-12-10T07:00:00Z"
    await ctem_control_members._reconcile_control_members(db, _case(), HEALTH_KEY, answer, now=NOW)  # type: ignore[arg-type]
    evidence = signals[0].evidence
    assert evidence["device_id"] == IDS["mac-0.corp"]
    assert evidence["last_seen"] == "2026-12-10T08:00:00+00:00"
    assert evidence["days_silent"] == 6
    assert evidence["stale_policy"] == source_control_reads.STALE_POLICY_LINE


async def test_a_read_that_lists_nobody_closes_nobody() -> None:
    # The control passing is the validation's call, never a members' reconcile.
    signals, issues = _members(["mac-0.corp", "mac-1.corp"])
    db = _Session(signals, issues)
    changed = await ctem_control_members._reconcile_control_members(db, _case(), HEALTH_KEY, _read([]), now=NOW)  # type: ignore[arg-type]
    assert changed == 0 and all(m.open for m in issues)


async def test_a_read_cut_at_the_page_cap_closes_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_control_reads, "MAX_DEVICES", 2)
    signals, issues = _members(["mac-0.corp", "mac-1.corp", "mac-2.corp"])
    db = _Session(signals, issues)
    changed = await ctem_control_members._reconcile_control_members(
        cast("Any", db), _case(), HEALTH_KEY, _read(["mac-0.corp", "mac-1.corp"]), now=NOW
    )
    assert changed == 0 and all(m.open for m in issues)


async def test_the_case_ends_with_exactly_the_failing_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """The acceptance test: 5 members, the read lists 3 of them and 2 new devices."""
    case = _case()
    names = [f"mac-{n}.corp" for n in range(5)]
    signals, issues = _members(names)
    answer = _read([*names[:3], "mac-5.corp", "mac-6.corp"])
    recorded: list[Any] = []
    joined: list[Any] = []

    # _record_control_members reads (signals, history), then the reconcile reads (signals, issues).
    db = _Session([], [])
    db.answers = [[(s.evidence, s.subject_ref) for s in signals], [], signals, issues]

    async def read(_db: Any, key: str, **_k: Any) -> source_control_reads.SourceRead:
        assert key == HEALTH_KEY
        return answer

    async def record(_db: Any, _case: Any, finding: Any, **_k: Any) -> tuple[Any, None]:
        recorded.append(finding)
        return None, None

    async def join(_db: Any, _org: Any, _case: Any, _fix: Any, **_k: Any) -> int:
        joined.append(len(recorded))
        return len(recorded)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(source_control_reads, "read_source", read)
    monkeypatch.setattr(side_finding_record, "record", record)
    monkeypatch.setattr(ctem_control_members, "join_loose_control_signals", join)
    monkeypatch.setattr(ctem_control_members, "_note_source_read", nothing)
    monkeypatch.setattr(ctem_control_members, "_retitle_control_case", nothing)
    fix = case_fix.CaseFix(key=HEALTH_KEY, kind="restore_control", title=case.title)
    moved = await ctem_control_members.record_control_members(db, case, fix, now=NOW)  # type: ignore[arg-type]
    open_members = {s.subject_ref for s, m in zip(signals, issues, strict=True) if m.open}
    assert open_members | {f.subject for f in recorded} == set(answer.devices)
    assert sorted(f.subject for f in recorded) == ["mac-5.corp", "mac-6.corp"]
    # The new devices join the case in the same pass, not only as side findings.
    assert joined == [2]
    assert {f.evidence["device_id"] for f in recorded} == {IDS["mac-5.corp"], IDS["mac-6.corp"]}
    assert moved == 2 + 2 + 2


# --- The EDR telemetry cross-check -----------------------------------------------------


class _Resp:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code = status
        self._body = body
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._body


class _Http:
    def __init__(self, get: _Resp, post: _Resp | None = None) -> None:
        self._get, self._post = get, post
        self.posted: list[str] = []

    async def get(self, url: str, *, headers: Any) -> _Resp:
        return self._get

    async def post(self, url: str, *, headers: Any, json: dict[str, Any]) -> _Resp:
        self.posted.append(json["Query"])
        assert self._post is not None
        return self._post


def _machines() -> list[dict[str, Any]]:
    return [
        {"id": IDS["mac-0.corp"], "computerDnsName": "mac-0.corp", "lastSeen": "2026-12-16T19:00:00Z"},
        {"id": IDS["mac-1.corp"], "computerDnsName": "mac-1.corp", "lastSeen": "2026-12-09T10:00:00Z"},
    ]


async def test_a_device_with_recent_activity_is_not_a_member() -> None:
    events = {"Results": [{"DeviceId": IDS["mac-0.corp"], "LastEvent": "2026-12-16T19:45:00Z"}]}
    http = _Http(get=_Resp(200, {"value": _machines()}), post=_Resp(200, events))
    answer = await control_members.read_defender("t", "health", "nosensordata", client=http)
    # #6852: the read answers every device with its activity; the organization's threshold leaves one out.
    assert answer.read and answer.devices == ["mac-0.corp", "mac-1.corp"]
    applied = source_control_reads.within_threshold(answer, HEALTH_KEY, 14, now=NOW)
    assert applied.devices == ["mac-1.corp"] and applied.left_out == ["mac-0.corp"]
    assert answer.details["mac-0.corp"]["sensor_last_event"] == "2026-12-16T19:45:00Z"
    assert answer.details["mac-1.corp"]["device_id"] == IDS["mac-1.corp"]
    assert "ago(30d)" in http.posted[0] and IDS["mac-1.corp"] in http.posted[0]


async def test_a_refused_telemetry_query_keeps_every_device() -> None:
    http = _Http(get=_Resp(200, {"value": _machines()}), post=_Resp(403, {}))
    answer = await control_members.read_defender("t", "health", "nosensordata", client=http)
    assert answer.read and answer.devices == ["mac-0.corp", "mac-1.corp"]
    assert control_members.ADVANCED_QUERY_PERMISSION in answer.telemetry_error


async def test_name_variants_of_one_machine_are_one_device() -> None:
    same = IDS["mac-0.corp"]
    machines = [
        {"id": same, "computerDnsName": "MacBook Pro de Alex", "lastSeen": "2026-12-09T10:00:00Z"},
        {"id": same, "computerDnsName": "MacBook-Pro-de-Alex", "lastSeen": "2026-12-09T10:00:00Z"},
    ]
    http = _Http(get=_Resp(200, {"value": machines}), post=_Resp(200, {"Results": []}))
    answer = await control_members.read_defender("t", "health", "nosensordata", client=http)
    assert answer.devices == ["MacBook Pro de Alex"]


def test_the_telemetry_query_writes_only_machine_ids() -> None:
    assert 'DeviceId in ("' + IDS["mac-1.corp"] + '")' in control_members.telemetry_query(
        [IDS["mac-1.corp"], 'x") | take 1']
    )
    with pytest.raises(ValueError):
        control_members.telemetry_query(['x") | take 1'])


# --- Resolution by device id --------------------------------------------------------


async def test_two_same_name_assets_resolve_by_the_device_id(monkeypatch: pytest.MonkeyPatch) -> None:
    wanted = uuid.uuid4()

    async def lookup(_db: Any, _org: Any, _names: list[str]) -> Any:
        return {}, {"macbook pro de alex": {"count": 2}}

    async def by_device(_db: Any, _org: Any, devices: Any) -> dict[str, Any]:
        assert list(devices) == [IDS["mac-0.corp"]]
        return {IDS["mac-0.corp"]: (wanted, "MacBook Pro de Alex")}

    async def source_ids(_db: Any, _ids: Any) -> dict[str, Any]:
        return {str(wanted): [{"source": "defender", "external_id": IDS["mac-0.corp"]}]}

    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_a: Any) -> None:
            return None

    db = SimpleNamespace(begin_nested=lambda: _Nested())
    monkeypatch.setattr(case_assets, "lookup_names", lookup)
    monkeypatch.setattr(case_assets, "_assets_by_device_id", by_device)
    monkeypatch.setattr(case_assets, "_source_ids", source_ids)
    rows: list[dict[str, Any]] = [{"name": "MacBook Pro de Alex"}]
    await case_assets.resolve_named_rows(
        cast("Any", db),
        uuid.uuid4(),
        rows,
        device_ids={"macbook pro de alex": IDS["mac-0.corp"]},
    )
    assert rows[0]["asset_id"] == str(wanted)
    assert rows[0]["source_ids"][0]["external_id"] == IDS["mac-0.corp"]
    assert "ambiguous" not in rows[0]


# --- The boot repair ---------------------------------------------------------------


def test_the_repair_version_runs_again_for_5987() -> None:
    assert repair.UPGRADE_REPAIR_VERSION == "5987"
    assert "controls_reconciled" in repair.COUNTS


async def test_the_boot_repair_re_decides_open_folded_control_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    control, other = (
        _case(),
        SimpleNamespace(**{**vars(_case()), "keys": ["patch:CVE-2026-1"], "remediation_kind": "patch"}),
    )
    quiet = _case()
    superseded: list[tuple[Any, str]] = []

    async def open_cases(_db: Any, _vertical: str) -> list[Any]:
        return [control, other, quiet]

    async def record(_db: Any, case: Any, fix: Any, **_k: Any) -> int:
        assert fix.key == HEALTH_KEY
        return 4 if case is control else 0

    async def supersede(_db: Any, case: Any, folded: int, _p: Any, _now: Any, _counts: Any, note: str = "") -> int:
        superseded.append((case, note))
        return 1

    monkeypatch.setattr(repair, "_open_cases", open_cases)
    monkeypatch.setattr(ctem_control_members, "record_control_members", record)
    monkeypatch.setattr(case_fold, "supersede_after_fold", supersede)
    changed = await repair.reconcile_control_cases(None, "cyber", None, NOW, {})  # type: ignore[arg-type]
    assert changed == 1
    assert [c for c, _n in superseded] == [control]
    assert "4 member(s)" in superseded[0][1]
