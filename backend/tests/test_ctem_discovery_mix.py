"""The Discovery stage page's mixed views (#11998): techniques per ATT&CK tactic read on
the T-code walk, the top threats and the sectors and countries they target, and the
viz payload that carries each list only when OpenCTI answered it.

No DB / network: ``_graphql`` is monkeypatched.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

import pytest

from app.api.v1 import ctem_metrics
from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import posture_reads as octi_posture
from app.services.ctem.reporting import metrics_collector

#: Every request is replaced: no client is opened.
NO_CLIENT: Any = None


def _node(code: str, *phases: str) -> dict:
    return {
        "node": {
            "x_mitre_id": code,
            "killChainPhases": [{"kill_chain_name": "mitre-attack", "phase_name": p} for p in phases]
            + [{"kill_chain_name": "other-chain", "phase_name": "ignored"}],
        }
    }


async def test_tcode_walk_counts_distinct_techniques_per_tactic(monkeypatch):
    pages = [
        {
            "stixCoreObjects": {
                "pageInfo": {"endCursor": "c1", "hasNextPage": True},
                "edges": [_node("T1", "execution"), _node("T2", "execution", "persistence")],
            }
        },
        # T1 again on the next page: counted once.
        {
            "stixCoreObjects": {
                "pageInfo": {"hasNextPage": False},
                "edges": [_node("T1", "execution"), _node("T3", "discovery")],
            }
        },
    ]

    async def fake_graphql(client, base_url, headers, query, variables=None):
        return pages.pop(0), None

    monkeypatch.setattr(opencti_common, "_graphql", fake_graphql)
    tactics: dict[str, int] = {}
    codes = await octi_posture._octi_threat_tcodes(NO_CLIENT, "http://x", {}, tactics)

    assert codes == ["T1", "T2", "T3"]
    assert tactics == {"execution": 2, "persistence": 1, "discovery": 1}
    assert "ignored" not in tactics


async def test_tcode_walk_reads_each_tactic_order_from_opencti(monkeypatch):
    def node(code: str, phase: str, order: int | None) -> dict:
        kcp = {"kill_chain_name": "mitre-attack", "phase_name": phase}
        if order is not None:
            kcp["x_opencti_order"] = order
        return {"node": {"x_mitre_id": code, "killChainPhases": [kcp]}}

    pages = [
        {
            "stixCoreObjects": {
                "pageInfo": {"hasNextPage": False},
                "edges": [node("T1", "impact", 40), node("T2", "execution", 4), node("T3", "custom", None)],
            }
        }
    ]

    async def fake_graphql(client, base_url, headers, query, variables=None):
        return pages.pop(0), None

    monkeypatch.setattr(opencti_common, "_graphql", fake_graphql)
    tactics: dict[str, int] = {}
    order: dict[str, int] = {}
    await octi_posture._octi_threat_tcodes(NO_CLIENT, "http://x", {}, tactics, order)

    assert order == {"impact": 40, "execution": 4}
    assert tactics == {"impact": 1, "execution": 1, "custom": 1}


async def test_tcode_walk_without_tactics_is_unchanged(monkeypatch):
    async def fake_graphql(client, base_url, headers, query, variables=None):
        return {"stixCoreObjects": {"pageInfo": {"hasNextPage": False}, "edges": [_node("T9", "impact")]}}, None

    monkeypatch.setattr(opencti_common, "_graphql", fake_graphql)
    assert await octi_posture._octi_threat_tcodes(NO_CLIENT, "http://x", {}) == ["T9"]


ROWS: dict[str, list[dict[str, Any]]] = {
    "top_threats": [
        {"label": "a", "value": 142, "entity": {"name": "APT29"}},
        {"label": "b", "value": 3, "entity": None},
    ],
    "target_sectors": [{"label": "s", "value": 12, "entity": {"name": "Technology"}}],
    "target_countries": [{"label": "c", "value": 0, "entity": {"name": "France"}}],
}


def _opencti_with_default_limits(monkeypatch: pytest.MonkeyPatch, unread: tuple[str, ...] = ()) -> list[str]:
    """An OpenCTI that refuses a request with more than two calls of one query, aliases included (#7332)."""
    asked: list[str] = []

    async def fake_graphql(_client: Any, _url: str, _headers: Any, query: str, variables: Any = None) -> Any:
        assert variables == {"threats": octi_posture._THREAT_TYPES}
        if query.count("stixRelationshipsDistribution(") > 2:
            return None, "Allowed number of calls to stixRelationshipsDistribution has been exceeded (max: 2)"
        fact = next(name for name, text in octi_posture.OCTI_DISCOVERY_TOPS.items() if text is query)
        asked.append(fact)
        return (None, "boom") if fact in unread else ({"top": ROWS[fact]}, None)

    monkeypatch.setattr(opencti_common, "_graphql", fake_graphql)
    return asked


async def _tops() -> dict[str, Any]:
    return {
        fact: await octi_posture._octi_discovery_top(NO_CLIENT, "http://x", {}, fact)
        for fact in octi_posture.OCTI_DISCOVERY_TOPS
    }


async def test_the_three_lists_are_filled_within_opencti_default_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _opencti_with_default_limits(monkeypatch)
    out = await _tops()

    assert asked == ["top_threats", "target_sectors", "target_countries"]
    assert out["top_threats"] == [{"name": "APT29", "value": 142}]
    assert out["target_sectors"] == [{"name": "Technology", "value": 12}]
    # A zero is not a measure of targeting: dropped, an answered list that is empty.
    assert out["target_countries"] == []


async def test_an_unanswered_list_is_unread_and_leaves_the_two_others(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti_with_default_limits(monkeypatch, unread=("target_sectors",))
    out = await _tops()

    assert out["target_sectors"] is None
    assert out["top_threats"] and out["target_countries"] == []


async def test_the_collector_names_the_unanswered_list_and_no_request_passes_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_graphql(_client: Any, _url: str, _headers: Any, query: str, variables: Any = None) -> Any:
        calls.append(query)
        fact = next((name for name, text in octi_posture.OCTI_DISCOVERY_TOPS.items() if text is query), None)
        return ({"top": ROWS[fact]}, None) if fact and fact != "target_sectors" else (None, "boom")

    monkeypatch.setattr(opencti_common, "_graphql", fake_graphql)
    stages = await metrics_collector._collect_opencti_cyber("http://x", {}, "user", NO_CLIENT)

    assert stages["discovery"]["top_threats"] == [{"name": "APT29", "value": 142}]
    assert stages["discovery"]["target_countries"] == []
    assert "target_sectors" not in stages["discovery"]
    assert stages["discovery"]["discovery_unread"] == ["target_sectors"]
    # Every posture request keeps to OpenCTI's default: two calls of one query at most.
    fields = [re.findall(r"^\s*(?:\w+\s*:\s*)?(\w+)\s*\(", query, re.M) for query in calls]
    assert calls and all(count <= 2 for names in fields for count in Counter(names).values())


def test_discovery_viz_carries_only_answered_lists():
    facts = {
        "techniques_by_tactic": [{"tactic": "execution", "count": 3}],
        "top_threats": [{"name": "APT29", "value": 142}],
        "target_sectors": [],
        "threat_techniques": 963,
    }
    viz = ctem_metrics._stage_viz("discovery", facts, "cyber")
    assert viz == {
        "techniques_by_tactic": [{"tactic": "execution", "count": 3}],
        "top_threats": [{"name": "APT29", "value": 142}],
    }
    # #7332: a list OpenCTI did not answer is named, so it never reads as an empty one.
    unread = ctem_metrics._stage_viz("discovery", {**facts, "discovery_unread": ["target_countries"]}, "cyber")
    assert unread["discovery_unread"] == ["target_countries"]
    # OpenAEV only (no OpenCTI facts): nothing, the page draws its gap filler.
    assert ctem_metrics._stage_viz("discovery", {"threat_informed_coverage_pct": 40}, "cyber") == {}
    # Another vertical keeps its empty payload.
    assert ctem_metrics._stage_viz("discovery", facts, "fimi") == {}
