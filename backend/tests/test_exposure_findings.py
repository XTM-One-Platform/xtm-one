# SPDX-License-Identifier: Apache-2.0

"""Exposure findings layer (#4642): intake apart from the CTEM routing.

Pure tests of the row building and the filter, and the three switches through
the recording points with the writes faked: intake off drops, routing off keeps
the finding and creates no signal, a cut read writes and closes nothing.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.providers.tenable import findings as tenable_findings
from app.services import exposure_findings as ef
from app.services.ctem.cases import signal_record
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings as ctem_code_findings
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.ctem.sources import schedule

ORG = uuid.uuid4()
ASSET = "asset-1"


def _tenable(cve: str = "CVE-2023-0286", **extra: Any) -> dict[str, Any]:
    return {
        "provider": "tenable",
        "external_id": f"{ASSET}:{cve}:plugin-9",
        "cve": cve,
        "state": "open",
        "asset_name": "web-01",
        "identity_keys": ["aa:bb:cc:dd:ee:ff"],
        "check_id": "plugin-9",
        "severity": "high",
        "installed_version": "1.0",
        "fixed_version": "1.1",
        **extra,
    }


# ── pure ──────────────────────────────────────────────────────────────────


def test_the_finding_key_is_the_cve_then_the_check_then_the_rule_and_location() -> None:
    assert ef.finding_key({"cve_id": "cve-2024-1234", "check_id": "x"}) == "CVE-2024-1234"
    assert ef.finding_key({"check_id": "plugin-9"}) == "check:plugin-9"
    assert ef.finding_key({"rule": "sql-injection", "location": "app.py:12"}) == "code:sql-injection@app.py:12"
    assert ef.finding_key({}, ref="CVE-2022-0001") == "CVE-2022-0001"


def test_a_scanner_finding_becomes_a_vulnerability_row_with_a_stable_asset() -> None:
    fields = ctem_scanner_findings.scanner_signal_fields(_tenable())
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key=ASSET, trigger_path="new_vulnerability")
    assert row is not None
    values = row.values()
    assert (values["finding_key"], values["kind"], values["severity"]) == ("CVE-2023-0286", "vulnerability", "high")
    assert (values["installed_version"], values["fixed_version"], values["fix_available"]) == ("1.0", "1.1", True)
    assert values["asset_quality"] == "stable" and "web-01" in values["identity_keys"]


def test_a_secret_keeps_a_fingerprint_never_a_value() -> None:
    fields = {"external_id": "alert-7", "ref": "repo", "label": "secret", "evidence": {"secret": "hunter2"}}
    row = ef.from_signal_fields(fields, asset_key="repo", trigger_path="credential_leak")
    assert row is not None
    values = row.values()
    assert values["kind"] == "secret" and values["secret_fingerprint"] == ef.fingerprint("alert-7")
    assert "hunter2" not in repr(values)


def test_a_threat_or_a_rating_is_not_an_exposure_finding() -> None:
    fields = {"external_id": "x", "ref": "CVE-2023-0286", "label": "", "evidence": {}}
    assert ef.from_signal_fields(fields, asset_key="a", trigger_path="relevant_threat") is None
    assert ef.from_signal_fields(fields, asset_key="a", trigger_path="third_party_event") is None


def test_a_name_only_asset_is_weak() -> None:
    assert ef.asset_quality(["web-01"]) == "weak"
    assert ef.asset_quality(["web-01", "gitlab.example:repository:42"]) == "stable"


def test_the_list_and_the_preview_share_one_filter() -> None:
    flt = ef.FindingFilter(providers=("tenable",), kinds=("vulnerability",), kev=True, min_cvss=7.0, query="web")
    clauses = ef.filter_clauses(ORG, flt)
    text = " ".join(str(c) for c in clauses)
    for column in ("organization_id", "source_provider", "kind", "state", "kev", "cvss", "asset_key"):
        assert column in text


def test_a_source_off_every_path_is_read_only_on_demand() -> None:
    ef.clear_demand()
    assert ef.source_in_demand("tenable:sync", routed=True)
    assert not ef.source_in_demand("tenable:sync", routed=False)
    ef.register_demand(["tenable:sync"])
    assert ef.source_in_demand("tenable:sync", routed=False)
    ef.clear_demand()


def test_a_cursor_reads_back() -> None:
    last = uuid.uuid4()
    at, back = ef.parse_cursor(f"2026-12-10T11:00:00+00:00|{last}") or (None, None)
    assert back == last and at is not None
    with pytest.raises(ValueError):
        ef.parse_cursor("not-a-cursor")


# ── write ─────────────────────────────────────────────────────────────────


class _Db:
    def __init__(self) -> None:
        self.statements: list[Any] = []
        self.sync_session = object()

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return SimpleNamespace(rowcount=0, all=list)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _rows() -> dict[str, list[ef.FindingRow]]:
    fields = ctem_scanner_findings.scanner_signal_fields(_tenable())
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key=ASSET, trigger_path="new_vulnerability")
    assert row is not None
    return {ASSET: [row]}


async def test_a_cut_read_writes_and_closes_nothing() -> None:
    db = _Db()
    done = await ef.record(
        cast(AsyncSession, db),
        organization_id=ORG,
        provider="tenable",
        source_kind="sync",
        integration_id="i-1",
        rows=_rows(),
        complete=False,
    )
    assert done.as_dict() == {"written": 0, "fixed": 0, "skipped": 0, "errors": 0} and db.statements == []


async def test_a_complete_read_upserts_and_closes_the_gone_ones_of_its_asset() -> None:
    db = _Db()
    done = await ef.record(
        cast(AsyncSession, db),
        organization_id=ORG,
        provider="tenable",
        source_kind="sync",
        integration_id="I-1",
        rows=_rows(),
    )
    # one read of the asset's stored issues (#6859), one upsert, one close of the asset's gone findings, one drop of
    # the rows an older build wrote with no integration id on the same assets (#5062); then the inventory asset link
    # of the asset (#5204), which touches no state
    assert done.written == 1 and len(db.statements) >= 4
    issues, upsert, close, legacy = (str(s) for s in db.statements[:4])
    assert issues.startswith("SELECT") and not any("SET state=" in str(s) for s in db.statements[4:])
    assert "ON CONFLICT ON CONSTRAINT uq_exposure_findings_source_asset_finding" in upsert
    assert close.startswith("UPDATE exposure_findings") and "finding_key NOT IN" in close
    assert legacy.startswith("DELETE FROM exposure_findings") and "asset_key IN" in legacy


async def test_a_delivery_closes_nothing() -> None:
    db = _Db()
    await ef.record(
        cast(AsyncSession, db),
        organization_id=ORG,
        provider="github",
        source_kind="listener",
        integration_id=None,
        rows=_rows(),
        close_gone=False,
    )
    # nothing closed: the finding is written once, after the lock and the read of its other issues (#6859), and no
    # UPDATE touches a state
    written = [s for s in map(str, db.statements) if not s.startswith("SELECT")]
    assert len(written) == 1 and written[0].startswith("INSERT INTO exposure_findings")


async def test_retention_zero_keeps_every_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "exposure_findings_unused_retention_days", 0)
    db = _Db()
    assert await ef.expire_unused(cast(AsyncSession, db)) == 0 and db.statements == []
    assert await ef.expire_unused(cast(AsyncSession, db), days=30) == 0
    assert str(db.statements[0]).startswith("DELETE FROM exposure_findings")


async def test_intake_without_a_row_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _states(_db: Any) -> dict[str, bool]:
        return {"off-id": False}

    monkeypatch.setattr(ef, "intake_states", _states)
    db = cast(AsyncSession, _Db())
    assert await ef.intake_enabled(db, None) is True
    assert await ef.intake_enabled(db, "on-id") is True
    assert await ef.intake_enabled(db, "OFF-ID") is False


# ── through the recording points ──────────────────────────────────────────


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _wire(monkeypatch: pytest.MonkeyPatch, excluded: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    recorded: list[Any] = []
    kept: list[Any] = []

    async def _record_signal(_db: Any, **kw: Any) -> tuple[Any, bool]:
        recorded.append(kw)
        return SimpleNamespace(id=uuid.uuid4()), True

    async def _gate(_db: Any, _signal: Any, *, created: bool) -> pending_events.PendingEvents:
        return pending_events.PendingEvents()

    async def _excluded(_db: Any, _org: Any) -> dict[str, Any]:
        return excluded

    async def _stored(*_a: Any, **_k: Any) -> set[str]:
        return set()

    async def _record(_db: Any, **kw: Any) -> ef.RecordResult:
        kept.append(kw)
        return ef.RecordResult(written=sum(len(v) for v in kw["rows"].values()))

    async def _used(*_a: Any, **_k: Any) -> int:
        return 0

    from app.services.ctem.cases import signal_admission

    monkeypatch.setattr(signal_record, "record_signal", _record_signal)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _gate)
    monkeypatch.setattr(sources, "excluded_sources", _excluded)
    monkeypatch.setattr(ctem_code_findings, "_stored_ids", _stored)
    monkeypatch.setattr(ef, "record", _record)
    monkeypatch.setattr(ef, "mark_used", _used)
    return recorded, kept


def _read() -> dict[str, list[dict[str, Any]]]:
    return {ASSET: [_tenable()]}


@pytest.mark.usefixtures("xtm_one")
async def test_a_routed_source_keeps_the_finding_and_records_the_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded, kept = _wire(monkeypatch, {})
    counts = await ctem_code_findings.record_findings(
        cast(AsyncSession, _Db()),
        _read(),
        organization_id=ORG,
        spec=ctem_scanner_findings.scanner_spec("tenable"),
        integration_id="i-1",
    )
    assert counts["recorded"] == 1 and len(recorded) == 1
    assert len(kept) == 1 and kept[0]["integration_id"] == "i-1" and list(kept[0]["rows"]) == [ASSET]


@pytest.mark.usefixtures("xtm_one")
async def test_routing_off_keeps_the_finding_and_creates_no_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded, kept = _wire(monkeypatch, {"new_vulnerability": {("tenable", "sync")}})
    counts = await ctem_code_findings.record_findings(
        cast(AsyncSession, _Db()), _read(), organization_id=ORG, spec=ctem_scanner_findings.scanner_spec("tenable")
    )
    assert counts == {"recorded": 0, "closed": 0} and recorded == []
    assert len(kept) == 1 and kept[0]["rows"][ASSET][0].finding_key == "CVE-2023-0286"


async def test_intake_off_never_reads_the_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    async def _connected(_db: Any, _providers: Any) -> dict[str, set[str]]:
        return {"tenable": {"i-off"}}

    async def _none(_db: Any, _org: Any) -> dict[str, set[str]]:
        return {}

    async def _states(_db: Any) -> dict[str, bool]:
        return {"i-off": False}

    async def _reader(token: str) -> Any:
        read.append(token)
        raise AssertionError("an integration whose intake is off is never read")

    monkeypatch.setattr(sources, "platform_connected_ids", _connected)
    monkeypatch.setattr(sources, "excluded_integrations", _none)
    monkeypatch.setattr(ef, "intake_states", _states)
    monkeypatch.setattr(tenable_findings, "FINDINGS", dataclasses.replace(tenable_findings.FINDINGS, read=_reader))
    counts = await ctem_scanner_findings.sync_provider(cast(AsyncSession, _Db()), "tenable", ORG)
    assert counts == {"recorded": 0, "closed": 0, "failed": 0} and read == []


async def test_a_source_off_path_1_is_read_when_a_destination_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    taken: list[str] = []

    async def _slot(key: str, _s: int) -> bool:
        taken.append(key)
        return False  # no task started: the slot answer is what is asserted

    off = {"new_vulnerability": {(p, "sync") for p in ctem_scanner_findings.READERS}}
    monkeypatch.setattr(schedule, "take_slot", _slot)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    ef.clear_demand()
    assert await ctem_scanner_findings.scheduled_pass() == [] and taken == []
    ef.register_demand(["tenable:sync"])
    try:
        await ctem_scanner_findings.scheduled_pass()
        assert taken == ["ctem:scanner-sync:tenable"]
    finally:
        ef.clear_demand()


# ── intake counts (#4640) ──────────────────────────────────────────────


class _CountDb(_Db):
    def __init__(self, *answers: list[tuple[Any, ...]]) -> None:
        super().__init__()
        self._answers = list(answers)

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        rows = self._answers.pop(0) if self._answers else []
        return SimpleNamespace(all=lambda: rows)


async def test_intake_counts_are_open_findings_of_30_days_per_integration() -> None:
    from datetime import UTC, datetime

    day = datetime(2026, 12, 10, tzinfo=UTC).date()
    edge_at = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    latest = datetime(2026, 12, 10, 17, 42, tzinfo=UTC)
    db = _CountDb(
        [("I-1", 4, day), (None, 2, day), ("i-2", 0, None)],
        [("I-1", 3, edge_at), (None, 2, edge_at)],
        [("I-1", latest)],
    )
    counts = await ef.intake_counts(cast(AsyncSession, db), ORG)
    # #6248: the counts kept on write and the partial first day are added; the last sighting is read from the
    # findings (a same-day sighting does not move the counts), never from the counts.
    assert counts == {
        "i-1": {"findings_30d": 7, "last_seen_at": latest.isoformat()},
        "i-2": {"findings_30d": 0, "last_seen_at": None},
    }
    counted, edge, newest = (str(s) for s in db.statements)
    assert "ORDER BY exposure_findings.last_seen_at DESC" in newest and "LIMIT" in newest
    assert "FROM exposure_finding_counts" in counted and "GROUP BY exposure_finding_counts.integration_id" in counted
    assert "GROUP BY exposure_findings.integration_id" in edge and "exposure_findings.state =" in edge
    assert "exposure_findings.last_seen_at <" in edge


class _TimedOutDb(_CountDb):
    """Answers the counted rows, then cancels the next statement as PostgreSQL's statement timeout does."""

    def __init__(self, error: BaseException) -> None:
        from datetime import date

        super().__init__([("I-1", 4, date(2026, 12, 10))])
        self._error = error

    async def execute(self, stmt: Any) -> Any:
        if self.statements:
            self.statements.append(stmt)
            raise self._error
        return await super().execute(stmt)


