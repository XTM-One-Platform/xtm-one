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


def _pager(findings: list[dict[str, Any]], waiting: int = 0, *, size: int = 500) -> Any:
    """A FindingPager over *findings*, *size* at a time; *waiting* > 0 cuts it after the first page (#5592)."""
    from datetime import UTC, datetime

    from app.services.exposure_distribution import FindingPager

    seen = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    # A keyset cursor ``(last_seen_at, offset)``: the offset stands in for the row id.
    async def fetch(cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        at = cursor[1] if cursor else 0
        nxt = (seen, at + size) if at + size < len(findings) or waiting else None
        return findings[at : at + size], nxt

    async def count_left(_cursor: Any) -> int:
        return waiting

    return FindingPager(fetch, count_left, budget_seconds=0 if waiting else 3600)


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
    waiting: int = 0,
) -> tuple[Any, dict[str, str], list[tuple[str, Any]]]:
    calls: list[tuple[str, Any]] = []

    def read(_db: Any, _org: Any, _filters: Any, **_k: Any) -> Any:
        return _pager(findings, waiting)

    async def used(*_a: Any, **_k: Any) -> None:
        return None

    async def trpc(procedure: str, _label: str, body: Any) -> tuple[Any, Any]:
        calls.append((procedure, body))
        return answers.pop(0) if answers else ({}, None)

    monkeypatch.setattr(ev, "finding_pages", read)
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
async def test_a_run_above_the_old_50k_cap_pushes_every_finding_and_withdraws_a_fixed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5533: the read has no page cap, so 50,001 findings all go and the one gone from the read is withdrawn."""
    findings = [finding(f"f{i}") for i in range(50_001)]
    plan, _ids, calls = await _run(
        monkeypatch, [], previous={"ev:dependabot:fixed": "a-repo"}, findings=findings
    )
    assert plan.summary()["push"] == 50_001 and plan.complete and plan.waiting == 0
    # #5592: the run holds a sample of what it pushed, never the 50,001 findings.
    assert len(plan.push) <= 20
    assert plan.withdraw == ["ev:dependabot:fixed"]
    assert calls[-1] == (
        ev.EVIDENCE_WITHDRAW_PROCEDURE,
        {"origin": "xtm_one", "findings": [{"source": "dependabot", "externalId": "fixed"}]},
    )
    assert plan.summary()["waiting"] == 0


@pytest.mark.asyncio
async def test_a_read_cut_by_its_time_budget_withdraws_nothing_and_counts_what_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, ids, calls = await _run(
        monkeypatch, [], previous={"ev:dependabot:fixed": "a-repo"}, findings=[finding("f1")], waiting=12_400
    )
    assert not plan.complete and plan.withdraw == [] and plan.summary()["waiting"] == 12_400
    assert [c[0] for c in calls] == [ev.EVIDENCE_PROCEDURE]
    assert "ev:dependabot:fixed" in ids


@pytest.mark.asyncio
async def test_read_findings_pages_to_the_end_with_no_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import exposure_findings as ef

    pages = 150  # past the former MAX_PAGES of 100
    served: list[int] = []

    async def list_findings(_db: Any, _org: Any, _flt: Any, *, limit: int, cursor: Any, with_total: bool) -> Any:
        n = 0 if cursor is None else int(cursor)
        served.append(n)
        return {"findings": [finding(f"p{n}")], "next_cursor": str(n + 1) if n + 1 < pages else None}

    monkeypatch.setattr(ef, "list_findings", list_findings)
    monkeypatch.setattr(ef, "parse_cursor", lambda raw: raw)
    rows, waiting = await ev.read_findings(None, ORG, {"findings": True})  # type: ignore[arg-type]
    assert len(rows) == pages and waiting == 0

    async def count_after(_db: Any, _org: Any, _flt: Any, cursor: Any) -> int:
        return pages - int(cursor)

    monkeypatch.setattr(ef, "count_after", count_after)
    rows, waiting = await ev.read_findings(None, ORG, {"findings": True}, budget_seconds=0)  # type: ignore[arg-type]
    assert len(rows) == 1 and waiting == pages - 1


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
