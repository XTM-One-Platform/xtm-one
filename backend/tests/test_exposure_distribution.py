# SPDX-License-Identifier: Apache-2.0

"""The shared distribution layer (#4645, S5 of #4639): run stats, health record, purge by source."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.services import exposure_distribution as dist
from app.services.inventory.outbound import OutboundPlan
from app.services.inventory.outbound_opencti import \
    NOT_SUPPORTED as OPENCTI_NOT_SUPPORTED


def _stats(sync: Any, plan: Any) -> dist.RunStats:
    stats = dist.run_stats(sync, plan)
    assert stats is not None
    return stats


NOW = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)


def _sync(source: str = "opencti", filters: dict[str, Any] | None = None, **kw: Any) -> Any:
    return SimpleNamespace(
        id="s1",
        source=source,
        section="findings",
        direction="outbound",
        filters=filters or {},
        enabled=True,
        paused_reason="",
        last_result=None,
        last_run_at=None,
        frequency="daily",
        **kw,
    )


def test_a_sync_is_a_destination_only_when_its_distributor_is_switched_on() -> None:
    assert dist.is_destination(_sync("opencti", {"push_findings": True}))
    assert not dist.is_destination(_sync("opencti", {}))
    assert dist.is_destination(_sync("opencrq", {"findings": "true"}))
    assert dist.is_destination(_sync("openaev", {"findings": True}))  # #4787: the OpenAEV reader is wired
    assert not dist.is_destination(_sync("openaev", {}))
    groups = _sync("openaev", {"findings": True})
    groups.section = "asset_groups"
    assert not dist.is_destination(groups)
    inbound = _sync("opencti", {"push_findings": True})
    inbound.direction = "inbound"
    assert not dist.is_destination(inbound)


def test_opencti_run_counts_pushed_and_withdrawn() -> None:
    plan = OutboundPlan(platform="opencti")
    plan.findings = [("k1", "s", {}), ("k2", "s", {})]
    plan.findings_delete = [("k3", "id3")]
    stats = _stats(_sync("opencti", {"push_findings": True}), plan)
    assert (stats.pushed, stats.withdrawn, stats.rejected, stats.outcome) == (2, 1, 0, "ok")


def test_a_failed_run_rejects_what_it_planned() -> None:
    plan = OutboundPlan(platform="opencti", error="OpenCTI: boom")
    plan.findings = [("k1", "s", {})]
    stats = _stats(_sync("opencti", {"push_findings": True}), plan)
    assert (stats.pushed, stats.rejected, stats.outcome) == (0, 1, "error")


def test_a_module_without_the_push_is_not_supported_never_an_error() -> None:
    plan = OutboundPlan(platform="opencti", error=f"OpenCTI: {OPENCTI_NOT_SUPPORTED}")
    stats = _stats(_sync("opencti", {"push_findings": True}), plan)
    assert stats.outcome == "not_supported"
    block = dist.distribution_block(stats, None, NOW)
    assert block["state"] == "not_supported" and block["error"] == ""
    sync = _sync("opencti", {"push_findings": True})
    sync.last_result = {"distribution": block}
    sync.last_run_at = NOW
    assert dist.destination_view(sync)["status_text"] == dist.NOT_SUPPORTED


def test_an_opencrq_without_evidence_is_not_supported_and_counts_its_evidence_otherwise() -> None:
    from app.services.exposure_distribution_opencrq import \
        NEEDS_OPENCRQ_EVIDENCE

    old = OutboundPlan(evidence={"push": 0, "withdraw": 0, "error": NEEDS_OPENCRQ_EVIDENCE})
    assert _stats(_sync("opencrq", {"findings": True}), old).outcome == "not_supported"
    good = OutboundPlan(evidence={"push": 5, "withdraw": 2, "error": ""})
    stats = _stats(_sync("opencrq", {"findings": True}), good)
    assert (stats.pushed, stats.withdrawn, stats.outcome) == (5, 2, "ok")


def test_openaev_run_counts_its_finding_plan_and_its_rejections() -> None:
    """#4787: the OpenAEV destination reads the finding plan summary (the ``aevf:`` outbound ids)."""
    plan = OutboundPlan(
        platform="openaev",
        evidence={"state": "ready", "push": 6, "withdraw": 2, "skipped": {"rejected": 1}, "error": ""},
    )
    stats = _stats(_sync("openaev", {"findings": True}), plan)
    assert (stats.destination, stats.pushed, stats.withdrawn, stats.rejected, stats.outcome) == (
        "openaev",
        5,
        2,
        1,
        "ok",
    )
    assert dist.run_stats(_sync("openaev", {}), plan) is None


