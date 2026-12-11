# SPDX-License-Identifier: Apache-2.0

"""The source filter of a findings destination (#5007): ``finding_providers`` reaches every distributor's read."""

from __future__ import annotations

import uuid

import pytest

from app.services import exposure_destinations as dest
from app.services import exposure_distribution_opencrq as crq
from app.services import exposure_findings as ef
from app.services import organization_context_opencti_outbound as cti


@pytest.mark.parametrize("module", ["opencrq", "opencti", "openaev"])
def test_every_module_keeps_the_source_filter_lower_case(module: str) -> None:
    got = dest.clean_filters(module, {"finding_providers": ["Wiz", " TENABLE ", ""]})
    assert got["finding_providers"] == ["tenable", "wiz"]


def test_the_opencrq_and_openaev_read_filters_on_the_chosen_sources() -> None:
    # OpenAEV reads through the shared OpenCRQ filter (exposure_distribution_openaev.run_findings).
    flt = crq.finding_filter({"findings": True, "finding_providers": ["Wiz"]})
    assert flt.providers == ("wiz",)


def test_the_opencti_read_filters_on_the_chosen_sources() -> None:
    flt = cti.finding_filter({"push_findings": True, "finding_providers": ["wiz", "Tenable"]})
    assert flt.providers == ("wiz", "tenable")
    # #5062: every kind but a secret is read; OpenCTI counts what it cannot receive yet as a skip.
    assert "secret" not in flt.kinds and "vulnerability" in flt.kinds


def test_no_source_chosen_reads_every_source() -> None:
    assert crq.finding_filter({"findings": True}).providers == ()
    clauses = ef.filter_clauses(uuid.uuid4(), ef.FindingFilter(providers=()))
    assert not any("source_provider" in str(c) for c in clauses)


def test_the_source_clause_folds_the_chosen_providers() -> None:
    clauses = ef.filter_clauses(uuid.uuid4(), ef.FindingFilter(providers=(" Wiz ", "TENABLE")))
    clause = next(c for c in clauses if "source_provider" in str(c))
    values = clause.compile(compile_kwargs={"literal_binds": True})
    assert "'wiz'" in str(values) and "'tenable'" in str(values)


def test_a_finding_that_leaves_the_source_filter_is_withdrawn_from_openaev() -> None:
    from app.services import exposure_distribution_openaev as aev

    # The read now returns no finding (only Wiz is chosen and the Tenable one is out of it): what was pushed goes.
    plan = aev.plan_findings([], {}, {"tenable:CVE-2026-0001@host": "asset-1"}, complete=True)
    assert plan.withdraw == ["tenable:CVE-2026-0001@host"]
    # A cut read withdraws nothing.
    cut = aev.plan_findings([], {}, {"tenable:CVE-2026-0001@host": "asset-1"}, complete=False)
    assert cut.withdraw == []
