# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ distributor of exposure findings (#4646): the pure plan, the filter and the run's guards."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import exposure_distribution_opencrq as ev

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
SA = "0193a8f2-0000-7000-8000-000000000001"
REPO_KEY = "github.com:repository:42"

ASSETS: dict[str, list[dict[str, Any]]] = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}],
    "a-host": [{"name": "web-01", "category": "host", "hostname": "web-01.acme.local", "source": "manual"}],
}


def finding(
    fid: str, *, asset_key: str = REPO_KEY, key: str = "CVE-2026-1001", provider: str = "dependabot", **extra: Any
) -> dict[str, Any]:
    return {
        "id": fid,
        "source_provider": provider,
        "asset_key": asset_key,
        "finding_key": key,
        "state": "open",
        "severity": "high",
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "source_link": "https://github.com/acme/api/security/dependabot/1",
        "identity_keys": [],
        **extra,
    }


def test_findings_are_off_by_default_and_the_filter_keeps_open_findings_of_any_asset() -> None:
    assert not ev.enabled({})
    assert ev.enabled({"findings": True}) and ev.enabled({"findings": ["true"]})
    flt = ev.finding_filter(
        {"finding_kinds": ["secret", "vulnerability"], "finding_min_cvss": "7", "finding_kev": "yes"}
    )
    assert flt.kinds == ("vulnerability",)  # a secret never leaves
    # #5062: no stable-key pre-filter; the asset match of plan_evidence decides and counts its skips.
    assert flt.states == ("open",) and not flt.stable_assets_only
    assert flt.min_cvss == 7.0 and flt.kev is True
    assert ev.finding_filter({}).kinds == ev.DEFAULT_KINDS


def test_a_finding_on_a_pushed_asset_is_one_evidence_keyed_on_source_and_id() -> None:
    plan = ev.plan_evidence([finding("f1"), finding("f1")], ev.asset_key_index(ASSETS), {"a-repo": SA}, {})
    assert [k for k, _, _ in plan.push] == ["ev:dependabot:f1"]
    _, asset_id, body = plan.push[0]
    assert asset_id == "a-repo"
    assert body == {
        "source": "dependabot",
        "externalId": "f1",
        "asset": {"supportingAssetId": SA},
        "cveId": "CVE-2026-1001",
        "status": "open",
        "observedAt": "2026-12-10T10:00:00+00:00",
        "severity": "high",
        "externalReference": "https://github.com/acme/api/security/dependabot/1",
    }


def test_an_asset_not_yet_answered_by_opencrq_is_named_by_its_xtm_one_id() -> None:
    plan = ev.plan_evidence([finding("f1")], ev.asset_key_index(ASSETS), {"a-repo": ""}, {})
    assert plan.push[0][2]["asset"] == {"sourceAssetId": "a-repo"}


def test_a_finding_whose_asset_is_not_pushed_or_unresolved_or_without_cve_stays_home() -> None:
    findings = [
        finding("f1", asset_key="web-01.acme.local"),  # asset filtered out of the push
        finding("f2", asset_key="unknown-host"),
        finding("f3", key="check:tenable-1234"),
    ]
    plan = ev.plan_evidence(findings, ev.asset_key_index(ASSETS), {"a-repo": SA}, {})
    assert plan.push == []
    assert plan.skipped == {"asset_not_pushed": 1, "asset_unresolved": 1, "no_cve": 1}


def test_a_key_two_assets_share_resolves_neither() -> None:
    assets = {"x": [{"hostname": "dup"}], "y": [{"hostname": "dup"}]}
    plan = ev.plan_evidence([finding("f1", asset_key="dup")], ev.asset_key_index(assets), {"x": "", "y": ""}, {})
    assert plan.push == [] and plan.skipped == {"asset_unresolved": 1}


