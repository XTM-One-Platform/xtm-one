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

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.metrics import get_or_create_counter, get_or_create_histogram

logger = logging.getLogger(__name__)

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
    #: The read stopped at its time budget, so the run withdrew nothing (#5533; the cap of #4944 is gone).
    partial: bool = False
    #: #5533: the findings a cut read left for the next run (0 when the read was whole).
    waiting: int = 0
    #: The findings the card's filters selected before the destination's own rules (#5062). None: not counted.
    in_scope: int | None = None
    #: Why a finding in scope stayed home, per reason (#5062): ``asset_not_pushed``, ``no_cve``... A run
    #: that pushed 0 says why from these.
    skipped: Mapping[str, int] = field(default_factory=dict)
    #: OpenCTI (#5270): why the run failed (timeout, overload, auth, connection, other; "" when it did not), the
    #: bundles it sent and lost, the errors of the lost ones (``{bundle, error, at}``), and the volume it sent.
    error_kind: str = ""
    bundles_total: int | None = None
    bundles_failed: int | None = None
    bundle_errors: tuple[Mapping[str, str], ...] = ()
    volume: Mapping[str, Any] = field(default_factory=dict)
    #: #5592: where a read cut by its time budget stopped (``"<last_seen_at>|<id>"``); the next run resumes there.
    resume_cursor: str = ""
    #: OpenCTI (#7292): its deletions (sent, confirmed gone, refused, kept as someone else's), and where the
    #: clean-up of the findings closed before stands ({} when this run did not touch it).
    deletions: Mapping[str, int] = field(default_factory=dict)
    orphans: Mapping[str, Any] = field(default_factory=dict)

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
    kind = str(evidence.get("error_kind") or "")
    taken = evidence.get("taken")
    if error and kind == "connection":
        # #6357: the connection dropped; OpenCRQ refused nothing. What it took counts as pushed, the rest waits
        # for the run that resumes at the failed page (the transient retry, within the hour).
        pushed, rejected = (taken if isinstance(taken, int) and not isinstance(taken, bool) else 0), 0
    else:
        pushed, rejected = (0, planned) if error else (planned, 0)
    return RunStats(
        "opencrq",
        pushed=pushed,
        withdrawn=0 if error else int(evidence.get("withdraw") or 0),
        rejected=rejected,
        error=error[:500],
        error_kind=kind,
        in_scope=int(in_scope) if isinstance(in_scope, int) else None,
        skipped=skip_counts(evidence.get("skipped")),
        partial=evidence.get("complete") is False,
        waiting=_waiting(evidence.get("waiting")),
        resume_cursor=str(evidence.get("cursor") or ""),
    )


