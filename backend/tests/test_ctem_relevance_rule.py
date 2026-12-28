# SPDX-License-Identifier: Apache-2.0

"""One relevance rule for the threat response seed and its PIR floor (#1678).

The seeded "Threat signal recorded" run starts only on a relevant threat signal
an organization PIR flags at or above the policy's ``pir_min_score_threat``
(event field ``pir_floor_met``); the analyst persona, the orchestrator persona
and the prompts read the same rule.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import builtin_agents as ba
from app.services import ctem_signals as signals
from app.services import platform_events as pe
from app.services.ctem_trigger_rules import PIR_FLOOR_KEY, pir_floor_met
from app.services.integration_event_filters import payload_filter_reason

_PERSONAS = Path(ba.__file__).parent / "seed_data" / "agent_persona"
_RULE_CORE = (
    "A threat is relevant when its relevance score reaches the prioritization policy's relevance_min_score_threat "
    "(read live with `get_ctem_cases_settings`, never a remembered value), or when an organization PIR flags it "
    "with a PIR score at or above the prioritization policy's pir_min_score_threat; a PIR flag below that "
    "threshold is one factor of the score, never relevance by itself. A vulnerability known to be exploited "
    "(in CISA KEV or reported exploited in the wild) with a confirmed exposure (a running version proven "
    "vulnerable) is relevant whatever its score: a sector or region with nothing to match never sends it under "
    "the bar."
)


def _assignment(name: str) -> dict:
    return next(a for a in ba.CTEM_F1_ASSIGNMENTS if a["name"] == name)


def _signal(evidence: dict | None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        state="to_validate",
        trigger_path="relevant_threat",
        lens="world",
        source_provider="opencti",
        subject_kind="threat",
        case_id=None,
        evidence=evidence,
    )


def test_pir_floor_met_needs_one_pir_score_at_or_above_the_threshold():
    assert pir_floor_met([{"pir_id": "a", "score_at_delivery": 75}], 75)
    assert pir_floor_met([{"pir_id": "a", "score_at_delivery": 10}, {"pir_id": "b", "score_at_delivery": 90}], 75)
    assert not pir_floor_met([{"pir_id": "a", "score_at_delivery": 74}], 75)
    assert not pir_floor_met([], 75)
    assert not pir_floor_met(None, 75)
    assert not pir_floor_met([{"pir_id": "a", "score_at_delivery": True}], 0)
    assert not pir_floor_met([{"pir_id": "a"}], 0)


def test_the_signal_event_carries_the_floor_and_no_evidence_value():
    assert "pir_floor_met" in pe.PLATFORM_EVENTS[signals.SIGNAL_RECORDED]["filter_keys"]
    assert "pir_floor_met" in pe.PLATFORM_EVENTS[signals.SIGNAL_TRIAGED]["filter_keys"]
    met = signals.signal_event_data(_signal({PIR_FLOOR_KEY: True, "pir": [{"pir_id": "a"}]}))
    assert met["pir_floor_met"] is True and "evidence" not in met and "pir" not in met
    assert signals.signal_event_data(_signal({PIR_FLOOR_KEY: False}))["pir_floor_met"] is False
    assert signals.signal_event_data(_signal(None))["pir_floor_met"] is False
    assert signals.signal_event_data(_signal({PIR_FLOOR_KEY: "yes"}))["pir_floor_met"] is False


def test_the_threat_signal_run_filters_on_the_floor():
    flt = _assignment(ba.CTEM_F1_THREAT_SIGNAL)["trigger_config"]["filter"]
    assert flt["pir_floor_met"] is True
    base = signals.signal_event_data(_signal({PIR_FLOOR_KEY: True}))
    assert payload_filter_reason(base, flt) is None
    below = signals.signal_event_data(_signal({PIR_FLOOR_KEY: False}))
    assert payload_filter_reason(below, flt) is not None
    # An event built before the field existed holds no floor: dropped, never widened.
    legacy = {k: v for k, v in base.items() if k != "pir_floor_met"}
    assert payload_filter_reason(legacy, flt) is not None


@pytest.mark.asyncio
async def test_the_listener_floor_reads_the_policy_threshold(monkeypatch):
    from app.services import ctem_signal_listeners as listeners
    from app.services.organization import profile as org_context

    policy = org_context.PrioritizationPolicy(pir_min_score_threat=60)

    async def profile(db, organization_id):
        return object(), SimpleNamespace(prioritization_policy=policy)

    monkeypatch.setattr(org_context, "current_profile", profile)
    assert await listeners._pir_floor(None, uuid.uuid4(), [{"pir_id": "a", "score_at_delivery": 60}])
    assert not await listeners._pir_floor(None, uuid.uuid4(), [{"pir_id": "a", "score_at_delivery": 59}])
    assert not await listeners._pir_floor(None, uuid.uuid4(), [])

    async def broken(db, organization_id):
        raise RuntimeError("no profile")

    # A profile that cannot be read holds the policy default (75).
    monkeypatch.setattr(org_context, "current_profile", broken)
    assert not await listeners._pir_floor(None, uuid.uuid4(), [{"pir_id": "a", "score_at_delivery": 70}])
    assert await listeners._pir_floor(None, uuid.uuid4(), [{"pir_id": "a", "score_at_delivery": 75}])


def test_one_rule_in_the_seed_the_personas_and_the_prompts():
    assert ba.CTEM_RELEVANCE_RULE == _RULE_CORE
    assert ba.CTEM_RELEVANCE_MIN_SCORE == 50
    for name in (ba.CTEM_F1_THREAT_SIGNAL, "Weekly threat sweep"):
        assert ba.CTEM_RELEVANCE_RULE in _assignment(name)["prompt"], name
    for slug in ("ctem-threat-relevance-analyst", "ctem-threat-response-orchestrator"):
        text = (_PERSONAS / f"{slug}.md").read_text()
        assert _RULE_CORE in text, slug
    analyst = (_PERSONAS / "ctem-threat-relevance-analyst.md").read_text()
    # The former second definition (any PIR flag is relevance) is gone.
    assert "or when a PIR flags the threat." not in analyst


def test_no_persona_or_prompt_hard_codes_the_relevance_bar() -> None:
    """#2798: the bar is the policy's relevance_min_score_threat, read live, never a number in the text."""
    bar = re.compile(r"(?i)reaches \d+ of 100|relevant from \d+|score (?:of|at) \d+ or (?:more|above)")
    for slug in ("ctem-threat-relevance-analyst", "ctem-threat-response-orchestrator"):
        assert not bar.search((_PERSONAS / f"{slug}.md").read_text()), slug
    for name in (ba.CTEM_F1_THREAT_SIGNAL, "Weekly threat sweep"):
        assert not bar.search(_assignment(name)["prompt"]), name


def test_the_policy_relevance_bar_defaults_to_50_and_is_bounded() -> None:
    from pydantic import ValidationError

    from app.services.organization import profile as org_context

    assert org_context.PrioritizationPolicy().relevance_min_score_threat == 50 == ba.CTEM_RELEVANCE_MIN_SCORE
    assert org_context.PrioritizationPolicy(relevance_min_score_threat=40).relevance_min_score_threat == 40
    for bad in (-1, 101):
        with pytest.raises(ValidationError):
            org_context.PrioritizationPolicy(relevance_min_score_threat=bad)
    assert "prioritization_policy.relevance_min_score_threat" in org_context.POLICY_SETTABLE_PATHS


def test_a_lower_policy_bar_changes_the_outcome_without_a_persona_edit() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    # Weighted total 49: not relevant at the default bar, relevant at a policy bar of 40.
    factors = {"sector": 40, "region": 40, "software": 50, "primary_assets": 60, "pir": 40, "activity": 60}
    assert json.loads(correct_relevance_answer(_answer(49, False, factors)))["threats"][0]["relevant"] is False
    out = json.loads(correct_relevance_answer(_answer(49, False, factors), 40))
    assert out["threats"][0]["relevant"] is True


