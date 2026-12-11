# SPDX-License-Identifier: Apache-2.0

"""The shared layer of the exposure findings distributors (#4645, distribution S5 of #4639).

Each distributor (OpenCRQ evidence #4646, OpenCTI vulnerabilities #4648, OpenAEV #4647) rides an outbound
organization sync. This module reads, for any of them, what one run did with the findings and turns it into:

- the ``distribution`` block of the sync's ``last_result`` (pushed, withdrawn, rejected, error, the time of the
  last good push, and since #5062 the findings in scope and the skips per reason), the one record the health
  check, the admin view and the destination card read;
- the Prometheus series per destination (findings pushed, withdrawn, rejected, the run duration);
- the support state: a module that lacks the push answers :data:`NOT_SUPPORTED`, never an error.

A destination is wired by one entry of :data:`_READERS` (OpenCRQ, OpenCTI and OpenAEV since #4787): a module
without one has no distributor, and its syncs are not destinations. Pure but for the metric writes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.metrics import get_or_create_counter, get_or_create_histogram

#: The modules a finding can be pushed to, in the order of the Destinations tab.
DESTINATIONS: tuple[str, ...] = ("opencrq", "opencti", "openaev")
#: The state of a destination whose module answers it has no push for findings yet (#4639, Sam 10 Dec 2026).
NOT_SUPPORTED = "Module does not support this push yet"

FINDINGS_PUSHED = get_or_create_counter(
    "xtmone_distribution_findings_pushed_total",
    "Exposure findings XTM One pushed to a destination module, per destination (per process).",
    ["destination"],
)
FINDINGS_WITHDRAWN = get_or_create_counter(
    "xtmone_distribution_findings_withdrawn_total",
    "Exposure findings XTM One withdrew from a destination module (fixed, purged, out of the filters).",
    ["destination"],
)
FINDINGS_REJECTED = get_or_create_counter(
    "xtmone_distribution_findings_rejected_total",
    "Exposure findings a destination module did not take (a failed batch counts each finding of it).",
    ["destination"],
)
RUN_SECONDS = get_or_create_histogram(
    "xtmone_distribution_run_seconds",
    "Seconds one distribution run took (the outbound sync carrying the findings), per destination and outcome.",
    ["destination", "outcome"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800),
)


@dataclass(frozen=True)
class RunStats:
    """What one run did with the findings of one destination."""

    destination: str
    pushed: int = 0
    withdrawn: int = 0
    rejected: int = 0
    error: str = ""
    supported: bool = True
    #: The findings the filters matched on the run, already in the destination or not (#4944): with
    #: ``pushed`` 0 it tells "nothing new" (matched > 0) from "nothing found" (matched 0). None: not counted.
    matched: int | None = None
    #: The read stopped at its cap, so the run withdrew nothing (#4944).
    partial: bool = False
    #: The findings the card's filters selected before the destination's own rules (#5062). None: not counted.
    in_scope: int | None = None
    #: Why a finding in scope stayed home, per reason (#5062): ``asset_not_pushed``, ``no_cve``... A run
    #: that pushed 0 says why from these.
    skipped: Mapping[str, int] = field(default_factory=dict)

    @property
    def outcome(self) -> str:
        if not self.supported:
            return "not_supported"
        return "error" if self.error else "ok"


def _opencrq_stats(plan: Any, filters: Mapping[str, Any]) -> RunStats | None:
    from app.services import exposure_distribution_opencrq as crq

    if not crq.enabled(filters):
        return None
    evidence = plan.evidence if isinstance(getattr(plan, "evidence", None), Mapping) else {}
    error = str(evidence.get("error") or getattr(plan, "error", "") or "")
    if crq.NEEDS_OPENCRQ_EVIDENCE in error:
        return RunStats("opencrq", supported=False)
    planned = int(evidence.get("push") or 0)
    in_scope = evidence.get("in_scope")
    return RunStats(
        "opencrq",
        pushed=0 if error else planned,
        withdrawn=0 if error else int(evidence.get("withdraw") or 0),
        rejected=planned if error else 0,
        error=error[:500],
        in_scope=int(in_scope) if isinstance(in_scope, int) else None,
        skipped=skip_counts(evidence.get("skipped")),
        partial=evidence.get("complete") is False,
    )


def _opencti_stats(plan: Any, filters: Mapping[str, Any]) -> RunStats | None:
    from app.services import organization_context_opencti_outbound as octi

    if not octi.pushes_findings(filters):
        return None
    error = str(getattr(plan, "error", "") or "")
    if octi.NOT_SUPPORTED in error:
        return RunStats("opencti", supported=False)
    planned = len(getattr(plan, "findings", []) or [])
    return RunStats(
        "opencti",
        pushed=0 if error else planned,
        withdrawn=0 if error else len(getattr(plan, "findings_delete", []) or []),
        rejected=planned if error else 0,
        error=error[:500],
        matched=None if error else int(getattr(plan, "findings_matched", 0) or 0),
        partial=bool(getattr(plan, "findings_partial", False)),
        in_scope=None if error else int(getattr(plan, "findings_in_scope", 0) or 0),
        skipped=skip_counts(getattr(plan, "findings_skipped", None)),
    )


def _openaev_stats(plan: Any, filters: Mapping[str, Any]) -> RunStats | None:
    """The OpenAEV run (#4647): its ``evidence`` is the finding plan's summary (``aevf:`` outbound ids)."""
    from app.services import exposure_distribution_openaev as aev

    if not aev.enabled(filters):
        return None
    evidence = plan.evidence if isinstance(getattr(plan, "evidence", None), Mapping) else {}
    if str(evidence.get("state") or "") == aev.NOT_SUPPORTED:
        return RunStats("openaev", supported=False)
    error = str(evidence.get("error") or getattr(plan, "error", "") or "")
    planned = int(evidence.get("push") or 0)
    skipped = evidence.get("skipped") if isinstance(evidence.get("skipped"), Mapping) else {}
    refused = min(int(skipped.get("rejected") or 0), planned)
    in_scope = evidence.get("in_scope")
    return RunStats(
        "openaev",
        pushed=0 if error else planned - refused,
        withdrawn=0 if error else int(evidence.get("withdraw") or 0),
        rejected=planned if error else refused,
        error=error[:500],
        skipped={k: v for k, v in skip_counts(skipped).items() if k != "rejected"},
        in_scope=int(in_scope) if isinstance(in_scope, int) else None,
        partial=evidence.get("complete") is False,
    )


def skip_counts(raw: Any) -> dict[str, int]:
    """``{reason: count}`` of a plan's skips, the positive integer counts only, sorted by reason (pure)."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for reason, count in raw.items():
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            continue
        out[str(reason)[:60]] = count
    return dict(sorted(out.items()))


def _opencrq_on(filters: Mapping[str, Any]) -> bool:
    from app.services import exposure_distribution_opencrq as crq

    return crq.enabled(filters)


def _opencti_on(filters: Mapping[str, Any]) -> bool:
    from app.services import organization_context_opencti_outbound as octi

    return octi.pushes_findings(filters)


def _openaev_on(filters: Mapping[str, Any]) -> bool:
    from app.services import exposure_distribution_openaev as aev

    return aev.enabled(filters)


StatsReader = Callable[[Any, Mapping[str, Any]], RunStats | None]

#: ``(sync source, sync section) -> (switched on?, reader of one run)``; a module without a merged
#: distributor has no entry, so none of its syncs is a destination.
#: #5082: the findings push is its own sync (section ``findings``); an inventory (``assets``) sync is never one.
_READERS: dict[tuple[str, str], tuple[Callable[[Mapping[str, Any]], bool], StatsReader]] = {
    ("opencrq", "findings"): (_opencrq_on, _opencrq_stats),
    ("opencti", "findings"): (_opencti_on, _opencti_stats),
    ("openaev", "findings"): (_openaev_on, _openaev_stats),
}


def _reader(sync: Any) -> tuple[Callable[[Mapping[str, Any]], bool], StatsReader] | None:
    if str(getattr(sync, "direction", "")) != "outbound":
        return None
    return _READERS.get((str(getattr(sync, "source", "")), str(getattr(sync, "section", ""))))


def is_destination(sync: Any) -> bool:
    """Whether *sync* is an outbound sync that carries findings (its distributor wired and switched on)."""
    reader = _reader(sync)
    return reader is not None and reader[0](dict(getattr(sync, "filters", None) or {}))


def run_stats(sync: Any, plan: Any) -> RunStats | None:
    """What the run of *sync* that produced *plan* did with its findings; ``None`` when it carries none."""
    reader = _reader(sync)
    if reader is None:
        return None
    return reader[1](plan, dict(getattr(sync, "filters", None) or {}))


# --------------------------------------------------------------------------- purge by source

#: The sync filter key of the purge by source: the providers whose findings never leave for this destination.
#: A provider added here makes the next run withdraw what it pushed for that source, as any finding that leaves
#: the filters is withdrawn (the closure rule of every distributor).
EXCLUDED_PROVIDERS_FILTER = "finding_excluded_providers"


def excluded_providers(filters: Mapping[str, Any] | None) -> frozenset[str]:
    raw = (filters or {}).get(EXCLUDED_PROVIDERS_FILTER)
    items = raw if isinstance(raw, list) else ([raw] if raw else [])
    return frozenset(str(p).strip().lower() for p in items if str(p).strip())


def keep_finding(finding: Mapping[str, Any], filters: Mapping[str, Any] | None) -> bool:
    """Whether a finding read for a distributor stays in its run (its source is not purged from it)."""
    excluded = excluded_providers(filters)
    return not excluded or str(finding.get("source_provider") or "").strip().lower() not in excluded


# --------------------------------------------------------------------------- gate filter (#5062)

#: The sync filter key of the gate filter (Sam, 11 Dec 2026): on, only the findings whose signal passed the
#: scope gate and joined a case leave; off (the default), every finding the other filters select leaves.
CASES_ONLY_FILTER = "finding_cases_only"
#: The skip reason of a finding the gate filter keeps home.
NOT_A_CASE = "not_a_case"


def cases_only(filters: Mapping[str, Any] | None) -> bool:
    return (filters or {}).get(CASES_ONLY_FILTER) is True


async def gate_filter(
    db: Any, organization_id: Any, findings: list[dict[str, Any]], filters: Mapping[str, Any] | None
) -> tuple[list[dict[str, Any]], int]:
    """``(kept, excluded)``: with the gate filter on, the findings backed by a case; else *findings* whole.

    An excluded finding is counted under :data:`NOT_A_CASE` by the caller, never dropped silently; it leaves
    the run, so what this sync pushed for it is withdrawn, as for any finding out of the filters.
    """
    if not cases_only(filters) or not findings or organization_id is None:
        return findings, 0
    from app.services.exposure_findings import case_backed

    backed = await case_backed(db, organization_id, findings)
    kept = [f for f in findings if str(f.get("id") or "") in backed]
    return kept, len(findings) - len(kept)


def with_purged(filters: Mapping[str, Any] | None, provider: str) -> dict[str, Any]:
    """*filters* with *provider* purged; the purge stays until the source is restored."""
    out = dict(filters or {})
    out[EXCLUDED_PROVIDERS_FILTER] = sorted(excluded_providers(out) | {provider.strip().lower()})
    return out


def with_restored(filters: Mapping[str, Any] | None, provider: str) -> dict[str, Any]:
    out = dict(filters or {})
    left = sorted(excluded_providers(out) - {provider.strip().lower()})
    if left:
        out[EXCLUDED_PROVIDERS_FILTER] = left
    else:
        out.pop(EXCLUDED_PROVIDERS_FILTER, None)
    return out


def distribution_block(stats: RunStats, previous: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """The ``last_result["distribution"]`` block of a run: its counts and the time of the last good push."""
    previous = previous if isinstance(previous, Mapping) else {}
    good = stats.supported and not stats.error
    return {
        "destination": stats.destination,
        "supported": stats.supported,
        "state": "not_supported" if not stats.supported else ("error" if stats.error else "ok"),
        "pushed": stats.pushed,
        "withdrawn": stats.withdrawn,
        "rejected": stats.rejected,
        "matched": stats.matched,
        "partial": stats.partial,
        "in_scope": stats.in_scope,
        "skipped": dict(stats.skipped),
        "error": stats.error,
        "last_success_at": now.isoformat() if good else previous.get("last_success_at"),
    }


def observe(stats: RunStats, seconds: float) -> None:
    """The Prometheus series of one run (per process, see ``app.core.metrics``)."""
    if stats.pushed:
        FINDINGS_PUSHED.labels(destination=stats.destination).inc(stats.pushed)
    if stats.withdrawn:
        FINDINGS_WITHDRAWN.labels(destination=stats.destination).inc(stats.withdrawn)
    if stats.rejected:
        FINDINGS_REJECTED.labels(destination=stats.destination).inc(stats.rejected)
    RUN_SECONDS.labels(destination=stats.destination, outcome=stats.outcome).observe(max(seconds, 0.0))


def destination_view(sync: Any) -> dict[str, Any]:
    """One destination as the admin view and the health check read it, from the sync's last run."""
    last = getattr(sync, "last_result", None)
    block = last.get("distribution") if isinstance(last, Mapping) else None
    block = block if isinstance(block, Mapping) else {}
    last_run = getattr(sync, "last_run_at", None)
    return {
        "sync_id": str(getattr(sync, "id", "")),
        "destination": str(getattr(sync, "source", "")),
        "enabled": bool(getattr(sync, "enabled", True)) and not getattr(sync, "paused_reason", ""),
        "paused_reason": str(getattr(sync, "paused_reason", "") or ""),
        "state": str(block.get("state") or ("never_run" if last_run is None else "ok")),
        "status_text": NOT_SUPPORTED if block.get("state") == "not_supported" else "",
        "pushed": int(block.get("pushed") or 0),
        "withdrawn": int(block.get("withdrawn") or 0),
        "rejected": int(block.get("rejected") or 0),
        "matched": int(block["matched"]) if isinstance(block.get("matched"), int) else None,
        "partial": bool(block.get("partial")),
        "in_scope": int(block["in_scope"]) if isinstance(block.get("in_scope"), int) else None,
        "skipped": skip_counts(block.get("skipped")),
        "error": str(block.get("error") or ""),
        "last_run_at": last_run.isoformat() if last_run else None,
        "last_success_at": block.get("last_success_at"),
        "purged_providers": sorted(excluded_providers(getattr(sync, "filters", None))),
    }
