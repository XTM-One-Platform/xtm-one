"""#4475: a CVE's inside signal reads "on a running version" only once reconcile matched a running asset."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_signal import CtemSignal
from app.services import ctem_signals as signals

RUNNING = "New vulnerability on a running version"


def _signal(lens: str, decision: dict[str, Any] | None) -> CtemSignal:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        trigger_path="new_vulnerability",
        lens=lens,
        source_provider="opencti",
        source_external_id="v1",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1",
        subject_label="CVE-2026-1",
        evidence={"cve": "CVE-2026-1"},
        dedupe_key=f"k-{lens}",
        state="new",
        decision=decision,
        seen_count=1,
        observed_at=now,
        first_seen_at=now,
        last_seen_at=now,
        created_at=now,
    )


def test_the_inside_label_follows_what_reconcile_found() -> None:
    label = signals.signal_row_label
    assert label("new_vulnerability", "inside", decided=False, asset_matched=False) == (
        signals.INSIDE_VULNERABILITY_UNRECONCILED
    )
    assert label("new_vulnerability", "inside", decided=True, asset_matched=True) == RUNNING
    assert label("new_vulnerability", "inside", decided=True, asset_matched=False) == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )
    # The world signal and every other path keep their (path, lens) label.
    assert label("new_vulnerability", "world", decided=False, asset_matched=False) == "New vulnerability published"
    assert label("new_exposure", "outside", decided=False, asset_matched=False) == "New exposure"
    # The filter options keep the path's catalog label.
    assert signals.PATH_CATALOG["new_vulnerability"][0] == RUNNING


def test_the_record_label_reads_the_decision() -> None:
    assert signals.to_dict(_signal("inside", None))["trigger_path_label"] == signals.INSIDE_VULNERABILITY_UNRECONCILED
    matched = {"outcome": "confirmed", "reason_code": "x", "reconcile": {"assets": ["srv-01"]}}
    assert signals.to_dict(_signal("inside", matched))["trigger_path_label"] == RUNNING
    none = {"outcome": "discarded", "reason_code": "x", "reconcile": {"assets": []}}
    assert signals.to_dict(_signal("inside", none))["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )
    assert signals.to_dict(_signal("world", none))["trigger_path_label"] == "New vulnerability published"


def test_the_row_label_reads_the_summary() -> None:
    row = signals.to_row_dict
    assert row(_signal("inside", None), {})["trigger_path_label"] == signals.INSIDE_VULNERABILITY_UNRECONCILED
    matched = {"outcome": "confirmed", "reason_code": "x", "reach_assets": "srv-01"}
    assert row(_signal("inside", None), matched)["trigger_path_label"] == RUNNING
    assert row(_signal("inside", None), {"outcome": "discarded", "reason_code": "x"})["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )
    assert row(_signal("world", None), {})["trigger_path_label"] == "New vulnerability published"


def test_an_incomplete_decision_is_not_yet_reconciled() -> None:
    """A decision parked until OpenCTI answers (``incomplete``) reads the neutral label, row and record."""
    parked = {"outcome": "to_validate", "reason_code": "subject_unresolved", "incomplete": True}
    record = {**parked, "reconcile": {"assets": []}}
    assert signals.to_dict(_signal("inside", record))["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_UNRECONCILED
    )
    # The row reads ``incomplete`` as JSON text from SQL.
    summary = {"outcome": "to_validate", "reason_code": "subject_unresolved", "incomplete": "true"}
    assert signals.to_row_dict(_signal("inside", None), summary)["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_UNRECONCILED
    )
    complete = {**summary, "incomplete": "false"}
    assert signals.to_row_dict(_signal("inside", None), complete)["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )


def test_version_not_verified_never_reads_running() -> None:
    """Assets joined by software name alone are kept in reconcile, but no running version is proven."""
    record = {"outcome": "to_validate", "reason_code": "version_not_verified", "reconcile": {"assets": ["srv-01"]}}
    assert signals.to_dict(_signal("inside", record))["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_VERSION_NOT_VERIFIED
    )
    summary = {"outcome": "to_validate", "reason_code": "version_not_verified", "reach_assets": "srv-01"}
    assert signals.to_row_dict(_signal("inside", None), summary)["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_VERSION_NOT_VERIFIED
    )
    # The world signal keeps its label whatever the reason.
    assert signals.to_row_dict(_signal("world", None), summary)["trigger_path_label"] == "New vulnerability published"


def test_a_reach_without_profile_assets_reads_running() -> None:
    """Review of #4481: inventory software reaches primary assets and leaves ``assets`` empty; any reach
    field places the signal in inventory, and only a decision that resolved nothing reads not found.
    """
    reaches: list[dict[str, Any]] = [
        {"assets": [], "primary_assets": [{"key": "pa"}], "primary_assets_total": 1},
        {"assets": [], "products": ["nginx"]},
        {"assets": [], "repositories": ["acme/app"]},
        {"assets": [], "asset_groups": ["web"]},
        {"assets": [], "primary_assets_named": ["billing"]},
        {"assets": [], "hosted_under": ["corp.example"]},
    ]
    for reconcile in reaches:
        record = {"outcome": "case", "reason_code": "x", "reconcile": reconcile}
        assert signals.to_dict(_signal("inside", record))["trigger_path_label"] == RUNNING, reconcile
    for key in signals.RECONCILE_REACH_KEYS:
        summary = {"outcome": "case", "reason_code": "x", f"reach_{key}": "v"}
        assert signals.to_row_dict(_signal("inside", None), summary)["trigger_path_label"] == RUNNING, key
    total = {"outcome": "case", "reason_code": "x", "reach_primary_assets_total": "2"}
    assert signals.to_row_dict(_signal("inside", None), total)["trigger_path_label"] == RUNNING
    # A decision that resolved nothing keeps the not-in-inventory label, record and row.
    unresolved = {"outcome": "discarded", "reason_code": "subject_unresolved"}
    nothing = {**unresolved, "reconcile": {"assets": [], "primary_assets_total": 0}}
    assert signals.to_dict(_signal("inside", nothing))["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )
    row = {**unresolved, "reach_primary_assets_total": "0"}
    assert signals.to_row_dict(_signal("inside", None), row)["trigger_path_label"] == (
        signals.INSIDE_VULNERABILITY_NOT_IN_INVENTORY
    )