@pytest.mark.asyncio
async def test_the_live_bar_reads_the_policy_and_falls_back_to_the_default(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    from app.services.builtin_tools import ctem_relevance
    from app.services.organization import profile as org_context

    @asynccontextmanager
    async def _session():
        yield None

    monkeypatch.setattr("app.core.database.async_session", _session)

    async def profile(db, organization_id=None):
        policy = org_context.PrioritizationPolicy(relevance_min_score_threat=40)
        return object(), SimpleNamespace(prioritization_policy=policy)

    monkeypatch.setattr(org_context, "current_profile", profile)
    assert await ctem_relevance.live_relevance_bar() == 40

    async def broken(db, organization_id=None):
        raise RuntimeError("no profile")

    monkeypatch.setattr(org_context, "current_profile", broken)
    assert await ctem_relevance.live_relevance_bar() == 50


# Fixed factor set and weights of the analyst (#2431), one constant for the persona and the
# finalize step that computes the score (#2763).
_FACTORS = {name: weight / 100 for name, weight in ba.CTEM_RELEVANCE_WEIGHTS.items()}


def _analyst() -> str:
    return (_PERSONAS / "ctem-threat-relevance-analyst.md").read_text()


def test_the_analyst_names_every_factor_with_a_fixed_weight_summing_to_one():
    analyst = _analyst()
    found = {m.group(1): float(m.group(2)) for m in re.finditer(r"`(\w+)` weight (0\.\d+)", analyst)}
    assert found == _FACTORS
    assert round(sum(found.values()), 6) == 1.0
    assert "the weighted sum of the factor scores you wrote" in analyst
    assert "Never another factor, never another weight." in analyst
    assert sum(ba.CTEM_RELEVANCE_WEIGHTS.values()) == 100


def test_the_analyst_never_adds_up_the_score_itself() -> None:
    analyst = _analyst()
    assert "write the sum so it can be checked" not in analyst
    assert "the platform computes it from your factors" in analyst
    assert "never add them up in `reason`" in analyst


def test_the_analyst_finalizes_on_the_computed_score() -> None:
    analyst = next(a for a in ba.CTEM_FLEET_AGENTS if a["slug"] == "ctem-threat-relevance-analyst")
    assert analyst["finalize_tool_ref"] == {"source": "builtin", "tool_name": "ctem_relevance_score"}


def _answer(score: int, relevant: bool, factors: dict[str, int]) -> str:
    threat = {
        "stix_id": "intrusion-set--1",
        "name": "T",
        "relevant": relevant,
        "score": score,
        "factors": [{"name": n, "score": s, "evidence": "e"} for n, s in factors.items()],
        "reason": "r",
    }
    return json.dumps({"threats": [threat]})


_OBSERVED = {"sector": 40, "region": 50, "software": 60, "primary_assets": 70, "pir": 45, "activity": 80}


def test_the_weighted_score_of_the_observed_factors_is_58() -> None:
    from app.services.builtin_tools.ctem_relevance import weighted_score

    factors = [{"name": n, "score": s} for n, s in _OBSERVED.items()]
    assert weighted_score(factors) == 58
    # Half up: 22.5 rounds to 23, where Python's round() would give the even 22.
    assert (
        weighted_score(
            [{"name": "pir", "score": 50}, {"name": "sector", "score": 50}, {"name": "software", "score": 25}]
        )
        == 23
    )
    assert weighted_score([{"name": "pir", "score": 1}]) == 0
    for bad in (
        None,
        [{"name": "other", "score": 1}],
        [{"name": "pir", "score": 101}],
        [{"name": "pir", "score": True}],
        [{"name": "pir", "score": 1}, {"name": "pir", "score": 2}],
    ):
        assert weighted_score(bad) is None, bad


def test_a_wrong_submitted_score_is_corrected(caplog: pytest.LogCaptureFixture) -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    out = json.loads(correct_relevance_answer(_answer(56, True, _OBSERVED)))
    assert out["threats"][0]["score"] == 58 and out["threats"][0]["relevant"] is True
    assert "56 -> 58" in caplog.text


def test_a_right_answer_is_returned_untouched() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    content = _answer(58, True, _OBSERVED)
    assert correct_relevance_answer(content) is content
    for other in ("not json", json.dumps({"verdict": "x"}), json.dumps({"threats": [{"name": "no factors"}]})):
        assert correct_relevance_answer(other) is other


def test_a_score_over_the_bar_by_a_slip_ends_not_relevant() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    # 0.15*40 + 0.10*40 + 0.30*50 + 0.20*60 + 0.15*40 + 0.10*60 = 49
    factors = {"sector": 40, "region": 40, "software": 50, "primary_assets": 60, "pir": 40, "activity": 60}
    out = json.loads(correct_relevance_answer(_answer(51, True, factors)))
    assert out["threats"][0]["score"] == 49 and out["threats"][0]["relevant"] is False


def test_a_threat_relevant_by_the_pir_floor_stays_relevant() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    # The analyst called it relevant under the bar: the PIR floor rule did, and it holds.
    factors = {"sector": 0, "region": 0, "software": 0, "primary_assets": 0, "pir": 90, "activity": 50}
    out = json.loads(correct_relevance_answer(_answer(20, True, factors)))
    assert out["threats"][0]["score"] == 19 and out["threats"][0]["relevant"] is True


@pytest.mark.asyncio
async def test_the_finalize_tool_answers_the_corrected_json(monkeypatch) -> None:
    from app.services.builtin_tools import ctem_relevance
    from app.services.builtin_tools.ctem_relevance import TOOL_NAME, build_ctem_relevance_score_tool
    from app.tools.base import ToolCall

    async def _bar() -> int:
        return 50

    monkeypatch.setattr(ctem_relevance, "live_relevance_bar", _bar)

    defs, executor = build_ctem_relevance_score_tool()
    assert [d.name for d in defs] == [TOOL_NAME]
    assert next(iter(defs[0].input_schema["properties"])) == "response"
    result = await executor.execute_tool(
        ToolCall(id="c", name=TOOL_NAME, arguments={"response": _answer(56, True, _OBSERVED)})
    )
    assert not result.is_error
    assert json.loads(result.content)["threats"][0]["score"] == 58


def test_the_analyst_caps_an_unconfirmed_software_exposure():
    analyst = _analyst()
    assert "cap the `software` factor at 70" in analyst
    assert '"exposure unconfirmed"' in analyst
    for unconfirmed in ("SDK", "library", "package", "no CPE", "no version"):
        assert unconfirmed in analyst, unconfirmed
    assert "a CPE match" in analyst
    assert "`exposure_confirmed`" in analyst.split("## Output", 1)[1]


def test_the_analyst_schema_carries_the_factor_set_and_the_exposure_flag():
    schema = json.loads((_PERSONAS.parent / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    entry = schema["properties"]["threats"]["items"]
    assert entry["properties"]["exposure_confirmed"]["type"] == "boolean"
    assert "exposure_confirmed" in entry["required"]
    assert set(entry["properties"]["factors"]["items"]["properties"]["name"]["enum"]) == set(_FACTORS)


# #3948: the observed case, an untargeted library CVE in KEV, exploited, with a confirmed exposure.
_KEV_FACTORS = {"sector": 0, "region": 0, "software": 80, "primary_assets": 0, "pir": 70, "activity": 95}


def _kev_answer(*, known_exploited: bool, exposure_confirmed: bool, applicable: bool = True) -> str:
    threat = json.loads(_answer(44, False, _KEV_FACTORS))["threats"][0]
    threat["known_exploited"] = known_exploited
    threat["exposure_confirmed"] = exposure_confirmed
    if not applicable:
        for factor in threat["factors"]:
            factor["applicable"] = factor["name"] not in ("sector", "region")
    return json.dumps({"threats": [threat]})


def test_a_known_exploited_cve_with_a_confirmed_exposure_stays_relevant_at_44() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    out = json.loads(correct_relevance_answer(_kev_answer(known_exploited=True, exposure_confirmed=True), 50))
    threat = out["threats"][0]
    assert threat["score"] == 44
    assert threat["relevant"] is True
    assert "exploitation floor" in threat["relevance_override"]
    assert "score 44 under the bar 50" in threat["relevance_override"]


@pytest.mark.parametrize(("known_exploited", "exposure_confirmed"), [(False, True), (True, False), (False, False)])
def test_without_both_signals_the_score_rule_alone_decides(known_exploited: bool, exposure_confirmed: bool) -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    content = _kev_answer(known_exploited=known_exploited, exposure_confirmed=exposure_confirmed)
    out = json.loads(correct_relevance_answer(content, 50))
    threat = out["threats"][0]
    assert threat["score"] == 44 and threat["relevant"] is False
    assert "relevance_override" not in threat


def test_a_kev_claimed_relevant_by_the_analyst_is_returned_untouched_over_the_bar() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_answer(58, True, _OBSERVED))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=True)
    content = json.dumps({"threats": [threat]})
    # Over the bar the score rule holds: no override is written.
    assert correct_relevance_answer(content, 50) is content


def test_a_not_applicable_sector_and_region_leave_the_weighted_sum() -> None:
    from app.services.builtin_tools.ctem_relevance import weighted_score

    factors = [{"name": n, "score": s, "applicable": n not in ("sector", "region")} for n, s in _KEV_FACTORS.items()]
    # (80*30 + 0*20 + 70*15 + 95*10) / 75 = 4400 / 75 = 58.67, half up 59.
    assert weighted_score(factors) == 59
    # Every factor applicable: the fixed weights over 100, as before.
    assert weighted_score([{**f, "applicable": True} for f in factors]) == 44
    assert weighted_score([{"name": "pir", "score": 50, "applicable": "no"}]) is None
    assert weighted_score([{"name": n, "score": 90, "applicable": False} for n in _KEV_FACTORS]) == 0


def test_the_renormalised_score_lifts_the_untargeted_kev_case_over_the_bar() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    content = _kev_answer(known_exploited=False, exposure_confirmed=True, applicable=False)
    threat = json.loads(correct_relevance_answer(content, 50))["threats"][0]
    assert threat["score"] == 59 and threat["relevant"] is True
    assert "relevance_override" not in threat


def test_a_non_kev_untargeted_cve_stays_under_the_bar_after_renormalisation() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    factors = {"sector": 0, "region": 0, "software": 50, "primary_assets": 20, "pir": 0, "activity": 30}
    threat = json.loads(_answer(25, False, factors))["threats"][0]
    for factor in threat["factors"]:
        factor["applicable"] = factor["name"] not in ("sector", "region")
    threat.update(known_exploited=False, exposure_confirmed=False)
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    # (50*30 + 20*20 + 0*15 + 30*10) / 75 = 2200 / 75 = 29.33, 29.
    assert out["score"] == 29 and out["relevant"] is False


def test_the_personas_and_schema_carry_the_exploitation_floor() -> None:
    analyst = _analyst()
    assert "`known_exploited`" in analyst and "`relevance_override`" in analyst
    assert "`applicable` false" in analyst
    loop = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text()
    relevance = loop.split("1. **Relevance.**", 1)[1].split("2. **Review", 1)[0]
    assert "never close it at scoping" in relevance
    schema = json.loads((_PERSONAS.parent / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    entry = schema["properties"]["threats"]["items"]
    for field in ("known_exploited", "relevance_override"):
        assert field in entry["required"], field
    assert "applicable" in entry["properties"]["factors"]["items"]["required"]


# #4125: case f5bcc0d7, a development-only transitive dependency, not KEV, PIR 0, scored 13 by the analyst.
_DEV_DEP_FACTORS = {"sector": 0, "region": 0, "software": 30, "primary_assets": 20, "pir": 0, "activity": 10}


def _untargeted(score: int, factors: dict[str, int], *, known_exploited: bool = False) -> str:
    threat = json.loads(_answer(score, False, factors))["threats"][0]
    for factor in threat["factors"]:
        factor["applicable"] = factor["name"] not in ("sector", "region")
    threat.update(known_exploited=known_exploited, exposure_confirmed=False)
    return json.dumps({"threats": [threat]})


def test_a_not_relevant_threat_no_unread_fact_can_lift_is_settled() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    out = json.loads(correct_relevance_answer(_untargeted(13, _DEV_DEP_FACTORS), 50))["threats"][0]
    # (30*30 + 20*20 + 0*15 + 10*10) / 75 = 18.67, 19; software at 100: 3500 / 75 = 46.67, 47 < 50.
    assert out["score"] == 19 and out["relevant"] is False
    assert out["below_bar_settled"] is True


def test_a_not_relevant_threat_a_confirmed_exposure_could_lift_is_not_settled() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    factors = {"sector": 40, "region": 40, "software": 20, "primary_assets": 60, "pir": 40, "activity": 60}
    out = json.loads(correct_relevance_answer(_answer(40, False, factors), 50))["threats"][0]
    # 40 under the bar, 64 with the software exposure confirmed: the evidence request still matters.
    assert out["score"] == 40 and out["relevant"] is False
    assert out["below_bar_settled"] is False


def test_a_known_exploited_threat_without_exposure_reads_is_never_settled_under_the_bar() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    out = json.loads(correct_relevance_answer(_untargeted(19, _DEV_DEP_FACTORS, known_exploited=True), 50))
    assert out["threats"][0]["below_bar_settled"] is False


# #5297: a ransomware family scored 40 < 50 (64 with the software exposure), known exploited, no exposure confirmed.
_KEV_40_FACTORS = {"sector": 40, "region": 40, "software": 20, "primary_assets": 60, "pir": 40, "activity": 60}
_CLEAN_READS = [
    {"product": "FortiOS", "source": "inventory", "result": "none"},
    {"product": "ESXi", "source": "inventory", "result": "none"},
    {"product": "FortiOS", "source": "discovery", "result": "none"},
]


def _kev_below_bar(reads: list[dict[str, Any]] | None) -> dict[str, Any]:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=False)
    if reads is not None:
        threat["exposure_reads"] = reads
    return json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]


def test_a_known_exploited_threat_under_the_bar_whose_reads_ran_clean_is_settled() -> None:
    out = _kev_below_bar([dict(r) for r in _CLEAN_READS])
    assert out["relevant"] is False and out["below_bar_settled"] is True


@pytest.mark.parametrize(
    "reads",
    [
        None,
        [],
        # A name-only match of an exploited product, no version: a candidate.
        [{**_CLEAN_READS[0], "result": "candidate"}, *_CLEAN_READS[1:]],
        [{**_CLEAN_READS[0], "result": "failed"}, *_CLEAN_READS[1:]],
        [{**_CLEAN_READS[0], "result": "not_run"}, *_CLEAN_READS[1:]],
        # No discovery read.
        _CLEAN_READS[:2],
        # No inventory read.
        _CLEAN_READS[2:],
        [{"product": "FortiOS", "source": "web", "result": "none"}, *_CLEAN_READS],
    ],
)
def test_a_known_exploited_threat_with_a_candidate_or_a_missing_read_is_not_settled(reads: Any) -> None:
    assert _kev_below_bar(reads)["below_bar_settled"] is False


def test_a_label_only_a_discovery_read_names_is_a_surface_owed_no_inventory_read() -> None:
    """#6587, decided: ``Veeam`` cannot be told from a surface label, so only inventory reads name products."""
    out = _kev_below_bar([*_CLEAN_READS, {"product": "Veeam", "source": "discovery", "result": "none"}])
    assert out["below_bar_settled"] is True


def test_the_narrow_reading_is_the_one_in_force() -> None:
    from app.services.builtin_tools import ctem_relevance

    assert ctem_relevance.UNREAD_CLASS_READING == ctem_relevance.UNREAD_NARROW


def test_an_unreadable_class_with_a_pointer_holds_the_threat_unsettled() -> None:
    unread = {"product": "ESXi", "source": "inventory", "result": "unreadable", "pointer": "asset of type hypervisor"}
    out = _kev_below_bar([_CLEAN_READS[0], unread, _CLEAN_READS[2]])
    assert out["below_bar_settled"] is False
    assert "Not read:" not in out["reason"]


def test_an_unreadable_class_without_a_pointer_settles_and_the_reason_names_the_kind() -> None:
    unread = {"product": "ESXi", "source": "inventory", "result": "unreadable", "pointer": None}
    out = _kev_below_bar([_CLEAN_READS[0], unread, _CLEAN_READS[2]])
    assert out["relevant"] is False and out["below_bar_settled"] is True
    assert "Not read: ESXi" in out["reason"]
    assert "human check" in out["reason"] and "coverage" in out["reason"]
    assert "blind_spot" not in json.dumps(out)


def test_a_clean_settle_with_no_unread_kind_adds_no_coverage_sentence() -> None:
    out = _kev_below_bar([dict(r) for r in _CLEAN_READS])
    assert out["below_bar_settled"] is True and "Not read:" not in out["reason"]


def test_the_literal_reading_holds_every_unreadable_class() -> None:
    from app.services.builtin_tools.ctem_relevance import UNREAD_LITERAL, exposure_reads_clean

    unread = {"product": "ESXi", "source": "inventory", "result": "unreadable", "pointer": None}
    assert exposure_reads_clean({"exposure_reads": [_CLEAN_READS[0], unread, _CLEAN_READS[2]]}, UNREAD_LITERAL) is False


def test_an_unreadable_class_under_the_narrow_reading_holds_only_with_a_pointer() -> None:
    from app.services.builtin_tools.ctem_relevance import UNREAD_NARROW, exposure_reads_clean

    unread = {"product": "ESXi", "source": "inventory", "result": "unreadable", "pointer": None}
    threat = {"exposure_reads": [_CLEAN_READS[0], unread, _CLEAN_READS[2]]}
    assert exposure_reads_clean(threat, UNREAD_NARROW) is True
    unread["pointer"] = "inventory asset of type hypervisor"
    assert exposure_reads_clean(threat, UNREAD_NARROW) is False


def test_a_known_exploited_threat_with_a_confirmed_exposure_keeps_the_floor_whatever_its_other_reads() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [dict(r) for r in _CLEAN_READS]
    reads.append({"product": "ESXi", "source": "discovery", "result": "confirmed", "pointer": "host h1 7.0.2"})
    threat.update(known_exploited=True, exposure_confirmed=True, exposure_reads=reads)
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["relevant"] is True and out.get("below_bar_settled") is None
    # #5381: the same claim over reads that all ran clean is a contradiction, not a floor.
    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=True, exposure_reads=[dict(r) for r in _CLEAN_READS])
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["relevant"] is False and out["exposure_unbacked"] is True and out["below_bar_settled"] is False


