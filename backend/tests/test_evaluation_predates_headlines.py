"""A run scored before the three headlines existed is flagged on the run payloads (#5257).

Migration ``s5257legcols1`` keeps a historical run's retired speed and overall
scores under ``headline_details.legacy_scores``; the run and run-search payloads
serve ``predates_headlines`` from it so the UI gives the true N/A reason.
"""

from types import SimpleNamespace

import pytest
from app.api.v1.evaluations import predates_headlines
from app.api.v1.schemas.evaluation import (EvaluationRunResponse,
                                           RunSearchResultItem)


@pytest.mark.parametrize(
    ("headline_details", "expected"),
    [
        ({"legacy_scores": {"speed_score": 40.0, "overall_score": 64.0}}, True),
        ({"legacy_scores": {"overall_score": 64.0}, "excluded": []}, True),
        ({"quality_metric_keys": ["bleu"]}, False),
        ({"legacy_scores": {}}, False),
        (None, False),
    ],
)
def test_predates_headlines_reads_the_kept_legacy_scores(headline_details, expected):
    assert predates_headlines(SimpleNamespace(headline_details=headline_details)) is expected


def test_both_run_payloads_declare_the_flag():
    # A response_model silently drops a field it does not declare.
    assert "predates_headlines" in EvaluationRunResponse.model_fields
    assert "predates_headlines" in RunSearchResultItem.model_fields
    assert EvaluationRunResponse.model_fields["predates_headlines"].default is False
    assert RunSearchResultItem.model_fields["predates_headlines"].default is False