def _waiting(raw: Any) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def _opencti_stats(plan: Any, filters: Mapping[str, Any]) -> RunStats | None:
    from app.services.inventory import outbound_opencti as octi

    if not octi.pushes_findings(filters):
        return None
    error = str(getattr(plan, "error", "") or "")
    if octi.NOT_SUPPORTED in error:
        return RunStats("opencti", supported=False)
    # #5592: a paged run keeps a sample of its findings and counts them all in ``findings_planned``.
    planned = int(getattr(plan, "findings_planned", 0) or 0) or len(getattr(plan, "findings", []) or [])
    # #7292: a withdrawal is counted by the run that first sends it, not by the ones that send it again.
    resent = int(getattr(plan, "findings_delete_resent", 0) or 0)
    withdrawals = len(getattr(plan, "findings_delete", []) or []) - resent
    total = int(getattr(plan, "bundles_total", 0) or 0)
    if error and not total:
        # #5270: failed before any bundle (read, registration, work): nothing of the plan reached OpenCTI.
        failed, delete_failed = planned, withdrawals
    else:
        # A failed bundle loses only its own findings (#5270): the others count as pushed.
        failed = int(getattr(plan, "findings_failed", 0) or 0)
        delete_failed = int(getattr(plan, "findings_delete_failed", 0) or 0)
    kind = str(getattr(plan, "error_kind", "") or "") or ("other" if error else "")
    return RunStats(
        "opencti",
        pushed=max(planned - failed, 0),
        withdrawn=max(withdrawals - delete_failed, 0),
        rejected=failed,
        error=error[:500],
        error_kind=kind,
        bundles_total=total if total or error else None,
        bundles_failed=int(getattr(plan, "bundles_failed", 0) or 0) if total else None,
        bundle_errors=tuple(dict(e) for e in getattr(plan, "bundle_errors", []) or []),
        volume={
            "objects": int(getattr(plan, "push_objects", 0) or 0),
            "bytes": int(getattr(plan, "push_bytes", 0) or 0),
            **dict(getattr(plan, "push_volume", None) or {}),
        },
        matched=None if error else int(getattr(plan, "findings_matched", 0) or 0),
        partial=bool(getattr(plan, "findings_partial", False)),
        waiting=_waiting(getattr(plan, "findings_waiting", 0)),
        in_scope=None if error else int(getattr(plan, "findings_in_scope", 0) or 0),
        skipped=skip_counts(getattr(plan, "findings_skipped", None)),
        resume_cursor=str(getattr(plan, "findings_cursor", "") or ""),
        deletions=plan.deletions() if hasattr(plan, "deletions") else {},
        orphans=dict(getattr(plan, "orphans", None) or {}),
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
        waiting=_waiting(evidence.get("waiting")),
        resume_cursor=str(evidence.get("cursor") or ""),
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
    from app.services.inventory import outbound_opencti as octi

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


# --------------------------------------------------------------------------- asset scope (#5136, #5062)

#: The sync filter key of the asset scope (Sam, 12 Dec 2026), three nested levels, each a subset of the one above:
#: ``all`` every finding the other filters select, with or without an inventory asset; ``inventory`` (the default)
#: the findings that sit on an inventory asset, case or not; ``cases`` those of them whose signal joined a case.
SCOPE_FILTER = "finding_scope"
SCOPE_ALL, SCOPE_INVENTORY, SCOPE_CASES = "all", "inventory", "cases"
SCOPES: tuple[str, ...] = (SCOPE_ALL, SCOPE_INVENTORY, SCOPE_CASES)
#: The skip reasons of a finding the scope keeps home.
NOT_ON_INVENTORY = "not_on_inventory"
NOT_A_CASE = "not_a_case"


def finding_scope(filters: Mapping[str, Any] | None) -> str:
    """The asset scope a sync's filters name (pure): :data:`SCOPE_INVENTORY` when none is saved."""
    f = filters or {}
    raw = str(f.get(SCOPE_FILTER) or "").strip().lower()
    return raw if raw in SCOPES else SCOPE_INVENTORY


def cases_only(filters: Mapping[str, Any] | None) -> bool:
    return finding_scope(filters) == SCOPE_CASES


def on_inventory(finding: Mapping[str, Any], index: Mapping[str, str]) -> bool:
    """Whether *finding* sits on an inventory asset: its asset key or an identity key names one (pure)."""
    from app.services.exposure_distribution_opencrq import match_asset

    _asset, reason = match_asset(finding, index)
    return reason != "asset_unresolved"


async def gate_filter(
    db: Any,
    organization_id: Any,
    findings: list[dict[str, Any]],
    filters: Mapping[str, Any] | None,
    *,
    assets: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """``(kept, skipped)``: the findings the sync's asset scope keeps, and the others counted by reason.

    ``all`` keeps *findings* whole; ``inventory`` keeps those on an asset of *assets* (the XTM One inventory,
    ``{asset id: rows}``), the rest counted :data:`NOT_ON_INVENTORY`; ``cases`` then keeps those whose signal
    joined a case, the rest counted :data:`NOT_A_CASE`. An excluded finding leaves the run, so what this sync
    pushed for it is withdrawn, as for any finding out of the filters. Without *assets* the inventory step is
    skipped (a caller that holds no inventory).
    """
    scope = finding_scope(filters)
    skipped: dict[str, int] = {}
    if scope == SCOPE_ALL or not findings:
        return findings, skipped
    kept = findings
    if assets is not None:
        from app.services.exposure_distribution_opencrq import asset_key_index

        index = asset_key_index(assets)
        kept = [f for f in findings if on_inventory(f, index)]
        if len(kept) < len(findings):
            skipped[NOT_ON_INVENTORY] = len(findings) - len(kept)
    if scope == SCOPE_CASES and kept and organization_id is not None:
        from app.services.exposure_findings import case_backed

        backed = await case_backed(db, organization_id, kept)
        cased = [f for f in kept if str(f.get("id") or "") in backed]
        if len(cased) < len(kept):
            skipped[NOT_A_CASE] = len(kept) - len(cased)
        kept = cased
    return kept, skipped


#: The filters :func:`explain_zero` removes one after another, in the order the card names them.
ZERO_STEPS: tuple[str, ...] = ("provider", "kind", "severity", "kev", "cvss", "epss")


async def explain_zero(db: Any, organization_id: Any, filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """Why a run found nothing in scope (#5136): the open findings of the layer, then what each filter removed.

    ``{"layer_open": N, "removed_by": {step: M}, "biggest": step}``: the open findings of the organization, then
    the count each filter of :data:`ZERO_STEPS` took away, applied in that order; ``biggest`` names the step that
    removed the most (``""`` when the layer itself is empty). When the Sources filter removed findings,
    ``removed_providers`` names each provider it left out with its open count (#5173), largest first. Never raises:
    ``{}`` when the count fails.
    """
    from dataclasses import replace

    from sqlalchemy import func, select

    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_distribution_opencrq import finding_filter
    from app.services.exposure_findings import FindingFilter, filter_clauses

    if organization_id is None:
        return {}
    full = finding_filter(filters)
    steps = {
        "provider": {"providers": full.providers},
        "kind": {
            "kinds": full.kinds,
            "cve_code_flaws_as_vulnerabilities": full.cve_code_flaws_as_vulnerabilities,
            "configuration_as_code_flaws": full.configuration_as_code_flaws,
        },
        "severity": {"severities": full.severities},
        "kev": {"kev": full.kev},
        "cvss": {"min_cvss": full.min_cvss},
        "epss": {"min_epss": full.min_epss},
    }
    flt = FindingFilter(states=("open",))
    try:

        async def count(f: FindingFilter) -> int:
            stmt = select(func.count()).select_from(F).where(*filter_clauses(organization_id, f))
            # A savepoint of its own: a failed count never leaves the run's transaction to roll back.
            async with db.begin_nested():
                return int((await db.execute(stmt)).scalar() or 0)

        total = await count(flt)
        out: dict[str, Any] = {"layer_open": total, "removed_by": {}}
        left = total
        for step in ZERO_STEPS:
            flt = replace(flt, **steps[step])
            now = await count(flt) if left else 0
            if left - now:
                out["removed_by"][step] = left - now
            left = now
        if out["removed_by"].get("provider"):
            from app.services.exposure_findings import open_by_provider, provider_keys

            chosen = set(provider_keys(full.providers))
            async with db.begin_nested():
                per_provider = await open_by_provider(db, organization_id)
            out["removed_providers"] = {p: n for p, n in per_provider.items() if p not in chosen}
    except Exception:  # an explanation never fails the run
        logger.debug("findings zero not explained", exc_info=True)
        return {}
    removed = out["removed_by"]
    out["biggest"] = max(removed, key=removed.get) if removed else ""
    return out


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


#: The runs a destination keeps in its block for the card's charts (#5267): oldest first, bounded.
HISTORY_RUNS = 12


def run_history(previous: Mapping[str, Any] | None, stats: RunStats, now: datetime) -> list[dict[str, Any]]:
    """The last :data:`HISTORY_RUNS` runs (time, pushed, rejected, withdrawn, error flag), this one appended (pure)."""
    raw = previous.get("history") if isinstance(previous, Mapping) else None
    kept = [dict(r) for r in raw if isinstance(r, Mapping)] if isinstance(raw, list) else []
    kept.append(
        {
            "at": now.isoformat(),
            "pushed": stats.pushed,
            "rejected": stats.rejected,
            "withdrawn": stats.withdrawn,
            "failed": bool(stats.error),
        }
    )
    return kept[-HISTORY_RUNS:]


def _history_view(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for r in raw[-HISTORY_RUNS:]:
        if not isinstance(r, Mapping) or not isinstance(r.get("at"), str):
            continue
        out.append(
            {
                "at": r["at"],
                "pushed": int(r.get("pushed") or 0),
                "rejected": int(r.get("rejected") or 0),
                "withdrawn": int(r.get("withdrawn") or 0),
                "failed": bool(r.get("failed")),
            }
        )
    return out


def distribution_block(stats: RunStats, previous: Mapping[str, Any] | None, now: datetime) -> dict[str, Any]:
    """The ``last_result["distribution"]`` block of a run: its counts, the time of the last good push, the history."""
    previous = previous if isinstance(previous, Mapping) else {}
    good = stats.supported and not stats.error
    return {
        "history": run_history(previous, stats, now) if stats.supported else _history_view(previous.get("history")),
        "destination": stats.destination,
        "supported": stats.supported,
        "state": "not_supported" if not stats.supported else ("error" if stats.error else "ok"),
        "pushed": stats.pushed,
        "withdrawn": stats.withdrawn,
        "rejected": stats.rejected,
        "matched": stats.matched,
        "partial": stats.partial,
        "waiting": stats.waiting,
        "in_scope": stats.in_scope,
        "skipped": dict(stats.skipped),
        "error": stats.error,
        "error_kind": stats.error_kind,
        "bundles_total": stats.bundles_total,
        "bundles_failed": stats.bundles_failed,
        "bundle_errors": [dict(e) for e in stats.bundle_errors],
        "volume": dict(stats.volume),
        "resume_cursor": stats.resume_cursor,
        "deletions": dict(stats.deletions),
        "orphans": dict(stats.orphans or previous.get("orphans") or {}),
        "last_success_at": now.isoformat() if good else previous.get("last_success_at"),
    }


# --------------------------------------------------------------------------- paged read (#5592)

#: A page reader: ``cursor -> (rows, next cursor)``, the next cursor ``None`` on the last page.
PageFetch = Callable[[Any], Awaitable[tuple[list[dict[str, Any]], Any]]]


class FindingPager:
    """The findings of one destination run, one keyset page at a time (#5592).

    #5536 removed the count caps of #4944 and read every page into one list before the push: with ~50K findings a
    destination run held them all. The runners now read a page, plan and push it, and let it go before the next
    one, so a run holds one page and its counters. Only the time budget, spent on the reads alone (never on the
    pushes between them), stops a read early: :attr:`waiting` is then
    the number of findings left and :attr:`cursor` where the next run resumes. A run that started from a resume
    cursor (*start*) read the tail of the order alone, so :attr:`whole` is false and it withdraws nothing.
    """

    def __init__(
        self,
        fetch: PageFetch,
        count_left: Callable[[Any], Awaitable[int]],
        *,
        budget_seconds: float,
        start: Any = None,
    ) -> None:
        self._fetch = fetch
        self._count_left = count_left
        self._budget = budget_seconds
        self.start = start
        self.cursor: Any = None
        #: Where the read goes on after the page in hand, ``None`` on the last one (#6495).
        self.next_cursor: Any = None
        self.waiting = 0
        self.pages = 0
        self.rows = 0
        self._stopped = False

    @property
    def whole(self) -> bool:
        """Whether the run read every finding from the first one: only then may it withdraw."""
        return self.start is None and not self.waiting

    def stop(self) -> None:
        """End the read after the page in hand, which the next run reads again (#6357).

        A push that failed on that page's transport (the retries spent) stops the run there: :attr:`cursor` is
        where that page began, so the next run resumes from it and loses nothing; :attr:`waiting` counts the
        findings from it on. ``None`` when it was the first page of the order: the next run starts from the head.
        """
        self._stopped = True

    async def pages_iter(self) -> AsyncIterator[list[dict[str, Any]]]:
        spent = 0.0
        cursor = self.start
        while True:
            began = time.monotonic()
            rows, next_cursor = await self._fetch(cursor)
            spent += time.monotonic() - began
            self.pages += 1
            self.rows += len(rows)
            self.next_cursor = next_cursor
            yield rows
            if self._stopped:
                self.cursor = cursor
                self.waiting = max(await self._count_left(cursor), 1)
                return
            if next_cursor is None:
                self.cursor = None
                return
            cursor = next_cursor
            if spent >= self._budget:
                self.cursor = cursor
                self.waiting = max(await self._count_left(cursor), 1)
                return


def encode_cursor(cursor: Any) -> str:
    """``(last_seen_at, id)`` as the ``"<iso>|<uuid>"`` text the sync row keeps; ``""`` for none (pure)."""
    if not cursor:
        return ""
    at, last = cursor
    return f"{at.isoformat()}|{last}"


#: How often a running push writes its progress on its sync row (#6495): the ids it keeps can weigh megabytes, so
#: they are not written at every page. A run that raises or is cancelled writes what it has first.
PROGRESS_EVERY_SECONDS = 15.0


class PushProgress:
    """What the destination took so far, kept on the sync row while the push runs (#6495).

    A push was one transaction, so a failed page read or a worker stop lost its cursor and the ids of the findings
    already sent: the next run started from the first finding, and one closed in between was never withdrawn. Each
    accepted page now ends its transaction (:meth:`page_done`), the connection goes back to the pool while the
    module is called (:meth:`release`), and leaving the block on an exception, a cancellation included, writes the
    last accepted page: the next run reads :func:`resume_cursor` and goes on from there.

    A preview (*apply* false) writes and commits nothing. *compose* makes the ``outbound_ids`` of the row from the
    ids a runner holds.
    """

    def __init__(
        self,
        db: Any,
        sync: Any,
        *,
        apply: bool,
        compose: Callable[[dict[str, str]], dict[str, str]] = dict,
    ) -> None:
        self._db = db
        self._sync = sync
        self._apply = apply
        self._compose = compose
        #: The ids the runner holds, read at the write: a page cut half-way keeps the batches it had sent.
        self._ids: Mapping[str, str] | None = None
        #: Where the next run goes on (the encoded cursor); ``None`` until this run had a page accepted.
        self._cursor: str | None = None
        self._saved_at = time.monotonic()

    async def __aenter__(self) -> PushProgress:
        return self

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> None:
        if exc is None or not self._apply or self._ids is None:
            return
        try:
            await self._db.rollback()
            await self._db.refresh(self._sync)
            self._write()
            await self._db.commit()
        except Exception:  # the run's own failure is the one raised
            logger.warning("findings push progress not saved after a failed run", exc_info=True)

    def track(self, ids: Mapping[str, str]) -> None:
        """*ids* is the live record of what the destination took, kept if the run is cut."""
        self._ids = ids

    async def release(self) -> None:
        """End the transaction, so no connection is held while the module is called."""
        if self._apply:
            await self._db.commit()

    async def page_done(self, ids: Mapping[str, str], next_cursor: Any) -> None:
        """The destination took a page: *ids* so far, *next_cursor* where the read goes on (``None``: read whole)."""
        if not self._apply:
            return
        self._ids, self._cursor = ids, encode_cursor(next_cursor)
        if next_cursor is None or time.monotonic() - self._saved_at >= PROGRESS_EVERY_SECONDS:
            self._write()
        await self._db.commit()

    def _write(self) -> None:
        self._sync.outbound_ids = self._compose(dict(self._ids or {}))
        if self._cursor is not None:
            last = self._sync.last_result
            last = dict(last) if isinstance(last, Mapping) else {}
            block = last.get("distribution")
            last["distribution"] = {**(block if isinstance(block, Mapping) else {}), "resume_cursor": self._cursor}
            self._sync.last_result = last
        self._saved_at = time.monotonic()


def resume_cursor(sync: Any) -> Any:
    """The cursor the last run of *sync* stopped at (#5592), parsed; ``None`` when it read to the end."""
    from app.services.exposure_findings import parse_cursor

    last = getattr(sync, "last_result", None)
    block = last.get("distribution") if isinstance(last, Mapping) else None
    raw = block.get("resume_cursor") if isinstance(block, Mapping) else None
    try:
        return parse_cursor(str(raw)) if raw else None
    except ValueError:
        return None


def observe(stats: RunStats, seconds: float) -> None:
    """The Prometheus series of one run (per process, see ``app.core.metrics``)."""
    if stats.pushed:
        FINDINGS_PUSHED.labels(destination=stats.destination).inc(stats.pushed)
    if stats.withdrawn:
        FINDINGS_WITHDRAWN.labels(destination=stats.destination).inc(stats.withdrawn)
    if stats.rejected:
        FINDINGS_REJECTED.labels(destination=stats.destination).inc(stats.rejected)
    RUN_SECONDS.labels(destination=stats.destination, outcome=stats.outcome).observe(max(seconds, 0.0))


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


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
        "waiting": _waiting(block.get("waiting")),
        "in_scope": int(block["in_scope"]) if isinstance(block.get("in_scope"), int) else None,
        "skipped": skip_counts(block.get("skipped")),
        # #5136: why nothing was in scope (the layer total, then what each filter removed), when it was 0.
        "zero": dict(block["zero"]) if isinstance(block.get("zero"), Mapping) else None,
        "scope": finding_scope(getattr(sync, "filters", None)),
        "error": str(block.get("error") or ""),
        # #5270: the card tells a slow OpenCTI from a wrong Base URL or token, and how many bundles failed.
        "error_kind": str(block.get("error_kind") or ""),
        # #5592: a run a worker restart cut keeps the previous run's counts; the card says when, and the retry.
        "interrupted_at": str(last.get("interrupted_at") or "") or None
        if isinstance(last, Mapping) and last.get("interrupted")
        else None,
        "retry_at": _iso(getattr(sync, "next_run_at", None))
        if isinstance(last, Mapping) and (last.get("interrupted") or block.get("state") == "error")
        else None,
        "failed_at": str(block.get("failed_at") or "") or None,
        "bundles_total": int(block["bundles_total"]) if isinstance(block.get("bundles_total"), int) else None,
        "bundles_failed": int(block["bundles_failed"]) if isinstance(block.get("bundles_failed"), int) else None,
        "bundle_errors": [
            {"bundle": str(e.get("bundle") or ""), "error": str(e.get("error") or ""), "at": str(e.get("at") or "")}
            for e in block.get("bundle_errors") or []
            if isinstance(e, Mapping)
        ],
        "volume": dict(block["volume"]) if isinstance(block.get("volume"), Mapping) else None,
        "deletions": skip_counts(block.get("deletions")),
        "last_run_at": last_run.isoformat() if last_run else None,
        "last_success_at": block.get("last_success_at"),
        "purged_providers": sorted(excluded_providers(getattr(sync, "filters", None))),
        # #5267: the last runs, oldest first, for the card's charts.
        "history": _history_view(block.get("history")),
    }