def test_the_analyst_records_its_exposure_reads_and_the_orchestrator_requires_them() -> None:
    schema = json.loads((_PERSONAS.parent / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    entry = schema["properties"]["threats"]["items"]
    reads = entry["properties"]["exposure_reads"]["items"]
    assert reads["properties"]["result"]["enum"] == [
        "none",
        "candidate",
        "confirmed",
        "failed",
        "not_run",
        "unreadable",
    ]
    assert "exposure_reads" not in entry["required"]
    analyst = (_PERSONAS / "ctem-threat-relevance-analyst.md").read_text()
    assert "`exposure_reads`" in analyst
    orchestrator = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text()
    assert "it never holds a below-bar case open by itself" in orchestrator
    assert "reads ran and found no candidate (`below_bar_settled` true) is not doubt" in orchestrator


def test_a_relevant_threat_carries_no_settled_flag() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer, settled_below_bar

    threat = json.loads(_answer(58, True, _OBSERVED))["threats"][0]
    threat["below_bar_settled"] = True
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["below_bar_settled"] is None
    assert settled_below_bar({"factors": "x"}, ba.CTEM_RELEVANCE_WEIGHTS, 50) is None


def test_the_loop_closes_a_settled_not_relevant_case_instead_of_asking_evidence() -> None:
    loop = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text()
    relevance = loop.split("1. **Relevance.**", 1)[1].split("2. **Review", 1)[0]
    assert "`below_bar_settled` true" in relevance
    assert "never a new evidence request" in relevance
    assert "`below_bar_settled` false" in relevance
    schema = json.loads((_PERSONAS.parent / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    entry = schema["properties"]["threats"]["items"]
    assert entry["properties"]["below_bar_settled"]["type"] == ["boolean", "null"]
    assert "below_bar_settled" not in entry["required"]


def test_the_loop_routes_a_relevant_unconfirmed_threat_to_a_version_check():
    loop = (_PERSONAS / "ctem-threat-response-orchestrator.md").read_text()
    relevance = loop.split("1. **Relevance.**", 1)[1].split("2. **Review", 1)[0]
    assert "`exposure_confirmed` false" in relevance
    assert "identify the running version" in relevance
    assert "deferral" in relevance


# #5252: the finalize step states its corrections in the verdict, so the fields and `reason` never contradict.
def test_a_known_exploited_threat_claimed_settled_states_the_correction_in_its_reason() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_untargeted(19, _DEV_DEP_FACTORS, known_exploited=True))["threats"][0]
    threat["score"] = 28
    threat["below_bar_settled"] = True
    threat["reason"] = "No unread fact could plausibly lift the score to the bar, so below_bar_settled is true."
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["below_bar_settled"] is False and out["relevant"] is False
    assert out["reason"].startswith("No unread fact could plausibly lift the score")
    assert "Platform correction: below_bar_settled set to false: a known-exploited threat" in out["reason"]


def test_a_settled_claim_in_the_reason_alone_is_corrected_too() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_untargeted(19, _DEV_DEP_FACTORS, known_exploited=True))["threats"][0]
    threat["reason"] = "Under the bar, settled: nothing unread could lift it."
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["below_bar_settled"] is False
    assert "Platform correction: below_bar_settled set to false" in out["reason"]


def test_the_exploitation_floor_states_the_flip_to_relevant() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_kev_answer(known_exploited=True, exposure_confirmed=True))["threats"][0]
    threat["reason"] = "Not relevant, score 44 against a bar of 50."
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["relevant"] is True
    assert out["reason"] == (
        "Not relevant, score 44 against a bar of 50. Platform correction: relevant set to true: "
        "known exploited with a confirmed exposure, the exploitation floor."
    )


# #5381: the exposure reads are checked against exposure_confirmed and against the run's tool calls.
def _kev_floor(reads: list[dict[str, Any]], *, confirmed: bool = True, calls: list[str] | None = None) -> Any:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=confirmed, exposure_reads=reads)
    threat["reason"] = "Confirmed on 8 hosts by the endpoint scanner."
    return json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50, calls=calls))["threats"][0]