def test_an_openaev_without_the_ingest_routes_is_not_supported_never_an_error() -> None:
    from app.services.exposure_distribution_openaev import \
        NOT_SUPPORTED as OPENAEV_NOT_SUPPORTED

    plan = OutboundPlan(platform="openaev", evidence={"state": OPENAEV_NOT_SUPPORTED, "push": 0, "withdraw": 0})
    stats = _stats(_sync("openaev", {"findings": True}), plan)
    assert stats.outcome == "not_supported" and stats.error == ""
    failed = OutboundPlan(platform="openaev", evidence={"state": "ready", "push": 3, "error": "OpenAEV: HTTP 500"})
    stats = _stats(_sync("openaev", {"findings": True}), failed)
    assert (stats.pushed, stats.rejected, stats.outcome) == (0, 3, "error")


def test_the_last_good_push_survives_a_failed_run() -> None:
    ok = dist.distribution_block(dist.RunStats("opencti", pushed=3), None, NOW)
    assert ok["last_success_at"] == NOW.isoformat()
    later = datetime(2026, 12, 11, tzinfo=UTC)
    failed = dist.distribution_block(dist.RunStats("opencti", error="x"), ok, later)
    assert failed["last_success_at"] == NOW.isoformat() and failed["state"] == "error"


def test_the_block_keeps_a_bounded_run_history_for_the_card() -> None:
    block: dict[str, Any] | None = None
    for i in range(dist.HISTORY_RUNS + 3):
        at = datetime(2026, 12, 1 + i, tzinfo=UTC)
        stats = dist.RunStats("opencti", pushed=i, error="x" if i % 2 else "")
        block = dist.distribution_block(stats, block, at)
    assert block is not None
    history = block["history"]
    assert len(history) == dist.HISTORY_RUNS
    assert history[-1]["pushed"] == dist.HISTORY_RUNS + 2 and history[-1]["failed"] is False
    assert history[0]["at"] == datetime(2026, 12, 4, tzinfo=UTC).isoformat()
    sync = _sync()
    sync.last_result, sync.last_run_at = {"distribution": block}, NOW
    assert dist.destination_view(sync)["history"] == history
    assert dist.destination_view(_sync())["history"] == []


def test_purge_by_source_keeps_the_other_sources_and_restores() -> None:
    filters = dist.with_purged({"push_findings": True}, "Tenable")
    assert filters["finding_excluded_providers"] == ["tenable"]
    assert not dist.keep_finding({"source_provider": "tenable"}, filters)
    assert dist.keep_finding({"source_provider": "defender"}, filters)
    restored = dist.with_restored(filters, "tenable")
    assert "finding_excluded_providers" not in restored and restored["push_findings"] is True


def test_observe_writes_the_series_per_destination() -> None:
    before = dist.FINDINGS_PUSHED.labels(destination="opencti")._value.get()
    dist.observe(dist.RunStats("opencti", pushed=4, withdrawn=1), 1.5)
    assert dist.FINDINGS_PUSHED.labels(destination="opencti")._value.get() == before + 4


def test_the_health_evidence_names_the_cause_of_a_failing_destination() -> None:
    """UX round 1 B2 on #4740: a failing row says why (error, paused, rejected, lagging), never a bare "ok"."""
    from app.services.health.platform_checks import distribution_cause

    base = {"state": "ok", "paused_reason": "", "rejected": 0}
    assert distribution_cause({**base, "state": "error"}, lagging=True) == "error"
    assert (
        distribution_cause({**base, "paused_reason": "Paused after 5 failed runs", "rejected": 2}, lagging=False)
        == "paused"
    )
    assert distribution_cause({**base, "rejected": 3}, lagging=False) == "rejected"
    assert distribution_cause(base, lagging=True) == "lagging"
    assert distribution_cause(base, lagging=False) == "ok"
    assert distribution_cause({**base, "state": "never_run"}, lagging=False) == "never_run"
    assert distribution_cause({**base, "state": "not_supported"}, lagging=True) == "not_supported"


def test_a_destination_with_no_good_push_yet_lags_from_its_last_run() -> None:
    """Review on #4740: no false warning before the lag limit when the run record has no good push yet."""
    from datetime import timedelta

    from app.services.health.platform_checks import distribution_lagging

    view = {"state": "ok", "last_success_at": None, "last_run_at": (NOW - timedelta(hours=1)).isoformat()}
    assert distribution_lagging(view, "daily", NOW) is False
    assert distribution_lagging(view, "weekly", NOW) is False
    stale = {**view, "last_run_at": (NOW - timedelta(days=3)).isoformat()}
    assert distribution_lagging(stale, "daily", NOW) is True
    good = {**stale, "last_success_at": (NOW - timedelta(hours=2)).isoformat()}
    assert distribution_lagging(good, "daily", NOW) is False
    assert distribution_lagging({**good, "last_success_at": (NOW - timedelta(hours=4)).isoformat()}, "hourly", NOW)
    assert distribution_lagging({**view, "state": "never_run", "last_run_at": None}, "daily", NOW) is False
    assert distribution_lagging({**view, "last_run_at": None}, "daily", NOW) is False
