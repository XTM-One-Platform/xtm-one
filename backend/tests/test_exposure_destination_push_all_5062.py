# SPDX-License-Identifier: Apache-2.0

"""The CTEM destinations read every finding and report why each one stayed home (#5062)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import exposure_destinations as dest
from app.services import exposure_distribution as distribution
from app.services import exposure_distribution_opencrq as crq
from app.services import organization_context as oc
from app.services import organization_context_import as imp
from app.services import organization_context_opencti_outbound as cti

ON = {cti.PUSH_FINDINGS_FILTER: True}
NOW = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)


def _finding(asset: str, key: str, **extra: Any) -> dict[str, Any]:
    return {
        "asset_key": asset,
        "finding_key": key,
        "identity_keys": [],
        "state": "open",
        "kind": "vulnerability",
        "title": f"{key} on {asset}",
        "source_provider": "defender",
        **extra,
    }


def _opencti(findings: list[dict[str, Any]]) -> Any:
    profile = oc.parse_profile({"name": "Acme", "assets_exposure": [{"name": "web-01", "category": "host"}]})
    plan = cti.plan_opencti_outbound(profile, {}, {}, {}, ON)
    selected = cti.selected_asset_names(profile, ON)
    return cti.plan_opencti_findings(plan, findings, selected, {}, {}, ON)


def test_every_kind_but_a_secret_is_read_by_default() -> None:
    assert set(crq.DEFAULT_KINDS) == {"vulnerability", "code_flaw", "misconfiguration", "exposure"}
    assert "secret" not in crq.finding_filter({"finding_kinds": ["secret"]}).kinds
    assert not crq.finding_filter({}).stable_assets_only
    assert set(cti.finding_filter({}).kinds) == set(crq.DEFAULT_KINDS)
    for module in dest.KINDS:
        assert "secret" not in dest.KINDS[module] and "misconfiguration" in dest.KINDS[module]


def test_the_opencti_plan_counts_each_skip_with_its_reason() -> None:
    plan = _opencti(
        [
            _finding("web-01", "CVE-2026-0001"),
            _finding("acme/api", "js/sql-injection", kind="code_flaw", source_provider="github"),
            _finding("web-01", "TVM-123"),
            _finding("db-99", "CVE-2026-0002"),
            _finding("web-01", "CVE-2026-0003", state="fixed"),
        ]
    )
    # Slice 3: TVM-123 is a Note on web-01; the code flaw's repository is not a pushed System.
    assert [k for k, _, _ in plan.findings] == ["finding:web-01|CVE-2026-0001", "finding-note:web-01|tvm-123"]
    assert plan.findings_in_scope == 4
    assert plan.findings_skipped == {"asset_not_pushed": 2}
    stats = distribution.run_stats(
        SimpleNamespace(direction="outbound", source="opencti", section="assets", filters=ON), plan
    )
    assert stats is not None and stats.in_scope == 4 and stats.pushed == 2
    assert stats.skipped["asset_not_pushed"] == 2
    assert plan.summary()["findings_skipped"] == {"asset_not_pushed": 2}


def test_a_device_finding_on_a_weak_key_reaches_the_opencrq_asset_match() -> None:
    assets = {"a-host": [{"name": "LAPTOP-7", "category": "host", "hostname": "laptop-7", "source": "defender"}]}
    findings = [
        {
            "id": "f1",
            "source_provider": "defender",
            "asset_key": "LAPTOP-7",
            "finding_key": "CVE-2026-1001",
            "state": "open",
        },
        {"id": "f2", "source_provider": "github", "asset_key": "acme/api", "finding_key": "js/xss", "state": "open"},
    ]
    plan = crq.plan_evidence(findings, crq.asset_key_index(assets), {"a-host": ""}, {})
    assert [a for _, a, _ in plan.push] == ["a-host"]
    assert plan.skipped == {"asset_unresolved": 1}


def test_the_distribution_block_and_the_card_carry_in_scope_and_the_skips() -> None:
    plan = SimpleNamespace(
        evidence={
            "push": 2,
            "withdraw": 0,
            "skipped": {"no_cve": 3, "asset_not_pushed": 1},
            "in_scope": 6,
            "complete": True,
        },
        error="",
    )
    sync = SimpleNamespace(direction="outbound", source="opencrq", section="assets", filters={"findings": True})
    stats = distribution.run_stats(sync, plan)
    assert stats is not None and (stats.pushed, stats.in_scope) == (2, 6)
    block = distribution.distribution_block(stats, None, NOW)
    assert block["in_scope"] == 6 and block["skipped"] == {"asset_not_pushed": 1, "no_cve": 3}
    sync.last_result = {"distribution": block}
    sync.last_run_at = NOW
    view = distribution.destination_view(sync)
    assert view["in_scope"] == 6 and view["skipped"] == {"asset_not_pushed": 1, "no_cve": 3}


def test_an_older_run_without_the_new_fields_reads_as_not_counted() -> None:
    sync = SimpleNamespace(source="opencti", last_result={"distribution": {"pushed": 0}}, last_run_at=NOW, filters={})
    view = distribution.destination_view(sync)
    assert view["in_scope"] is None and view["skipped"] == {}


def test_a_finding_without_a_cve_goes_as_a_note_on_its_system() -> None:
    plan = _opencti([_finding("web-01", "TVM-123", kind="misconfiguration", severity="high")])
    ids: dict[str, str] = {}
    upserts, deletions, _ = cti.build_bundle_objects(plan, ids, {})
    assert deletions == [] and not [o for o in upserts if o["type"] == "vulnerability"]
    note = next(o for o in upserts if o["type"] == "note")
    assert note["id"] == cti.note_stix_id("web-01", "TVM-123") == ids["finding-note:web-01|tvm-123"]
    assert note["object_refs"] == [cti.system_stix_id("web-01")]
    assert note["labels"] == ["misconfiguration", "defender"] and "Severity: high" in note["content"]
    assert note["created_by_ref"] == cti.author_stix_id()
    assert note["external_references"][0]["external_id"] == "TVM-123"


def test_a_note_whose_finding_is_gone_is_withdrawn_even_with_its_system() -> None:
    key = "finding-note:web-01|tvm-123"
    note_id = cti.note_stix_id("web-01", "TVM-123")
    profile = oc.parse_profile({"name": "Acme", "assets_exposure": [{"name": "web-01", "category": "host"}]})
    current = {note_id: {"id": "internal-1", "standard_id": note_id}}
    plan = cti.plan_opencti_outbound(profile, {}, current, {key: note_id}, ON)
    plan = cti.plan_opencti_findings(plan, [], cti.selected_asset_names(profile, ON), current, {key: note_id}, ON)
    assert plan.findings_delete == [(key, note_id)]


def test_skip_counts_keep_positive_integers_only() -> None:
    assert distribution.skip_counts({"b": 2, "a": 1, "z": 0, "x": "3", "t": True}) == {"a": 1, "b": 2}
    assert distribution.skip_counts(None) == {}


class _Db:
    pass


@pytest.mark.asyncio
async def test_defender_findings_are_recorded_with_their_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import organization_context_microsoft as microsoft

    async def _integration(db: Any, user_id: str, provider: str) -> Any:
        assert provider == microsoft.DEFENDER
        return SimpleNamespace(id="9f0c0000-0000-4000-8000-000000000001")

    monkeypatch.setattr(microsoft, "_integration", _integration)
    got = await imp._findings_integration_id(_Db(), "defender", "u1")  # type: ignore[arg-type]
    assert got == "9f0c0000-0000-4000-8000-000000000001"
    assert await imp._findings_integration_id(_Db(), "gitlab", "u1") is None  # type: ignore[arg-type]
    assert await imp._findings_integration_id(_Db(), "defender", None) is None  # type: ignore[arg-type]