def test_a_confirmed_exposure_no_read_confirms_is_flagged_and_the_floor_does_not_fire() -> None:
    reads: list[dict[str, Any]] = [
        {"product": "FortiOS", "source": "inventory", "result": "candidate", "pointer": None},
        {"product": "FortiOS", "source": "discovery", "result": "none"},
    ]
    out = _kev_floor(reads)
    assert out["exposure_unbacked"] is True
    assert out["relevant"] is False and out["below_bar_settled"] is False
    assert "relevance_override" not in out or out["relevance_override"] is None
    assert (
        "Platform correction: exposure_unbacked set to true: exposure_confirmed is true but no exposure read"
        in out["reason"]
    )


def test_a_confirmed_exposure_a_confirmed_read_backs_passes_unchanged() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer, override_reason

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [
        {"product": "FortiOS", "source": "inventory", "result": "none"},
        {"product": "FortiOS", "source": "discovery", "result": "confirmed", "pointer": "findings f1, f2"},
    ]
    threat.update(known_exploited=True, exposure_confirmed=True, exposure_reads=reads, relevant=True)
    threat["relevance_override"] = override_reason(40, 50)
    content = json.dumps({"threats": [threat]})
    calls = ["search_software", "list_exposure_findings"]
    assert correct_relevance_answer(content, 50, calls=calls) is content


