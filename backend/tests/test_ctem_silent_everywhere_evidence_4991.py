# SPDX-License-Identifier: Apache-2.0

"""#4991: the close evidence of a ``silent_everywhere`` blind spot is complete and untruncated.

- (a) a reason over the cap is cut at a word boundary with an ellipsis, never mid-word;
- (b) the evidence names the sensor's source and date first, then every other source;
- (c) under the threshold it says the device is offline, not uncovered, and when the stale-asset path takes it;
- a closed case's list row with no open issue says why it has no asset count.
"""

from __future__ import annotations

from datetime import timedelta

from app.services import ctem_case_rescope as rescope
from app.services import ctem_case_version_history as history
from tests.test_ctem_blind_spot_silent_everywhere_4803 import (THRESHOLD,
                                                               _agent_gap,
                                                               _days, _decide,
                                                               _executor_ctx,
                                                               _host_only_gap,
                                                               _no_edr_ctx)
from tests.test_ctem_case_rescope_4181 import NOW


def test_a_250_char_reason_is_cut_at_a_word_boundary_with_an_ellipsis() -> None:
    reason = " ".join(["operator"] * 28)[:250]
    assert len(reason) == 250
    cut = rescope.clip_at_word(f"{rescope.EVIDENCE_LEAD}: {reason}", 200)
    assert len(cut) <= 200 and cut.endswith("\u2026")
    body = cut[: -len("\u2026")]
    assert body.endswith("operator") and not body.endswith(" ")


def test_a_short_reason_is_kept_whole() -> None:
    text = f"{rescope.EVIDENCE_LEAD}: dry run on the partner case"
    assert rescope.clip_at_word(text, 200) == text


def test_a_word_longer_than_the_cap_is_still_cut_with_the_ellipsis() -> None:
    cut = rescope.clip_at_word("x" * 300, 200)
    assert len(cut) == 200 and cut.endswith("\u2026")


def test_the_evidence_names_the_sensor_source_and_date_then_every_other_source() -> None:
    verdict = _decide(_agent_gap(17), _executor_ctx(18))
    assert verdict.reason == rescope.SILENT_EVERYWHERE
    sensor = f"sensor defender last seen {_days(18).isoformat()}"
    assert verdict.evidence.startswith(f"asset aev-1: {sensor}; other sources ")
    for name in ("intune", "openaev", "opencrq"):
        assert f"{name}: " in verdict.evidence
    assert verdict.evidence.index(sensor) < verdict.evidence.index("intune: ")


def test_the_openaev_record_standing_for_the_sensor_is_named_as_the_sensor() -> None:
    verdict = _decide(_host_only_gap(17), _no_edr_ctx(18))
    assert verdict.reason == rescope.SILENT_EVERYWHERE
    assert "sensor openaev record last seen " in verdict.evidence
    assert "openaev: " not in verdict.evidence


def test_under_the_threshold_the_device_is_offline_not_uncovered_with_the_hand_over_date() -> None:
    verdict = _decide(_agent_gap(17), _executor_ctx(18))
    freshest = _days(18)
    handover = freshest + timedelta(days=THRESHOLD)
    assert "offline, not uncovered" in verdict.evidence
    assert f"every source silent since {freshest.isoformat()} (18 days)" in verdict.evidence
    assert f"the stale-asset path takes it at {THRESHOLD} days ({handover.isoformat()})" in verdict.evidence


def test_the_pure_rule_names_the_sensor_it_is_given() -> None:
    verdict = rescope.silent_everywhere(
        _days(10),
        {"intune": _days(10)},
        now=NOW,
        stale_days=THRESHOLD,
        subject="device asset:a1",
        sensor_source="crowdstrike",
    )
    assert verdict is not None
    assert verdict.evidence.startswith(f"device asset:a1: sensor crowdstrike last seen {_days(10).isoformat()}")


def test_a_closed_case_row_with_no_open_issue_says_the_case_is_closed() -> None:
    row = history.with_asset_count({"state": "resolved", "asset_count": 0, "remediation_kind": "investigate"}, [])
    assert row["asset_count"] is None and row["asset_count_source"] == "unknown"
    assert row["asset_count_reason"] == history.NO_COUNT_CLOSED
    open_row = history.with_asset_count({"state": "triage", "asset_count": 0, "remediation_kind": "investigate"}, [])
    assert open_row["asset_count_reason"] == history.NO_COUNT_NOT_UPGRADE