class QueryCanceledError(Exception):
    """Named as asyncpg's, the shape ``is_statement_timeout`` recognises."""

    sqlstate = "57014"


async def test_a_timed_out_intake_count_is_an_error_never_zero_findings() -> None:
    """#6303: a cancelled read raises, so the Sources tab shows an error state instead of every source at 0."""
    db = _TimedOutDb(QueryCanceledError("canceling statement due to statement timeout"))
    with pytest.raises(ef.IntakeCountsUnavailableError) as raised:
        await ef.intake_counts(cast(AsyncSession, db), ORG)
    assert raised.value.code == "intake_counts_unavailable"


async def test_another_database_error_of_the_intake_count_is_raised_as_is() -> None:
    db = _TimedOutDb(RuntimeError("connection lost"))
    with pytest.raises(RuntimeError, match="connection lost"):
        await ef.intake_counts(cast(AsyncSession, db), ORG)


async def test_the_intake_route_answers_503_when_the_counts_time_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from app.api.v1 import exposure_findings as route

    async def _timed_out(*_a: Any, **_k: Any) -> Any:
        raise ef.IntakeCountsUnavailableError("The intake counts could not be read in time")

    async def _none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _primary(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(id=ORG)

    class _Rows:
        async def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(all=lambda: [])

    from app.services import exposure_finding_inventory

    monkeypatch.setattr(route, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(ef, "intake_counts", _timed_out)
    monkeypatch.setattr(ef, "intake_states", _none)
    monkeypatch.setattr(exposure_finding_inventory, "modes", _none)
    monkeypatch.setattr(route, "get_primary", _primary)
    with pytest.raises(HTTPException) as raised:
        await route.list_exposure_intake(db=cast(AsyncSession, _Rows()), user=cast(Any, None))
    assert raised.value.status_code == 503
    assert cast(dict[str, Any], raised.value.detail)["code"] == "intake_counts_unavailable"