def test_a_candidate_with_a_pointer_backs_a_confirmed_exposure() -> None:
    reads = [
        {"product": "FortiOS", "source": "inventory", "result": "candidate", "pointer": "scanner hosts h1-h8"},
        {"product": "FortiOS", "source": "discovery", "result": "none"},
    ]
    out = _kev_floor(reads)
    assert out.get("exposure_unbacked") is None and out["relevant"] is True


def test_a_confirmed_read_beside_an_unconfirmed_exposure_is_flagged() -> None:
    reads = [
        {"product": "FortiOS", "source": "inventory", "result": "confirmed", "pointer": "asset a1 7.0.1"},
        {"product": "FortiOS", "source": "discovery", "result": "none"},
    ]
    out = _kev_floor(reads, confirmed=False)
    assert out["exposure_unbacked"] is True and out["below_bar_settled"] is False
    assert "an exposure read is confirmed but exposure_confirmed is not true" in out["reason"]


def test_reads_no_tool_call_backs_are_set_to_not_run_and_never_settle() -> None:
    reads = [dict(r) for r in _CLEAN_READS] + [{"product": "Veeam", "source": "inventory", "result": "none"}]
    out = _kev_floor(reads, confirmed=False, calls=["search_software", "get_ctem_cases_settings"])
    results = [(r["product"], r["source"], r["result"]) for r in out["exposure_reads"]]
    # One inventory call backs the first inventory read; the discovery read is backed by that call too.
    assert results == [
        ("FortiOS", "inventory", "none"),
        ("ESXi", "inventory", "not_run"),
        ("FortiOS", "discovery", "none"),
        ("Veeam", "inventory", "not_run"),
    ]
    assert out["below_bar_settled"] is False
    assert "2 exposure reads set to not_run: no tool call of the run backs them" in out["reason"]


def test_a_discovery_read_in_a_run_with_no_read_call_is_not_run() -> None:
    out = _kev_floor([dict(r) for r in _CLEAN_READS], confirmed=False, calls=[])
    assert {r["result"] for r in out["exposure_reads"]} == {"not_run"}
    assert out["below_bar_settled"] is False


def test_reads_every_tool_call_backs_still_settle() -> None:
    calls = ["search_software", "find_assets_running", "list_exposure_findings"]
    out = _kev_floor([dict(r) for r in _CLEAN_READS], confirmed=False, calls=calls)
    assert out["below_bar_settled"] is True and "not_run" not in out["reason"]


def test_unknown_calls_downgrade_nothing() -> None:
    out = _kev_floor([dict(r) for r in _CLEAN_READS], confirmed=False, calls=None)
    assert out["below_bar_settled"] is True


def test_one_inventory_call_backs_one_read_across_every_threat() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threats = []
    for _ in range(2):
        threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
        reads = [
            {"product": "FortiOS", "source": "inventory", "result": "none"},
            {"product": "FortiOS", "source": "discovery", "result": "none"},
        ]
        threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=reads)
        threats.append(threat)
    calls = ["search_software", "list_exposure_findings"]
    out = json.loads(correct_relevance_answer(json.dumps({"threats": threats}), 50, calls=calls))["threats"]
    # The single inventory call backs the first threat's inventory read only.
    assert [r["result"] for r in out[0]["exposure_reads"]] == ["none", "none"]
    assert [r["result"] for r in out[1]["exposure_reads"]] == ["not_run", "none"]
    assert out[0]["below_bar_settled"] is True
    assert out[1]["below_bar_settled"] is False


def test_the_finalize_tool_reads_the_turn_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.services.builtin_tools import ctem_relevance as cr
    from app.tools.base import ToolCall, finalize_turn_calls, finalizing_after

    async def _bar() -> int:
        return 50

    monkeypatch.setattr(cr, "live_relevance_bar", _bar)
    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=[dict(r) for r in _CLEAN_READS])
    content = json.dumps({"threats": [threat]})
    _defs, executor = cr.build_ctem_relevance_score_tool()

    async def _run() -> str:
        call = ToolCall(id="c", name=cr.TOOL_NAME, arguments={"response": content})
        with finalizing_after(["search_software"]):
            assert finalize_turn_calls() == ("search_software",)
            return (await executor.execute_tool(call)).content

    out = json.loads(asyncio.run(_run()))["threats"][0]
    assert finalize_turn_calls() is None
    assert [r["result"] for r in out["exposure_reads"]] == ["none", "not_run", "none"]
    assert out["below_bar_settled"] is False


def test_the_turn_call_names_take_the_larger_count_of_log_and_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.base import ChatMessage
    from app.services import agent_chat
    from app.tools.base import ToolCall

    messages = [
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(id="1", name="search_software", arguments={})]),
        ChatMessage(role="tool", content="[]", tool_call_id="1", name="search_software"),
    ]
    ledger = {"calls": [{"kind": "tool", "name": "search_software"}] * 2 + [{"kind": "model", "name": "m"}]}
    monkeypatch.setattr(agent_chat, "ledger_from_trace", lambda _ctx: ledger)
    assert agent_chat._turn_tool_call_names(messages, {}) == ["search_software", "search_software"]
    monkeypatch.setattr(agent_chat, "ledger_from_trace", lambda _ctx: (_ for _ in ()).throw(RuntimeError()))
    assert agent_chat._turn_tool_call_names(messages, None) == ["search_software"]


# #6164: a read "none" is checked against what the calls behind it returned.
def _rows_result(what: str, rows: list[dict[str, str]]) -> str:
    head = f"{what}: {len(rows)} matching, rows 1-{len(rows)}" if rows else f"{what}: 0 matching"
    return head + "; end of the results.\n" + json.dumps({"items": rows, "total": len(rows)})


_WIN_ROWS = [
    {"id": "0a1b2c3d-1111-4222-8333-444455556666", "name": "web-01"},
    {"id": "9f8e7d6c-1111-4222-8333-444455556666", "name": "web-02"},
]


