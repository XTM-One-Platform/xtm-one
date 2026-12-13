# SPDX-License-Identifier: Apache-2.0

"""The web KEV check behind ``known_exploited`` (#5344).

The Threat Relevance Analyst set ``known_exploited`` from CTI links alone while its search tools
were in its tool list. With a search integration bound, the finalize step marks a
``known_exploited`` with no ``web`` evidence ``known_exploited_unconfirmed``, names "web KEV check
not run" in ``reason``, and neither the exploitation floor nor the below-bar settle relies on it:
first score or rescore, either side of the bar, relevant by the PIR rule included.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services.builtin_tools import ctem_relevance as cr

_SEED = Path(ba.__file__).parent / "seed_data"
_KEV_40 = {"sector": 0, "region": 0, "software": 40, "primary_assets": 60, "pir": 30, "activity": 60}
_CLEAN_READS = [
    {"product": "FortiOS", "source": "inventory", "result": "none"},
    {"product": "FortiOS", "source": "discovery", "result": "none"},
]
_WEB = {"source": "web", "ref": "CISA KEV CVE-2024-0001", "url": "https://www.cisa.gov/kev", "date": "2026-12-01"}
_CTI = {"source": "opencti", "ref": "AlienVault pulse", "url": None, "date": None}


def _threat(*, score: int, relevant: bool, evidence: list[dict[str, Any]] | None, **extra: Any) -> dict[str, Any]:
    threat: dict[str, Any] = {
        "stix_id": "malware--1",
        "name": "M",
        "relevant": relevant,
        "score": score,
        "factors": [{"name": n, "score": s, "evidence": "e", "applicable": True} for n, s in _KEV_40.items()],
        "known_exploited": True,
        "exposure_confirmed": False,
        "relevance_override": None,
        "reason": "Exploited per OpenCTI.",
    }
    if evidence is not None:
        threat["known_exploited_evidence"] = evidence
    threat.update(extra)
    return threat


def _final(threat: dict[str, Any], *, search: bool, bar: int = 50) -> dict[str, Any]:
    return json.loads(cr.correct_relevance_answer(json.dumps({"threats": [threat]}), bar, search=search))["threats"][0]


def test_score_of_the_fixture_is_35() -> None:
    assert cr.weighted_score(_threat(score=0, relevant=False, evidence=None)["factors"]) == 35


@pytest.mark.parametrize("evidence", [None, [], [_CTI], [{"source": "web", "ref": " ", "url": None, "date": None}]])
def test_known_exploited_without_web_evidence_is_marked_unconfirmed(evidence: Any) -> None:
    out = _final(_threat(score=35, relevant=False, evidence=evidence), search=True)
    assert out["known_exploited"] is True
    assert out["known_exploited_unconfirmed"] is True
    assert "Platform correction:" in out["reason"] and cr.WEB_CHECK_NOT_RUN in out["reason"]


def test_the_same_verdict_with_web_evidence_passes_unchanged() -> None:
    threat = _threat(
        score=35,
        relevant=False,
        evidence=[_CTI, _WEB],
        exposure_reads=[dict(r) for r in _CLEAN_READS],
        below_bar_settled=True,
    )
    content = json.dumps({"threats": [threat]})
    assert cr.correct_relevance_answer(content, 50, search=True) is content


def test_without_a_bound_search_nothing_is_asked_of_the_web() -> None:
    threat = _threat(
        score=35, relevant=False, evidence=None, exposure_reads=[dict(r) for r in _CLEAN_READS], below_bar_settled=True
    )
    content = json.dumps({"threats": [threat]})
    assert cr.correct_relevance_answer(content, 50, search=False) is content


def test_an_unconfirmed_value_never_settles_below_the_bar() -> None:
    # Clean exposure reads would settle a confirmed known-exploited threat (#5297): not an unconfirmed one.
    reads = [dict(r) for r in _CLEAN_READS]
    confirmed = _final(_threat(score=35, relevant=False, evidence=[_WEB], exposure_reads=reads), search=True)
    assert confirmed["below_bar_settled"] is True
    out = _final(_threat(score=35, relevant=False, evidence=[_CTI], exposure_reads=reads), search=True)
    assert out["relevant"] is False
    assert out["below_bar_settled"] is False
    assert out["known_exploited_unconfirmed"] is True


def test_an_unconfirmed_value_never_fires_the_exploitation_floor() -> None:
    confirmed = _final(_threat(score=35, relevant=False, evidence=[_WEB], exposure_confirmed=True), search=True)
    assert confirmed["relevant"] is True and confirmed["relevance_override"]
    out = _final(_threat(score=35, relevant=False, evidence=None, exposure_confirmed=True), search=True)
    assert out["relevant"] is False
    assert out["relevance_override"] is None
    assert not cr.exploitation_floor(out)
    assert out["below_bar_settled"] is False


def test_a_verdict_relevant_by_the_pir_rule_is_marked_too() -> None:
    # Sighting of 13 Dec 2026: score 45 under the bar 50, relevant by a PIR at 80.
    out = _final(_threat(score=35, relevant=True, evidence=[_CTI]), search=True)
    assert out["relevant"] is True
    assert out["known_exploited_unconfirmed"] is True
    assert cr.WEB_CHECK_NOT_RUN in out["reason"]


def test_a_rescore_verdict_is_marked_too() -> None:
    # A rescore of an already-scored entity carries the platform's earlier fields: the check runs again.
    rescore = _threat(
        score=35, relevant=False, evidence=None, below_bar_settled=False, known_exploited_unconfirmed=None
    )
    out = _final(rescore, search=True)
    assert out["known_exploited_unconfirmed"] is True
    assert out["below_bar_settled"] is False


def test_an_analyst_claimed_unconfirmed_flag_is_kept_and_holds_the_floor() -> None:
    out = _final(
        _threat(score=35, relevant=False, evidence=[_WEB], exposure_confirmed=True, known_exploited_unconfirmed=True),
        search=True,
    )
    assert out["relevant"] is False and out["relevance_override"] is None


def test_search_bound_reads_the_search_engine_providers() -> None:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.fleet_capability_slots import providers_for

    search = sorted(providers_for("search_engine", PROVIDER_CATALOG))
    assert search, "no search_engine provider in the catalog"
    assert cr.search_bound({search[0]: ["id-1"]}) is True
    assert cr.search_bound({search[0]: []}) is False
    assert cr.search_bound({"opencti": ["id-1"]}) is False
    assert cr.search_bound(None) is False


def test_the_schema_and_the_personas_carry_the_mandate() -> None:
    schema = json.loads((_SEED / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    entry = schema["properties"]["threats"]["items"]
    assert "known_exploited_evidence" in entry["required"]
    source = entry["properties"]["known_exploited_evidence"]["items"]["properties"]["source"]
    assert source["enum"] == ["web", "opencti"]
    analyst = (_SEED / "agent_persona" / "ctem-threat-relevance-analyst.md").read_text()
    assert "`known_exploited_evidence`" in analyst and cr.WEB_CHECK_NOT_RUN in analyst
    for slug in ("ctem-threat-relevance-analyst", "ctem-vuln-triage-analyst", "opencti-pir-triage-analyst"):
        text = (_SEED / "agent_persona" / f"{slug}.md").read_text()
        assert "No verdict until a search call has run" in text, slug
        assert 'never give "not loaded"' in text, slug
