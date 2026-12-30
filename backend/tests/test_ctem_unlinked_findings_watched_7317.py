# SPDX-License-Identifier: Apache-2.0

"""#7317: a finding on a host the inventory does not hold is watched, and an asset waits for its sync only so long.

The selections run on PostgreSQL in ``test_ctem_unlinked_findings_watched_7317_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync
from app.services.organization import profile as oc

NOW = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
UNKNOWN = "203.0.113.7"


def _decide(evidence: dict[str, Any], **facts: Any) -> gate.Decision:
    known = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=UNKNOWN,
        source_provider="openaev",
        evidence={"resource_type": "finding", **evidence},
        **facts,
    )
    return gate.decide(
        oc.parse_profile({"assets_exposure": [{"name": "known.example.com"}]}), known, today=date(2026, 12, 30)
    )


@pytest.mark.parametrize(
    ("evidence", "outcome", "reason"),
    [
        ({"finding_type": "ipv4", "finding_unlinked": True, "ips": [UNKNOWN]}, "watchlist", "finding_unlinked"),
        ({"finding_type": "cve", "finding_unlinked": True}, "watchlist", "finding_unlinked"),
        ({"finding_type": "ipv4", "finding_orphan": True}, "watchlist", "finding_orphan"),
        ({}, "watchlist", "finding_unread"),
        # Linked to an asset the inventory misses, whatever its type: an unknown asset.
        ({"finding_type": "ipv4", "assets": ["new-host"]}, "to_validate", "subject_unresolved"),
        ({"finding_type": "cve", "assets": ["new-host"]}, "to_validate", "subject_unresolved"),
        ({"finding_type": "port", "finding_observation": "PASSIVE"}, "to_validate", "subject_unresolved"),
    ],
)
def test_the_reason_of_a_finding_that_matches_nothing(evidence: dict[str, Any], outcome: str, reason: str) -> None:
    decision = _decide(evidence)
    assert (decision.outcome, decision.record["reason_code"]) == (outcome, reason)


def test_another_source_with_the_same_evidence_stays_unresolved() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_exposure",
        lens="outside",
        subject_kind="asset",
        subject_ref=UNKNOWN,
        source_provider="shodan",
        evidence={"resource_type": "finding", "finding_unlinked": True},
    )
    decision = gate.decide(oc.parse_profile({}), facts, today=date(2026, 12, 30))
    assert decision.record["reason_code"] == "subject_unresolved"


def test_a_shared_name_is_held_for_a_person_before_the_class_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = [{"name": UNKNOWN, "assets": 2, "primary_asset_keys": ["pa"]}]
    monkeypatch.setattr(gate, "resolve", lambda *_a, **_k: gate.Resolution(shared_names=shared))
    decision = _decide({"finding_type": "cve", "finding_unlinked": True})
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", gate.ASSET_NAME_SHARED_CODE)


def test_a_written_product_decides_a_watched_weakness_again_as_an_unresolved_signal() -> None:
    matcher = store.VersionRecheckMatcher([], ["Google Chrome"])
    assert matcher.names(["Google Chrome"], "finding_unlinked") is True
    assert matcher.names(["Mozilla Firefox"], "finding_unlinked") is False


def _sync(**kw: Any) -> Any:
    values: dict[str, Any] = {
        "frequency": "daily",
        "paused_reason": "",
        "last_run_at": NOW - timedelta(hours=5),
        "last_result": {"started_at": (NOW - timedelta(hours=6)).isoformat(), "error": None},
        **kw,
    }
    return SimpleNamespace(**values)


def test_an_asset_waits_from_the_start_of_the_last_good_run() -> None:
    assert sync.awaited_since(_sync(), NOW) == NOW - timedelta(hours=6)
    # A run that says no start, and one a worker stop cut: the last finished run stands.
    assert sync.awaited_since(_sync(last_result=None), NOW) == NOW - timedelta(hours=5)
    cut = {"interrupted": True, "error": sync.INTERRUPTED_ERROR, "started_at": NOW.isoformat()}
    assert sync.awaited_since(_sync(last_result=cut), NOW) == NOW - timedelta(hours=5)


@pytest.mark.parametrize(
    "broken",
    [
        {"last_result": {"error": "401"}},
        {"last_run_at": NOW - sync.OVERDUE_AFTER["daily"]},
        {"frequency": "hourly"},
        {"frequency": "once"},
        {"last_run_at": None},
        {"paused_reason": "token revoked"},
    ],
    ids=["failed", "overdue", "overdue-hourly", "once", "never-ran", "paused"],
)
def test_nothing_is_waited_from_a_sync_that_does_not_run_well(broken: dict[str, Any]) -> None:
    assert sync.awaited_since(_sync(**broken), NOW) is None
