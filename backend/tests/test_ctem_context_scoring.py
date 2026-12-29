"""The qualitative CTEM scores against the organization context (#11464)."""

from __future__ import annotations

from app.services.ctem.core.context_scoring import (
    CONTEXT_FIELDS,
    STAGE_CONTEXT_FIELDS,
    context_state,
    qualitative_stage_score,
    stage_coverage,
    tailored_kev_score,
    with_context_scores,
)


def _payload() -> dict:
    return {
        "products": {"opencti": {"present": True}},
        "posture_score": 70,
        "weights": {"scoping": 0.5, "prioritization": 0.5},
        "headline": {"kev_tailored_count": 2},
        "stages": [
            {"key": "scoping", "score": 100},
            {"key": "prioritization", "score": 80},
            {"key": "validation", "score": None},
        ],
    }


def _every_stage() -> dict:
    return {
        "products": {"opencti": {"present": True}},
        "weights": dict.fromkeys(STAGE_CONTEXT_FIELDS, 0.2),
        "stages": [{"key": key, "score": 80} for key in STAGE_CONTEXT_FIELDS],
    }


def test_every_stage_reads_context_fields_of_the_contract():
    from app.services.organization.profile import CONTRACT_FIELDS

    paths = {path for path, _label in CONTRACT_FIELDS}
    assert set(STAGE_CONTEXT_FIELDS) == {"scoping", "discovery", "prioritization", "validation", "remediation"}
    assert set(CONTEXT_FIELDS) <= paths


def test_coverage_is_the_share_of_the_stage_fields_filled():
    assert stage_coverage("scoping", set()) == 1.0
    assert stage_coverage("scoping", {"primary_assets", "software"}) == 0.5
    assert stage_coverage("scoping", set(STAGE_CONTEXT_FIELDS["scoping"])) == 0.0


def test_full_context_keeps_the_evidence_and_none_gives_no_score():
    assert qualitative_stage_score("scoping", 100, set()) == 100
    assert qualitative_stage_score("scoping", 100, set(STAGE_CONTEXT_FIELDS["scoping"])) is None
    assert qualitative_stage_score("scoping", None, set()) is None


def test_half_the_context_keeps_seventy_percent():
    # 0.4 + 0.6 * 0.5 = 0.7
    assert qualitative_stage_score("scoping", 100, {"primary_assets", "software"}) == 70


def test_known_exploited_in_the_stack_pulls_prioritization_down():
    assert tailored_kev_score(0) == 100
    assert tailored_kev_score(2) == 60
    assert tailored_kev_score(9) == 0
    assert tailored_kev_score(None) is None
    assert tailored_kev_score(True) is None
    # (80 + 60) / 2 = 70, full context.
    assert qualitative_stage_score("prioritization", 80, set(), 2) == 70
    # Without a tailored count the evidence is the quantitative score.
    assert qualitative_stage_score("prioritization", 80, set(), None) == 80


def test_context_state_names_the_empty_fields():
    assert context_state(set(CONTEXT_FIELDS)) == {"state": "missing", "missing_fields": list(CONTEXT_FIELDS)}
    assert context_state(set()) == {"state": "complete", "missing_fields": []}
    partial = context_state({"software", "currency"})
    assert partial == {"state": "partial", "missing_fields": ["software"]}
    assert context_state(None) == {"state": "unknown", "missing_fields": []}


def test_the_escalation_threshold_is_an_optional_setting_never_a_gap():
    """#6843: no threshold means "decided by policy", so it neither lowers a score nor is reported."""
    from app.services.organization import profile as oc

    threshold = "risk_appetite.approval_threshold"
    assert threshold not in CONTEXT_FIELDS
    assert threshold not in oc.missing_fields(oc.parse_profile({}))
    out = with_context_scores(_every_stage(), missing_fields=[threshold])
    assert out["context"]["state"] == "complete"
    assert {s["key"]: s["qualitative_score"] for s in out["stages"]} == dict.fromkeys(STAGE_CONTEXT_FIELDS, 80)
    assert out["qualitative_score"] == 80


def test_a_gap_is_asked_for_only_when_a_stage_that_reads_it_is_scored():
    missing = ["software", "primary_assets", "pir_ids"]
    out = with_context_scores(_payload(), missing_fields=missing)
    stages = {s["key"]: s for s in out["stages"]}
    assert out["context"]["gaps"] == ["primary_assets", "software", "pir_ids"]
    assert stages["scoping"]["context_gaps"] == ["primary_assets", "software"]
    # Validation has no measured score: its empty fields are named, never asked for.
    assert stages["validation"]["context_missing"] == ["primary_assets", "software"]
    assert stages["validation"]["context_gaps"] == []

    nothing_scored = {**_payload(), "stages": [{"key": key, "score": None} for key in STAGE_CONTEXT_FIELDS]}
    assert with_context_scores(nothing_scored, missing_fields=list(CONTEXT_FIELDS))["context"]["gaps"] == []


def test_the_requirements_are_asked_for_only_with_opencti_connected():
    for products in ({}, {"opencti": {"present": False}}):
        out = with_context_scores({**_payload(), "products": products}, missing_fields=["pir_ids"])
        assert out["context"]["gaps"] == []
        assert out["context"]["missing_fields"] == ["pir_ids"]


def test_an_unreadable_context_claims_nothing_missing():
    out = with_context_scores(_payload(), missing_fields=None)
    assert out["context"] == {"state": "unknown", "missing_fields": [], "gaps": [], "inventory_fed": False}
    assert out["qualitative_score"] is None
    assert all(s["qualitative_score"] is None and s["context_gaps"] == [] for s in out["stages"])


def test_payload_gets_both_scores_and_keeps_the_quantitative_ones():
    out = with_context_scores(_payload(), missing_fields=[])
    assert out["posture_score"] == 70
    stages = {s["key"]: s for s in out["stages"]}
    assert stages["scoping"]["score"] == 100
    assert stages["scoping"]["qualitative_score"] == 100
    assert stages["prioritization"]["qualitative_score"] == 70
    assert stages["validation"]["qualitative_score"] is None
    assert stages["validation"]["qualitative_band"] == "unknown"
    # Weighted 0.5 / 0.5 over the two stages that have one.
    assert out["qualitative_score"] == 85
    assert out["qualitative_band"] == "good"
    assert out["context"] == {"state": "complete", "missing_fields": [], "gaps": [], "inventory_fed": False}


def test_an_empty_context_gives_no_qualitative_score_anywhere():
    out = with_context_scores(_payload(), missing_fields=list(CONTEXT_FIELDS))
    assert out["qualitative_score"] is None
    assert all(s["qualitative_score"] is None for s in out["stages"])
    assert out["context"]["state"] == "missing"
    assert out["stages"][0]["context_missing"] == list(STAGE_CONTEXT_FIELDS["scoping"])


def test_the_input_payload_is_not_changed():
    payload = _payload()
    with_context_scores(payload, missing_fields=["software"])
    assert "qualitative_score" not in payload
    assert "qualitative_score" not in payload["stages"][0]