def _kev_with_results(
    discovery_rows: list[dict[str, str]],
    *,
    pointer: str | None = None,
    inventory_product: str = "Windows",
    inventory_query: str = "Windows",
) -> dict[str, Any]:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer
    from app.tools.base import FinalizeTurnCall

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [
        {"product": inventory_product, "source": "inventory", "result": "none", "pointer": None},
        # The discovery read of the internet-facing Windows surface (the sighting of #6164).
        {"product": "Windows", "source": "discovery", "result": "none", "pointer": pointer},
    ]
    threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=reads)
    results = [
        FinalizeTurnCall("find_assets_running", {"product": inventory_query}, _rows_result("Assets running it", [])),
        FinalizeTurnCall(
            "search_assets",
            {"internet_facing": ["yes"], "os_family": ["windows"]},
            _rows_result("Assets", discovery_rows),
        ),
    ]
    calls = [r.name for r in results]
    content = json.dumps({"threats": [threat]})
    out: dict[str, Any] = json.loads(correct_relevance_answer(content, 50, calls=calls, results=results))["threats"][0]
    return out


def test_a_discovery_read_none_whose_call_returned_rows_is_corrected_and_never_settles() -> None:
    out = _kev_with_results(_WIN_ROWS)
    assert [r["result"] for r in out["exposure_reads"]] == ["none", "candidate"]
    assert out["below_bar_settled"] is False
    assert "Platform correction:" in out["reason"]
    assert "'Windows' (discovery) set from none to candidate" in out["reason"]
    assert "search_assets 2 rows" in out["reason"] and "0a1b2c3d" in out["reason"]


def test_the_same_answer_with_no_row_returned_is_unchanged_and_settled() -> None:
    out = _kev_with_results([])
    assert [r["result"] for r in out["exposure_reads"]] == ["none", "none"]
    assert out["below_bar_settled"] is True
    assert "Platform correction" not in out["reason"]


def test_a_pointer_naming_the_returned_assets_keeps_the_read() -> None:
    out = _kev_with_results(_WIN_ROWS, pointer="0a1b2c3d and 9f8e7d6c checked: patched build")
    assert [r["result"] for r in out["exposure_reads"]] == ["none", "none"]
    assert out["below_bar_settled"] is True


def test_a_pointer_naming_none_of_the_returned_assets_is_corrected() -> None:
    out = _kev_with_results(_WIN_ROWS, pointer="nothing relevant")
    assert out["exposure_reads"][1]["result"] == "candidate" and out["below_bar_settled"] is False


def test_a_combined_product_searched_by_one_part_is_not_run_for_the_other() -> None:
    out = _kev_with_results([], inventory_product="IIS/.NET Framework", inventory_query="IIS")
    assert out["exposure_reads"][0]["result"] == "not_run"
    assert out["below_bar_settled"] is False
    assert "no call of the run searched .NET Framework" in out["reason"]


def test_a_combined_product_searched_by_every_part_still_settles() -> None:
    from app.services.builtin_tools.ctem_relevance import CallRows, unsearched_parts
    from app.tools.base import FinalizeTurnCall

    read = {"product": "IIS/.NET Framework", "source": "inventory", "result": "none"}
    calls = [
        CallRows.of(FinalizeTurnCall("search_software", {"query": "IIS"}, "Software: 0 matching")),
        CallRows.of(FinalizeTurnCall("search_software", {"query": ".NET Framework"}, "Software: 0 matching")),
    ]
    assert unsearched_parts(read, calls) == []


def _inventory_calls(*specs: tuple[str, dict[str, Any], str]) -> list[Any]:
    from app.services.builtin_tools.ctem_relevance import CallRows
    from app.tools.base import FinalizeTurnCall

    return [CallRows.of(FinalizeTurnCall(name, args, result)) for name, args, result in specs]


_ZERO = "Software: 0 matching"


@pytest.mark.parametrize(
    "vendor_product",
    [{"product": "PAN-OS", "vendor": "Palo Alto Networks"}, {"product": "pan-os", "vendor": "paloaltonetworks"}],
)
def test_a_vendor_and_product_given_apart_search_a_label_that_writes_them_together(
    vendor_product: dict[str, str],
) -> None:
    from app.services.builtin_tools.ctem_relevance import unsearched_parts

    read = {"product": "Palo Alto PAN-OS / GlobalProtect (CVE-2026-0257)", "source": "inventory", "result": "none"}
    calls = _inventory_calls(
        ("find_assets_running", vendor_product, _ZERO),
        ("search_software", {"query": "GlobalProtect"}, _ZERO),
    )
    assert unsearched_parts(read, calls) == []


@pytest.mark.parametrize(
    "args",
    [
        {"product": "Veeam Backup & Replication"},
        {"product": "Veeam Backup and Replication", "vendor": "Veeam"},
        {"query": "Veeam"},
    ],
)
@pytest.mark.parametrize("label", ["Veeam Backup & Replication (CVE-2023-27532)", "Veeam Backup & Replication"])
def test_an_ampersand_and_a_cve_note_never_split_one_product(label: str, args: dict[str, str]) -> None:
    from app.services.builtin_tools.ctem_relevance import unsearched_parts

    tool = "search_software" if "query" in args else "find_assets_running"
    read = {"product": label, "source": "inventory", "result": "none"}
    assert unsearched_parts(read, _inventory_calls((tool, args, _ZERO))) == []


def test_a_label_note_never_hides_the_part_left_unsearched() -> None:
    from app.services.builtin_tools.ctem_relevance import unsearched_parts

    read = {"product": "IIS/.NET Framework (CVE-2026-1234)", "source": "inventory", "result": "none"}
    calls = _inventory_calls(("search_software", {"query": "IIS"}, _ZERO))
    assert unsearched_parts(read, calls) == [".NET Framework"]


def test_the_exact_label_searched_keeps_the_read_none_on_every_rerun() -> None:
    """#6426: the false not_run reopened the read and the loop re-delegated the same threat."""
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer
    from app.tools.base import FinalizeTurnCall

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [{"product": "Veeam Backup & Replication", "source": "inventory", "result": "none", "pointer": None}]
    threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=reads)
    results = [
        FinalizeTurnCall(
            "find_assets_running",
            {"product": "Veeam Backup & Replication", "vendor": "Veeam"},
            _rows_result("Assets running it", []),
        )
    ]
    content = json.dumps({"threats": [threat]})
    for _ in range(2):
        content = correct_relevance_answer(content, 50, calls=[r.name for r in results], results=results)
        out = json.loads(content)["threats"][0]
        assert [r["result"] for r in out["exposure_reads"]] == ["none"]
        assert "Platform correction" not in out["reason"]


def _kev_with_coverage(product: str, *searches: tuple[str, dict[str, str]]) -> dict[str, Any]:
    """A known-exploited threat under the bar whose inventory *searches* each answer 0 with the coverage note."""
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer
    from app.tools.base import FinalizeTurnCall

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [
        {"product": product, "source": "inventory", "result": "none", "pointer": None},
        {"product": "Internet-facing hosts", "source": "discovery", "result": "none", "pointer": None},
    ]
    threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=reads)
    coverage = {"uncovered": [{"category": "network_device", "sources_that_would": ["x"]}], "note": "0 means not"}
    zero = "Results: 0 matching; end of the results.\n" + json.dumps({"items": [], "coverage": coverage})
    results = [
        *(FinalizeTurnCall(tool, args, zero) for tool, args in searches),
        FinalizeTurnCall("search_assets", {"internet_facing": ["yes"]}, _rows_result("Assets", [])),
    ]
    content = json.dumps({"threats": [threat]})
    out = correct_relevance_answer(content, 50, calls=[r.name for r in results], results=results)
    answered: dict[str, Any] = json.loads(out)["threats"][0]
    return answered


@pytest.mark.parametrize(
    "search", [("find_assets_running", {"product": "IIS"}), ("search_software", {"query": "IIS"})], ids=lambda s: s[0]
)
def test_a_part_nobody_searched_is_not_run_whatever_the_coverage_note_says(search: tuple[str, dict[str, str]]) -> None:
    """#7176 (reverses #6426 on this point): the note lists what the inventory lacks, not what the product is."""
    out = _kev_with_coverage("IIS/.NET Framework", search)
    assert out["exposure_reads"][0]["result"] == "not_run"
    assert out["below_bar_settled"] is False
    assert "no call of the run searched .NET Framework" in out["reason"]
    assert "unreadable" not in out["reason"]


