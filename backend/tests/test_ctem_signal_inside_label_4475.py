"""#6237 (replaces #4475): the Signal type column shows the type alone, the Signal type filter's label.

Sam, 19 Dec 2026: the type never repeats what "State and why" says ("not yet reconciled", "version not verified",
"not found in inventory"), whatever the state, the healthy ones included. One label per type, so filtering,
grouping and sorting by type agree.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_signal import CtemSignal
from app.services import ctem_signals as signals

TYPE = "New vulnerability on a running version"
STATE_WORDS = ("reconciled", "not verified", "inventory", "OpenCTI", "waiting", "retries")


def _signal(lens: str, decision: dict[str, Any] | None, state: str = "new") -> CtemSignal:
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
        state=state,
        decision=decision,
        seen_count=1,
        observed_at=now,
        first_seen_at=now,
        last_seen_at=now,
        created_at=now,
    )


DECISIONS: list[tuple[str, dict[str, Any] | None]] = [
    ("new", None),
    ("new", {"incomplete": True, "waiting_for": "opencti", "reconcile": {"cve_lookup": "OpenCTI did not answer"}}),
    ("confirmed", {"outcome": "confirmed", "reason_code": "x", "reconcile": {"assets": ["srv-01"]}}),
    ("discarded", {"outcome": "discarded", "reason_code": "subject_unresolved", "reconcile": {"assets": []}}),
    ("to_validate", {"outcome": "to_validate", "reason_code": "version_not_verified", "reconcile": {"assets": ["a"]}}),
    ("to_validate", {"outcome": "to_validate", "reason_code": "subject_unresolved", "incomplete": True}),
]


@pytest.mark.parametrize(("state", "decision"), DECISIONS)
def test_the_record_type_is_the_filter_label_whatever_the_decision(state: str, decision: dict[str, Any] | None) -> None:
    for lens in ("inside", "world"):
        label = signals.to_dict(_signal(lens, decision, state))["trigger_path_label"]
        assert label == TYPE
        assert not any(word in label for word in STATE_WORDS)


@pytest.mark.parametrize(("state", "decision"), DECISIONS)
def test_the_row_type_is_the_filter_label_whatever_the_summary(state: str, decision: dict[str, Any] | None) -> None:
    summary = {k: v for k, v in (decision or {}).items() if k in ("outcome", "reason_code")}
    if decision and decision.get("incomplete"):
        summary["incomplete"] = "true"
    for lens in ("inside", "world"):
        assert signals.to_row_dict(_signal(lens, None, state), summary)["trigger_path_label"] == TYPE


def test_a_new_row_waiting_for_reconcile_shows_the_bare_type() -> None:
    """The regression Sam saw: a New row waiting for reconcile repeated its state in the type column."""
    row = signals.to_row_dict(_signal("inside", None, "new"), {})
    assert row["trigger_path_label"] == TYPE
    assert row["state"] == "new" and row["decision"] is None  # "Waiting for reconcile" is said under State and why


def test_every_path_shows_its_catalog_label() -> None:
    for path, (label, _lens) in signals.PATH_CATALOG.items():
        assert signals.signal_type_label(path) == label
