# SPDX-License-Identifier: Apache-2.0

"""The analyst's answer goes through its seeded schema, then the finalize step, with its PIR (#7470)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.agents.seed import _resolve_seed_schema
from app.services.builtin_tools.ctem_relevance import correct_relevance_answer
from app.services.ctem.cases import relevance_record
from app.services.structured_output import deliver_json_answer_with_contract

PIR = "11111111-1111-4111-8111-111111111111"
ACTIVE = frozenset({PIR})
_UNSET = object()


def _schema(slug: str = "ctem-threat-relevance-analyst") -> dict[str, Any]:
    schema = _resolve_seed_schema(slug)
    assert schema is not None
    return schema


def _threat(pir_id: Any = PIR, *, other: int = 45, pir: int = 90, score: int = 52, **extra: Any) -> dict[str, Any]:
    factors = dict.fromkeys(("sector", "region", "software", "primary_assets", "activity"), other) | {"pir": pir}
    threat = {
        "stix_id": "intrusion-set--1",
        "name": "T",
        "relevant": True,
        "score": score,
        "factors": [{"name": n, "score": s, "evidence": "e", "applicable": True} for n, s in factors.items()],
        "exposure_confirmed": False,
        "known_exploited": False,
        "known_exploited_evidence": [],
        "relevance_override": None,
        "context_fields": [],
        "missing_context": [],
        "reason": "r",
        **extra,
    }
    return threat if pir_id is _UNSET else {**threat, "pir_id": pir_id}


class _Reprompt:
    """The model asked once more: it answers *again* (``None``: nothing)."""

    def __init__(self, again: str | None = None) -> None:
        self.again = again
        self.asked: list[str] = []

    async def __call__(self, corrective: str, _answer: str) -> str | None:
        self.asked.append(corrective)
        return self.again


async def _run(
    threat: dict[str, Any],
    *,
    active: frozenset[str] = ACTIVE,
    schema: dict[str, Any] | None = None,
    reprompt: _Reprompt | None = None,
) -> tuple[dict[str, Any], Any]:
    """*threat* as a run delivers it: held to the schema, then finalized."""
    delivery = await deliver_json_answer_with_contract(
        json.dumps({"threats": [threat]}), "json", schema or _schema(), log_context="t", reprompt=reprompt
    )
    finalized = correct_relevance_answer(delivery.content, 50, active=active)
    return json.loads(finalized)["threats"][0], delivery


def _pir_factor(threat: dict[str, Any]) -> dict[str, Any]:
    factors: list[dict[str, Any]] = threat["factors"]
    return next(f for f in factors if f["name"] == "pir")


async def test_an_active_pir_counts_through_the_schema() -> None:
    out, delivery = await _run(_threat())
    assert delivery.schema_errors == []
    assert (out["pir_id"], _pir_factor(out)["score"]) == (PIR, 90)
    assert (out["score"], out["relevant"]) == (52, True)
    assert "PIR factor not counted" not in out["reason"]


async def test_a_threat_relevant_by_the_pir_rule_stays_relevant() -> None:
    out, _ = await _run(_threat(other=18, score=29, pir_score=90, pir_bar=75))
    assert (out["score"], out["relevant"]) == (29, True)
    assert out.get("below_bar_settled") is not True
    assert (out["pir_score"], out["pir_bar"]) == (90, 75)
    record = {k: out[k] for k in ("score", "relevant", "pir_score", "pir_bar", "pir_id")}
    assert relevance_record.relevance_record({**record, "bar": 50, "rule": "pir_bar"})["rule"] == "pir_bar"


@pytest.mark.parametrize("pir_id", ["22222222-2222-4222-8222-222222222222", None])
async def test_a_pir_that_is_not_active_or_not_named_never_counts(pir_id: str | None) -> None:
    out, delivery = await _run(_threat(pir_id, pir_score=90, pir_bar=75))
    assert delivery.schema_errors == []
    assert (_pir_factor(out)["score"], out["relevant"]) == (0, False)
    assert "PIR factor not counted" in out["reason"]
    # Left in the answer, its figures would qualify the case by the PIR rule.
    assert (out["pir_score"], out["pir_bar"]) == (None, None)


async def test_with_no_active_pir_the_factor_does_not_apply_and_null_is_valid() -> None:
    threat = _threat(None, other=60, pir=0, score=60)
    threat["factors"][-1]["applicable"] = False
    out, delivery = await _run(threat, active=frozenset())
    assert delivery.schema_errors == []
    assert (out["score"], out["relevant"], out["reason"]) == (60, True, "r")


async def test_the_name_match_cves_reach_the_case_record() -> None:
    links = [{"cve": "CVE-2026-1234", "confidence": 50}]
    out, _ = await _run(_threat(name_match_cves=links))
    record = relevance_record.relevance_record({"score": 52, "bar": 50, "name_match_cves": out["name_match_cves"]})
    assert record["name_match_cves"] == links


async def test_a_pir_id_left_out_is_asked_once_then_null_and_the_run_completes() -> None:
    silent = _Reprompt()
    out, delivery = await _run(_threat(_UNSET), reprompt=silent)
    assert len(silent.asked) == 1 and "pir_id" in silent.asked[0]
    assert (delivery.schema_errors, delivery.stop_reason) == ([], None)
    assert out["pir_id"] is None

    stubborn = _Reprompt(json.dumps({"threats": [_threat(_UNSET)]}))
    out, delivery = await _run(_threat(_UNSET), reprompt=stubborn)
    assert (delivery.schema_errors, delivery.stop_reason, out["pir_id"]) == ([], None, None)


async def test_the_second_ask_gets_the_pir() -> None:
    out, delivery = await _run(_threat(_UNSET), reprompt=_Reprompt(json.dumps({"threats": [_threat()]})))
    assert delivery.reprompted and delivery.schema_errors == []
    assert (out["pir_id"], out["relevant"]) == (PIR, True)


async def test_an_answer_off_its_schema_for_anything_else_stays_partial() -> None:
    threat = _threat(_UNSET)
    del threat["reason"]
    _, delivery = await _run(threat, reprompt=_Reprompt())
    assert delivery.stop_reason == "schema_violation"
    assert any("reason" in error for error in delivery.schema_errors)
    assert "pir_id" not in json.loads(delivery.content)["threats"][0]


async def test_a_copy_that_keeps_the_former_schema_still_completes() -> None:
    schema = _schema()
    entry = schema["properties"]["threats"]["items"]
    for field in ("pir_id", "pir_score", "pir_bar", "name_match_cves"):
        del entry["properties"][field]
    entry["required"].remove("pir_id")
    out, delivery = await _run(_threat(), schema=schema)
    assert (delivery.schema_errors, delivery.stop_reason) == ([], None)
    assert "PIR factor not counted" in out["reason"]


async def test_the_quantifier_proposals_survive_the_schema() -> None:
    answer = {
        "scenarios": [],
        "proposed_scenario": {
            "asset": "Payroll",
            "threat": "Ransomware",
            "frequency": "0.2 per year",
            "magnitude": None,
            "sources": ["OpenCRQ threat catalogue"],
        },
        "proposed_control_level": {"control": "Patch management", "level": "3", "source": "endpoint manager"},
    }
    schema = _schema("ctem-risk-quantifier")
    delivery = await deliver_json_answer_with_contract(
        json.dumps(answer), "json", schema, log_context="t", reprompt=None
    )
    assert delivery.schema_errors == []
    assert json.loads(delivery.content) == answer
    bare = await deliver_json_answer_with_contract(
        '{"scenarios": [], "proposed_scenario": null}', "json", schema, log_context="t", reprompt=None
    )
    assert bare.schema_errors == []