@pytest.mark.parametrize(
    ("product", "searches"),
    [
        ("FortiOS", [("search_software", {"query": "FortiOS"})]),
        (
            "Palo Alto PAN-OS / GlobalProtect (CVE-2026-0257)",
            [
                ("find_assets_running", {"product": "PAN-OS", "vendor": "Palo Alto Networks"}),
                ("search_software", {"query": "GlobalProtect"}),
            ],
        ),
        (
            "Veeam Backup & Replication (CVE-2023-27532)",
            [("find_assets_running", {"product": "Veeam Backup & Replication", "vendor": "Veeam"})],
        ),
    ],
    ids=["one product", "vendor and product apart", "ampersand and note"],
)
def test_a_fully_searched_none_stays_as_written_beside_the_coverage_note(
    product: str, searches: list[tuple[str, dict[str, str]]]
) -> None:
    out = _kev_with_coverage(product, *searches)
    assert [r["result"] for r in out["exposure_reads"]] == ["none", "none"]
    assert out["below_bar_settled"] is True


def test_a_call_no_word_ties_to_the_read_contradicts_nothing() -> None:
    from app.services.builtin_tools.ctem_relevance import CallRows, rows_behind_clean_read
    from app.tools.base import FinalizeTurnCall

    read = {"product": "ESXi", "source": "discovery", "result": "none"}
    broad = CallRows.of(
        FinalizeTurnCall("search_assets", {"internet_facing": ["yes"]}, _rows_result("Assets", _WIN_ROWS))
    )
    assert broad.rows == 2 and rows_behind_clean_read(read, [broad]) == []


def test_a_result_without_a_row_count_is_never_read_as_rows() -> None:
    from app.services.builtin_tools.ctem_relevance import CallRows
    from app.tools.base import FinalizeTurnCall

    assert CallRows.of(FinalizeTurnCall("search_assets", {"query": "x"}, None)).rows is None
    assert CallRows.of(FinalizeTurnCall("search_assets", {"query": "x"}, "Error: timeout.")).rows is None


def test_the_turn_call_results_pair_each_call_with_its_result() -> None:
    from app.llm.base import ChatMessage
    from app.services import agent_chat
    from app.tools.base import ToolCall

    messages = [
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="1", name="search_assets", arguments={"os_family": ["windows"]}),
                ToolCall(id="2", name="search_software", arguments={"query": "IIS"}),
            ],
        ),
        ChatMessage(role="tool", content="Assets: 2 matching", tool_call_id="1", name="search_assets"),
    ]
    out = agent_chat._turn_tool_call_results(messages)
    assert [(c.name, dict(c.arguments), c.result) for c in out] == [
        ("search_assets", {"os_family": ["windows"]}, "Assets: 2 matching"),
        ("search_software", {"query": "IIS"}, None),
    ]