def test_a_finding_fixed_or_out_of_the_filter_is_withdrawn_but_never_after_a_cut_read() -> None:
    previous = {"ev:dependabot:f1": "a-repo", "ev:dependabot:gone": "a-repo"}
    whole = ev.plan_evidence([finding("f1")], ev.asset_key_index(ASSETS), {"a-repo": SA}, previous)
    assert whole.withdraw == ["ev:dependabot:gone"]
    cut = ev.plan_evidence([finding("f1")], ev.asset_key_index(ASSETS), {"a-repo": SA}, previous, complete=False)
    assert cut.withdraw == []
    assert ev.withdraw_item("ev:dependabot:gone") == {"source": "dependabot", "externalId": "gone"}


def test_evidence_ids_live_apart_from_asset_ids() -> None:
    assets, evidence = ev.split_ids({"a-repo": SA, "ev:tenable:f9": "a-host"})
    assert assets == {"a-repo": SA} and evidence == {"ev:tenable:f9": "a-host"}
    assert ev.source_name("Microsoft Defender") == "microsoft_defender"


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[Any, Any]],
    *,
    previous: dict[str, str],
    findings: list[dict[str, Any]],
) -> tuple[Any, dict[str, str], list[tuple[str, Any]]]:
    calls: list[tuple[str, Any]] = []

    async def read(_db: Any, _org: Any, _filters: Any) -> tuple[list[dict[str, Any]], bool]:
        return findings, True

    async def used(*_a: Any, **_k: Any) -> None:
        return None

    async def trpc(procedure: str, _label: str, body: Any) -> tuple[Any, Any]:
        calls.append((procedure, body))
        return answers.pop(0) if answers else ({}, None)

    monkeypatch.setattr(ev, "read_findings", read)
    monkeypatch.setattr(ev, "_mark_used", used)
    plan, ids = await ev.run_evidence(
        None,  # type: ignore[arg-type]
        organization_id=ORG,
        filters={"findings": True},
        assets=ASSETS,
        pushed_assets={"a-repo": SA},
        previous=previous,
        trpc=trpc,
        serves=True,
        apply=True,
    )
    return plan, ids, calls


@pytest.mark.asyncio
async def test_run_pushes_then_withdraws_and_keeps_only_what_opencrq_took(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"items": [{"source": "dependabot", "externalId": "f1", "supportingAssetId": SA, "outcome": "created"}]}
    plan, ids, calls = await _run(
        monkeypatch,
        [(answer, None), ({"withdrawn": 1, "closed": 0}, None)],
        previous={"ev:dependabot:old": "a-repo"},
        findings=[finding("f1")],
    )
    assert [c[0] for c in calls] == [ev.EVIDENCE_PROCEDURE, ev.EVIDENCE_WITHDRAW_PROCEDURE]
    assert calls[0][1]["origin"] == "xtm_one"
    assert ids == {"ev:dependabot:f1": "a-repo"}
    assert plan.error == ""


@pytest.mark.asyncio
async def test_a_failed_push_withdraws_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    plan, ids, calls = await _run(
        monkeypatch,
        [(None, "429 Too Many Requests")],
        previous={"ev:dependabot:old": "a-repo"},
        findings=[finding("f1")],
    )
    assert [c[0] for c in calls] == [ev.EVIDENCE_PROCEDURE]
    assert ids == {"ev:dependabot:old": "a-repo"}
    assert "429" in plan.error


@pytest.mark.asyncio
async def test_an_opencrq_without_the_evidence_route_is_told_not_errored() -> None:
    async def trpc(*_a: Any) -> tuple[Any, Any]:
        raise AssertionError("no call")

    plan, ids = await ev.run_evidence(
        None,  # type: ignore[arg-type]
        organization_id=ORG,
        filters={"findings": True},
        assets=ASSETS,
        pushed_assets={},
        previous={"ev:x:1": "a"},
        trpc=trpc,
        serves=False,
        apply=True,
    )
    assert plan.error == ev.NEEDS_OPENCRQ_EVIDENCE
    assert ids == {"ev:x:1": "a"}
