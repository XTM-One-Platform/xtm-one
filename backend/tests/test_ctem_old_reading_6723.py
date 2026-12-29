# SPDX-License-Identifier: Apache-2.0

"""#6723: a reading below the fix is dated, and an old one is neither an exposure nor a proof of a fix (pure rules)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.openaev import inventory_reads
from app.services.ctem.assets import old_reading
from app.services.ctem.assets.old_reading import Contact
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.reporting import case_consistency as consistency
from app.services.ctem.risks import close_reasons
from app.services.inventory import asset_records as records
from app.services.inventory import platform_import as imp

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
FIX = "10.0.26200.8000"


def _at(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _judge(*contacts: Contact, read: float = 40, **over: Any) -> dict[str, Any] | None:
    reading = {"sources": ["intune"], "synced_at": _at(read).isoformat()}
    return old_reading.judge(reading, contacts, **{"now": NOW, "stale_days": 30, "named": False, **over})


GONE = Contact("intune", _at(40), _at(2))


def test_a_current_or_undated_reading_is_no_old_reading() -> None:
    assert _judge(Contact("intune", _at(3)), read=3) is None
    assert old_reading.judge({"sources": ["intune"]}, [GONE], now=NOW, stale_days=30) is None
    assert old_reading.judge(None, [GONE], now=NOW, stale_days=30) is None


@pytest.mark.parametrize(
    ("contacts", "over", "holds"),
    [
        pytest.param([GONE], {}, False, id="marked-and-silent"),
        pytest.param([Contact("intune", _at(40))], {}, True, id="still-returned"),
        pytest.param([GONE], {"named": True}, True, id="named-by-an-issue"),
        pytest.param([GONE], {"live": True}, True, id="another-live-record"),
        pytest.param([GONE, Contact("defender", _at(1))], {}, True, id="seen-since"),
        pytest.param([GONE, Contact("defender", _at(35))], {}, True, id="seen-since-then-silent"),
        pytest.param([GONE, Contact("defender", _at(60))], {}, False, id="seen-before-the-reading"),
        pytest.param([Contact("intune", _at(10), _at(2))], {"read": 10}, True, id="marked-not-yet-stale"),
    ],
)
def test_only_a_device_nothing_can_read_again_lets_the_close_go(
    contacts: list[Contact], over: dict[str, Any], holds: bool
) -> None:
    old = _judge(*contacts, **over)
    assert old is not None and old["holds_close"] is holds


def test_two_records_of_one_source_are_told_apart_by_the_date_of_the_reading() -> None:
    current, replaced = Contact("intune", _at(10)), Contact("intune", _at(90), _at(5))
    assert _judge(current, replaced, read=10) is None
    marked = _judge(Contact("intune", _at(10), _at(1)), Contact("intune", _at(90)), read=10)
    assert marked is not None and marked["missing_since"] == _at(1).isoformat()


def test_the_reason_gives_the_dates() -> None:
    old = _judge(GONE, Contact("defender", _at(1)))
    assert old is not None
    assert old_reading.reason(old) == (
        "last read below the fix on 2026-11-10 by intune, which no longer returns this device since 2026-12-18; "
        "seen by defender on 2026-12-19, needs a new reading"
    )


def test_the_reason_says_whether_the_case_waits_for_the_device() -> None:
    held, released = _judge(GONE, named=True), _judge(GONE)
    assert held is not None and released is not None
    mark = "last read below the fix on 2026-11-10 by intune, which no longer returns this device since 2026-12-18; "
    assert old_reading.reason(held) == mark + "needs a new reading"
    assert old_reading.reason(released) == (
        mark + "only the inventory names it and no source has seen it for over 30 days, the case does not wait for it"
    )


# --- the case's table


def _asset(name: str, old: dict[str, Any] | None, **over: Any) -> dict[str, Any]:
    return {
        "name": name,
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "in_inventory": True,
        "versions": ["Windows 10.0.26200.7000"],
        "status": "below_fixed",
        "affected": True,
        "version_reading": {"sources": ["intune"], "synced_at": _at(40).isoformat()},
        "old_reading": old,
        **over,
    }


COUNTS = {"stale_after_days": 30}
FIXED = {"versions": ["Windows 10.0.26200.9000"], "status": "fixed", "affected": False}


def _fold(*assets: dict[str, Any], **over: Any) -> dict[str, Any]:
    return table.fold(
        affected={"assets": list(assets)},
        findings=over.pop("findings", []),
        case_fixed_version=FIX,
        products=[("Windows 11", FIX)],
        now=NOW,
        **over,
    )


def test_the_table_counts_an_old_reading_apart_from_the_exposed() -> None:
    held, gone = _judge(Contact("intune", _at(40))), _judge(GONE)
    out = _fold(_asset("lap-1", held), _asset("lap-2", gone), _asset("lap-3", None), _asset("ws-1", None, **FIXED))
    states = {r["name"]: (r["state"], r["state_at"]) for r in out["rows"]}
    assert states["lap-1"] == states["lap-2"] == ("old_reading", _at(40).isoformat())
    assert states["lap-3"][0] == "exposed" and states["ws-1"][0] == "fixed"
    assert (out["state_counts"]["exposed"], out["state_counts"]["old_reading"]) == (1, 2)
    closing = out["closing"]
    assert closing["closable"] is False and closing["old_reading"] == COUNTS | {"holding": 1, "released": 1}
    assert "1 device last read below the fix, waiting for a new reading" in closing["blockers"]
    assert [consistency.row_contradictions(r) for r in out["rows"]] == [[], [], [], []]


def test_the_closing_line_and_the_close_pass_agree() -> None:
    gone = _judge(GONE)
    out = _fold(_asset("lap-2", gone), _asset("ws-1", None, **FIXED))
    assert out["closing"]["closable"] is True
    assert out["closing"]["text"] == (
        "Every other device is fixed, not affected or accepted: the case closes at its next check. "
        "1 device last read below the fix does not hold the close: its source no longer returns it, "
        "only the inventory names it and no source has seen it for over 30 days."
    )
    # Alone, they settle nothing: the rows say what the closing line says.
    alone = _fold(_asset("lap-2", gone), _asset("lap-4", gone))
    assert alone["closing"]["closable"] is False
    assert alone["closing"]["old_reading"] == COUNTS | {"holding": 2, "released": 0}
    assert all(r["old_reading"]["holds_close"] for r in alone["rows"])
    assert all(r["state_reason"].endswith("; needs a new reading") for r in alone["rows"])
    # Beside a device the case waits for, the one set aside stays aside.
    beside = _fold(_asset("lap-1", _judge(GONE, named=True)), _asset("lap-2", gone))
    assert beside["closing"]["old_reading"] == COUNTS | {"holding": 1, "released": 1}
    assert {r["name"]: r["old_reading"]["holds_close"] for r in beside["rows"]} == {"lap-1": True, "lap-2": False}
    aside = close_reasons.Verdict("lap-2", close.LEFT_ASIDE, "")
    assert close.settles([aside]) is False
    assert close.settles([aside, close_reasons.Verdict("ws-1", close_reasons.NOT_AFFECTED, "")]) is True


def test_a_finding_still_open_at_a_source_is_exposed_whatever_the_reading() -> None:
    finding = {
        "id": "f-1",
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "lap-2")),
        "asset_name": "lap-2",
        "state": "open",
        "last_seen_at": _at(1).isoformat(),
        "software_product": "Windows 11",
    }
    out = _fold(_asset("lap-2", _judge(GONE)), findings=[finding])
    assert out["rows"][0]["state"] == "exposed"


# --- the close pass


def _verdict(old: dict[str, Any] | None, **over: Any) -> close_reasons.Verdict:
    row = _asset("lap-2", old)
    seen = {row["asset_id"]: ("intune", _at(40))}
    return close.member_verdict({**row, **over}, now=NOW, stale_days=30, seen=seen)


def test_a_last_reading_below_the_fix_is_never_closed_by_the_stale_rule() -> None:
    named = _judge(GONE, named=True)
    verdict = _verdict(named)
    assert verdict.verdict == close.EXPOSED and "last read below the fix on 2026-11-10" in verdict.line
    assert _verdict(_judge(Contact("intune", _at(40)))).verdict == close.EXPOSED
    assert _verdict(_judge(GONE)).verdict == close.LEFT_ASIDE
    assert _verdict(_judge(GONE), open_at_source="defender").verdict == close.EXPOSED
    signalled = _verdict(_judge(GONE), signal_version="10.0.26200.7000")
    assert signalled.verdict == close.EXPOSED and "needs a new reading" in signalled.line


# --- the mark


def _entry(external_id: str) -> Any:
    row = inventory_reads.openaev_asset({"asset_id": external_id, "asset_name": external_id})
    assert row is not None
    return row


def _plan(*returned: str, truncated: bool = False, error: str | None = None, **over: Any) -> imp.ImportPlan:
    source_rows = [imp.StoredRow("a1", "a1", "s1"), imp.StoredRow("a2", "a2", "s2"), imp.StoredRow("a3", "a3", "")]
    rows = [_entry(e) for e in returned]
    read = imp.ReadResult(rows=rows, total=len(rows), truncated=truncated, error=error)
    args: dict[str, Any] = {"stored": {}, "names": {}, "source_rows": source_rows, "sync_id": "s1", **over}
    return imp.plan_record_import(
        "assets", "openaev", read, validate=records.validate_asset, organization_id=uuid.uuid4(), **args
    )


def test_a_sync_marks_only_the_records_it_wrote() -> None:
    assert _plan("a9").missing == ["a1"]
    assert _plan("a9", sync_id="s2").missing == ["a2"]
    assert _plan("a9", sync_id="").missing == []
    assert _plan("a9", marked={"a1"}).missing == []
    assert _plan("a9", remove_gone=True).missing == []


def test_only_a_complete_read_marks_and_any_read_that_returns_a_record_clears_it() -> None:
    assert _plan("a9", truncated=True).missing == [] and _plan(error="timeout").missing == []
    assert _plan("a1", truncated=True, marked={"a1", "a2"}).returned == ["a1"]
    assert _plan("a1", marked={"a1"}).has_writes