def test_the_finalize_tool_reads_the_turn_results(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.services.builtin_tools import ctem_relevance as cr
    from app.tools.base import FinalizeTurnCall, ToolCall, finalize_turn_results, finalizing_after

    async def _bar() -> int:
        return 50

    monkeypatch.setattr(cr, "live_relevance_bar", _bar)
    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [
        {"product": "FortiOS", "source": "inventory", "result": "none"},
        {"product": "FortiOS", "source": "discovery", "result": "none"},
    ]
    threat.update(known_exploited=True, exposure_confirmed=False, exposure_reads=reads)
    content = json.dumps({"threats": [threat]})
    results = [FinalizeTurnCall("find_assets_running", {"product": "FortiOS"}, _rows_result("Assets", _WIN_ROWS))]
    _defs, executor = cr.build_ctem_relevance_score_tool()

    async def _run() -> str:
        call = ToolCall(id="c", name=cr.TOOL_NAME, arguments={"response": content})
        with finalizing_after(["find_assets_running"], results):
            assert finalize_turn_results() == tuple(results)
            return (await executor.execute_tool(call)).content

    out = json.loads(asyncio.run(_run()))["threats"][0]
    assert finalize_turn_results() is None
    assert [r["result"] for r in out["exposure_reads"]] == ["candidate", "candidate"]
    assert out["below_bar_settled"] is False


# #6587: the discovery label names a surface, and the surface rows are checked whatever the label.
_SURFACE = "Internet-facing Windows hosts"
_SURFACE_ARGS = {"internet_facing": ["yes"], "os_family": ["windows"]}


def _finding(host: str, number: int = 1) -> dict[str, Any]:
    """The keys of ``exposure_findings.to_dict`` a pointer may name an asset by."""
    return {
        "id": f"{number}0000000-aaaa-4bbb-8ccc-dddddddddddd",
        "asset_key": f"{number}1111111-aaaa-4bbb-8ccc-dddddddddddd",
        "finding_key": "CVE-2017-11882",
        "title": "Equation Editor memory corruption",
        "identity_keys": [host],
    }


def _findings_result(rows: list[dict[str, Any]], *, total: int | None = None, cursor: str | None = None) -> str:
    return json.dumps({"findings": rows, "next_cursor": cursor, "total": total})


def _office_threat(label: str, pointer: str | None = None, *, confirmed: bool = False) -> dict[str, Any]:
    threat: dict[str, Any] = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    reads = [
        {"product": "Microsoft Equation Editor", "source": "inventory", "result": "none", "pointer": None},
        {"product": "Microsoft Office", "source": "inventory", "result": "none", "pointer": None},
        {"product": label, "source": "discovery", "result": "none", "pointer": pointer},
    ]
    threat.update(known_exploited=True, exposure_confirmed=confirmed, exposure_reads=reads, below_bar_settled=True)
    return threat


def _finalized(threats: list[dict[str, Any]], *specs: tuple[str, dict[str, Any], str]) -> list[dict[str, Any]]:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer
    from app.tools.base import FinalizeTurnCall

    results = [
        FinalizeTurnCall("search_software", {"query": "Microsoft Equation Editor"}, _rows_result("Software", [])),
        FinalizeTurnCall("search_software", {"query": "Microsoft Office"}, _rows_result("Software", [])),
        *(FinalizeTurnCall(name, args, result) for name, args, result in specs),
    ]
    content = json.dumps({"threats": threats})
    out = correct_relevance_answer(content, 50, calls=[r.name for r in results], results=results)
    answered: list[dict[str, Any]] = json.loads(out)["threats"]
    return answered


def _surface_run(
    rows: list[dict[str, str]], *, label: str = _SURFACE, pointer: str | None = None, confirmed: bool = False
) -> dict[str, Any]:
    threat = _office_threat(label, pointer, confirmed=confirmed)
    return _finalized([threat], ("search_assets", _SURFACE_ARGS, _rows_result("Assets", rows)))[0]


@pytest.mark.parametrize("label", [_SURFACE, "Microsoft Office"])
def test_a_surface_read_that_returned_nothing_settles_whatever_its_label(label: str) -> None:
    out = _surface_run([], label=label)
    assert out["exposure_reads"][2]["result"] == "none" and out["below_bar_settled"] is True
    assert "Platform correction" not in out["reason"]


@pytest.mark.parametrize("label", [_SURFACE, "Microsoft Office"])
def test_surface_rows_no_pointer_explains_make_the_read_a_candidate_whatever_its_label(label: str) -> None:
    out = _surface_run(_WIN_ROWS, label=label)
    assert out["exposure_reads"][2]["result"] == "candidate" and out["below_bar_settled"] is False
    assert f"{label!r} (discovery) set from none to candidate" in out["reason"]
    assert "search_assets 2 rows" in out["reason"]
    assert f"held by: the read {label!r} (discovery) is candidate." in out["reason"]


@pytest.mark.parametrize(
    ("pointer", "settled"),
    [
        ("web-01 and web-02: no Office installed", True),
        ("0a1b2c3d, 9f8e7d6c: no Office installed", True),
        # One of the two returned hosts is left unexplained.
        ("web-01: no Office installed", False),
        # A longer name is another host.
        ("web-01 and web-020: no Office installed", False),
    ],
)
def test_every_surface_row_must_be_named(pointer: str, settled: bool) -> None:
    out = _surface_run(_WIN_ROWS, pointer=pointer)
    assert out["exposure_reads"][2]["result"] == ("none" if settled else "candidate")
    assert out["below_bar_settled"] is settled


def test_a_surface_page_that_is_not_the_whole_result_stays_a_candidate() -> None:
    page = "Assets: 60 matching, rows 1-2; next offset 2.\n" + json.dumps({"items": _WIN_ROWS, "total": 60})
    threat = _office_threat(_SURFACE, "web-01 and web-02: no Office installed")
    out = _finalized([threat], ("search_assets", _SURFACE_ARGS, page))[0]
    assert out["exposure_reads"][2]["result"] == "candidate" and out["below_bar_settled"] is False
    assert "more rows than the run read" in out["reason"]


@pytest.mark.parametrize(
    "lost",
    [
        "[Earlier search_assets result (9,000 chars) cleared to keep the working context focused.]",
        "Error: the inventory could not be read right now (Assets). Say so; do not guess it.",
    ],
)
def test_a_surface_call_whose_result_is_unknown_holds_the_read_until_it_is_read_again(lost: str) -> None:
    out = _finalized([_office_threat(_SURFACE)], ("search_assets", _SURFACE_ARGS, lost))[0]
    assert out["exposure_reads"][2]["result"] == "candidate" and out["below_bar_settled"] is False
    assert "search_assets result not read" in out["reason"]
    again = ("search_assets", _SURFACE_ARGS, _rows_result("Assets", []))
    out = _finalized([_office_threat(_SURFACE)], ("search_assets", _SURFACE_ARGS, lost), again)[0]
    assert out["below_bar_settled"] is True


@pytest.mark.parametrize("query", ["CVE-2017-11882", "Microsoft Office"])
@pytest.mark.parametrize("total", [2, None])
def test_exposure_findings_rows_are_read_from_their_payload(query: str, total: int | None) -> None:
    """A findings read on the inventory product is checked too: the inventory read cannot back it."""
    result = _findings_result([_finding("web-01"), _finding("web-02", 2)], total=total)
    call = ("list_exposure_findings", {"query": query}, result)
    out = _finalized([_office_threat("Exposure findings")], call)[0]
    assert out["exposure_reads"][2]["result"] == "candidate" and out["below_bar_settled"] is False
    assert "list_exposure_findings 2 rows" in out["reason"]
    # The pointer names the assets, not the ids of the findings.
    named = _office_threat("Exposure findings", "web-01 and web-02: remediated, rescan pending")
    assert _finalized([named], call)[0]["below_bar_settled"] is True


def test_no_exposure_finding_settles_and_an_unread_page_does_not() -> None:
    def run(result: str) -> dict[str, Any]:
        threat = _office_threat("Exposure findings", "web-01: remediated")
        return _finalized([threat], ("list_exposure_findings", {"query": "CVE-2017-11882"}, result))[0]

    assert run(_findings_result([], total=0))["below_bar_settled"] is True
    assert run(_findings_result([_finding("web-01")], cursor="next"))["below_bar_settled"] is False
    # A result cut before its end still counts the rows it shows.
    assert run(_findings_result([_finding("web-01")])[:-40])["below_bar_settled"] is False


def test_a_finding_read_by_id_is_a_row() -> None:
    call = ("get_exposure_finding", {"finding_id": _finding("web-01")["id"]}, json.dumps(_finding("web-01")))
    assert _finalized([_office_threat(_SURFACE)], call)[0]["below_bar_settled"] is False
    named = _office_threat(_SURFACE, "web-01: remediated")
    assert _finalized([copy.deepcopy(named)], call)[0]["below_bar_settled"] is True
    # Cut before its end, the row it shows is still a row and nothing in it can be named.
    assert _finalized([named], (*call[:2], call[2][:-5]))[0]["below_bar_settled"] is False


def test_the_inventory_rows_of_one_threat_are_not_the_surface_of_another() -> None:
    other = _office_threat("Internet-facing appliances")
    other["exposure_reads"][:2] = [
        {"product": "FortiOS", "source": "inventory", "result": "candidate", "pointer": "web-01"}
    ]
    out = _finalized(
        [_office_threat(_SURFACE), other],
        ("search_assets", _SURFACE_ARGS, _rows_result("Assets", [])),
        ("find_assets_running", {"product": "FortiOS"}, _rows_result("Assets running it", _WIN_ROWS)),
    )
    assert out[0]["exposure_reads"][2]["result"] == "none" and out[0]["below_bar_settled"] is True
    assert out[1]["below_bar_settled"] is False


def test_a_read_the_platform_set_to_candidate_never_backs_a_confirmed_exposure() -> None:
    out = _surface_run(_WIN_ROWS, pointer="nothing relevant", confirmed=True)
    assert out["exposure_reads"][2]["result"] == "candidate"
    assert out["exposure_unbacked"] is True and out["relevant"] is False
    assert out["below_bar_settled"] is False


@pytest.mark.parametrize(
    ("reads", "held"),
    [
        (_CLEAN_READS[:2], "the discovery read is missing"),
        (_CLEAN_READS[2:], "the inventory read is missing"),
        *(
            ([{**_CLEAN_READS[0], "result": result}, *_CLEAN_READS[1:]], f"the read 'FortiOS' (inventory) is {result}")
            for result in ("candidate", "failed", "not_run")
        ),
    ],
)
def test_the_reason_names_the_read_that_holds_the_settle(reads: list[dict[str, Any]], held: str) -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    threat = json.loads(_answer(40, False, _KEV_40_FACTORS))["threats"][0]
    threat.update(known_exploited=True, exposure_confirmed=False, below_bar_settled=True, exposure_reads=reads)
    out = json.loads(correct_relevance_answer(json.dumps({"threats": [threat]}), 50))["threats"][0]
    assert out["below_bar_settled"] is False and f"held by: {held}." in out["reason"]


def test_the_analyst_is_told_a_discovery_read_names_a_surface_and_explains_its_rows() -> None:
    schema = json.loads((_PERSONAS.parent / "agent_output_schema" / "ctem-threat-relevance-analyst.json").read_text())
    read = schema["properties"]["threats"]["items"]["properties"]["exposure_reads"]["items"]["properties"]
    assert "surface or population" in read["product"]["description"]
    assert "why it is not exposed" in read["pointer"]["description"]
    assert "the surface or population read" in _analyst()
    assert "lists in `pointer` each host its calls returned" in _analyst()


def test_a_platform_written_settled_flag_alone_leaves_the_reason_as_written() -> None:
    from app.services.builtin_tools.ctem_relevance import correct_relevance_answer

    out = json.loads(correct_relevance_answer(_untargeted(13, _DEV_DEP_FACTORS), 50))["threats"][0]
    # The normal finalize writes below_bar_settled over a null: nothing contradicts it, nothing is appended.
    assert out["below_bar_settled"] is True and out["reason"] == "r"
    # A score fixed alone is not stated either: the persona never quotes a total in `reason`.
    assert json.loads(correct_relevance_answer(_answer(56, True, _OBSERVED)))["threats"][0]["reason"] == "r"
