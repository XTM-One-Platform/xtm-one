# SPDX-License-Identifier: Apache-2.0

"""#7522: a source is "off" only on what it can feed, and an agent's hits are stored under the source it read."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.agents import builtin_agents, opencti_pir_desk
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.signals import signals
from app.services.ctem.sources import produced_items as items
from app.services.organization import profile as oc
from tests.test_pir_desk_hits_join_threat_case_5178 import (
    HITS_KEY,
    IDENTITY_ONLY,
    THREAT,
    THREAT_CASE_KEY,
    _hits_signal,
)

AT = "2026-12-30T06:00:00+00:00"


def _row(number: int, agents: int = 0) -> dict[str, Any]:
    return {"signals_30d": number, "agents_30d": agents, "last_signal_at": AT}


def _items(provider: str, paths: Any, used: set[str], activity: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = items.signal_rows(provider, paths=paths, used=used, activity=activity)
    assert sum(r["signals_30d"] for r in rows) == sum(r["signals_30d"] for r in activity.values())
    return {r["item"]: r for r in rows}


def test_an_item_the_source_cannot_feed_is_counted_and_says_an_agent_recorded_it() -> None:
    activity = {"relevant_threat": _row(20, 3), "new_exposure": _row(8, 8)}
    rows = _items("opencti", items.provider_paths("opencti"), {"relevant_threat"}, activity)
    exposure = rows["exposure"]
    assert (exposure["can_feed"], exposure["on"]) == (False, False)
    assert (exposure["signals_30d"], exposure["agents_30d"]) == (8, 8)
    # Signals an agent recorded on a path the source feeds: on, with the full count.
    assert (rows["threat"]["can_feed"], rows["threat"]["on"], rows["threat"]["signals_30d"]) == (True, True, 20)
    # One it can feed and does not: off.
    assert (rows["vulnerability"]["can_feed"], rows["vulnerability"]["on"]) == (True, False)


def test_a_custom_webhook_keeps_its_item() -> None:
    rows = _items("webhook", {"stale_asset"}, set(), {"stale_asset": _row(1)})
    assert (rows["stale_asset"]["can_feed"], rows["stale_asset"]["on"]) == (True, False)


@pytest.mark.parametrize(
    ("path", "stored", "seen", "expected"),
    [
        ("new_exposure", "opencti", "defender", "defender"),
        ("new_exposure", "xtm_one", "defender", "defender"),
        # A source that can produce the finding is never replaced.
        ("new_exposure", "shodan", "defender", ""),
        ("new_exposure", "shodan+censys", "defender", ""),
        ("relevant_threat", "opencti", "defender", ""),
        # No integration, an unknown one, several, the same one: nothing to correct with.
        ("new_exposure", "opencti", "xtm_one", ""),
        ("new_exposure", "opencti", "some tool", ""),
        ("new_exposure", "opencti", "defender+intune", ""),
        ("new_exposure", "opencti", "opencti", ""),
        # The source of a coverage gap or of a stale record is the finding itself.
        ("blind_spot", "opencti", "defender", ""),
        ("stale_asset", "opencti", "defender", ""),
    ],
)
def test_only_a_source_that_cannot_produce_the_finding_is_corrected(
    path: str, stored: str, seen: str, expected: str
) -> None:
    assert signals.corrected_source(path, stored, seen) == expected


def test_hits_join_their_threat_whatever_integration_they_were_read_in() -> None:
    signal = _hits_signal({})
    signal.source_provider = "defender"
    assert fix_resolution.fix_of(signal).key == THREAT_CASE_KEY
    facts = gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="inside",
        subject_kind="threat",
        subject_ref=THREAT,
        source_provider="defender",
        evidence=dict(IDENTITY_ONLY),
        dedupe_key=HITS_KEY,
    )
    profile = oc.parse_profile({"prioritization_policy": {}})
    decision = gate.decide(profile, facts, today=date(2026, 12, 31))
    assert decision.record["reason_code"] == gate.PIR_DESK_HITS_NO_CASE_CODE


def test_the_seeded_texts_name_the_source_of_what_an_agent_records() -> None:
    hits = opencti_pir_desk._HITS
    assert "source_provider the integration the rows were read in" in hits
    assert ":triage, source_provider as on the hits signal" in hits
    assert "source_provider the integration the row was read in" in hits
    assert "opencti only when the rows were read in OpenCTI" in hits
    # The hunt package stays OpenCTI's.
    assert "trigger_path relevant_threat, source_provider opencti" in opencti_pir_desk._CASE_JOIN
    assert "source the key of the integration you read it in" in builtin_agents.CTEM_SIDE_FINDING_COVERAGE_RULE
    sweep = next(a for a in builtin_agents.BUILTIN_ASSIGNMENTS if a["name"] == "Weekly threat sweep")
    assert "source_provider opencti, one row each" in sweep["prompt"]
