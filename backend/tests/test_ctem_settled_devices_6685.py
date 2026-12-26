# SPDX-License-Identifier: Apache-2.0

"""#6685: which devices a signal names, where an affected version is proven, and the reason a hold gives."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_settled_devices as devices
from app.services import ctem_settled_relevance as settled

NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
BELOW = {"running_version": "1.2.0", "fixed_version": "1.4.0"}


def _signal(evidence: dict[str, Any], *hops: dict[str, Any], **over: Any) -> Any:
    decision = {"reconcile": {"assets": [], "primary_assets": list(hops)}}
    base = {"subject_kind": "vulnerability", "subject_ref": "CVE-2026-1001", "evidence": evidence, "decision": decision}
    return SimpleNamespace(**{**base, **over})


def test_the_devices_come_from_the_evidence_when_the_stored_asset_list_is_capped() -> None:
    decision = {"reconcile": {"assets": ["LAP-B", "lap-b"], "assets_capped": True}}
    named = devices.named_devices("vulnerability", "CVE-2026-1001", {"hostnames": ["lap-b", "lap-c"]}, decision)
    assert named.names == ("lap-b", "lap-c")


def test_the_subject_is_a_device_only_when_it_is_an_asset() -> None:
    assert devices.named_devices("vulnerability", "CVE-2026-1001", {}).names == ()
    assert devices.named_devices("asset", "srv-a", {}).names == ("srv-a",)


@pytest.mark.parametrize(
    ("evidence", "proven"),
    [
        (BELOW, True),
        ({"running_version": "1.4.2", "fixed_version": "1.4.0"}, False),
        # Another release line does not compare: a version was read, and nothing says it is fixed.
        ({"running_version": "2.0.0", "fixed_version": "1.4.0"}, True),
        ({"fixes": [{"running_versions": ["1.4.1", "1.2.0"], "fixed_version": "1.4.0"}]}, True),
        ({"fixed_version": "1.4.0"}, False),
        ({}, False),
    ],
)
def test_a_version_below_the_fix_is_affected(evidence: dict[str, Any], proven: bool) -> None:
    assert devices.states_affected_version(evidence) is proven


def test_a_verified_hop_proves_its_own_device_only() -> None:
    signal = _signal(
        {"hostnames": ["srv-a", "lap-b"]},
        {"asset": "srv-a", "software": "agent", "version_verified": True},
        {"asset": "lap-b", "software": "", "version_verified": False},
    )
    assert devices.affected_names(signal) == {"srv-a"}


def test_a_version_stated_in_the_evidence_counts_for_every_device_it_names() -> None:
    signal = _signal({"hostnames": ["LAP-B", "lap-c"], **BELOW}, {"asset": "lap-b", "software": "", "match": ""})
    assert devices.affected_names(signal) == {"lap-b", "lap-c"}


def test_a_version_with_no_device_beside_it_is_tied_to_none() -> None:
    assert devices.affected_names(_signal(BELOW)) == frozenset()


def _held(settles: bool) -> settled.Held:
    case = SimpleNamespace(id=uuid.uuid4(), state_since=NOW)
    return settled.Held(case, settles, 45, 50)


@pytest.mark.parametrize(
    ("settles", "code", "says_below"),
    [
        ((True,), "settled_not_relevant", True),
        ((False,), "not_relevant_same_devices", False),
        ((True, False), "not_relevant_several_cases", True),
    ],
)
def test_the_reason_is_true_for_each_case_that_holds(settles: tuple[bool, ...], code: str, says_below: bool) -> None:
    held = tuple(_held(s) for s in settles)
    signal = _signal({}, state="confirmed")
    settled.write_hold(signal, settled.HoldReading(held, known_exploited=True), NOW)
    decision = signal.decision
    assert signal.state == decision["outcome"] == "watchlist"
    assert decision["reason_code"] == code
    assert ("settled below the relevance bar" in decision["reason"]) is says_below
    assert all(str(h.case.id) in decision["reason"] for h in held)
    assert ("score" in decision["reason_params"]) is all(settles)
    assert decision["reason_params"]["known_exploited"] is True
    assert decision["hold_rule"] == settled.HOLD_RULE
