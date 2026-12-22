# SPDX-License-Identifier: Apache-2.0

"""OpenAEV distributor of exposure findings (#4647, distribution S4 of #4639).

XTM One's findings (``exposure_findings``, #4642) pushed to OpenAEV as PASSIVE occurrences on the
asset they sit on, so OpenAEV holds one finding per asset and CVE beside its own simulations, with no
connector per scanner. It rides the OpenAEV ``assets`` outbound sync: ``filters.findings`` on turns it
on, the ``finding_*`` filter keys select what leaves (the same keys as the OpenCRQ distributor, #4646),
the sync's owner is the user the push runs as (its OpenAEV token writes, its rights apply).

Contract (OpenAEV-Platform/openaev#10472, closes openaev#10469):

- ``POST /api/tenants/{tenantId}/findings/external``: ``{source, origin, findings: [...]}``, at most
  :data:`PUSH_BATCH` findings, idempotent on ``(source, external_id)``; one result per external id
  (``created``, ``unchanged``, ``reopened`` or ``rejected``);
- ``POST /api/tenants/{tenantId}/findings/external/close``: ``{source, external_ids}``, the source
  withdraws its occurrences (``closed`` or ``not_found``);
- ``GET /api/settings`` answers ``platform_external_findings_ingest: true`` on a release that serves them.

Rules (#4639):

- capability first: before any push the settings are read; the flag absent or false, or a 404 / 405 on
  the route, is the destination state :data:`NOT_SUPPORTED`: nothing pushed, nothing withdrawn, no error
  counted and no retry, the next cycle checks again, so the push lights up by itself once OpenAEV ships;
- asset first: a finding is pushed only when it sits on a stable identity key that names one XTM One
  asset; OpenAEV matches (or creates) its endpoint from that asset's identity keys;
- a finding with no CVE stays home (OpenAEV's external finding is keyed on a CVE); a secret never leaves;
- closure: a finding this sync pushed that is fixed, purged or left the filters is withdrawn, never after
  a cut read or a failed push;
- the first error stops the run (back-pressure, a 429 included) and withdraws nothing.

The pushed findings are kept in the sync's ``outbound_ids`` under :data:`FINDING_PREFIX` keys
(``aevf:<source>:<external id>`` -> the XTM One asset id), apart from the AI target ids. The plan is pure.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_distribution_opencrq as shared

#: OpenAEV's ingest and withdrawal routes (openaev#10472); ``_api`` scopes them to the tenant.
INGEST_PATH = "/api/findings/external"
CLOSE_PATH = "/api/findings/external/close"
#: The settings flag a release serving them answers true.
SETTINGS_FLAG = "platform_external_findings_ingest"
#: The destination state of an OpenAEV that does not serve the routes yet (never an error).
NOT_SUPPORTED = "Module does not support this push yet (needs the OpenAEV release carrying #10472)"
#: The ``outbound_ids`` key prefix of a pushed finding; an AI target key never starts with it.
FINDING_PREFIX = "aevf:"
#: Findings per call (the route's ``@Size(max = 1000)``).
PUSH_BATCH = 1000
#: The ``origin`` OpenAEV's loop guard reads.
ORIGIN = "xtm_one"
#: The answers of a route this OpenAEV does not serve.
_UNSERVED = (404, 405)
_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)

#: ``async (method, path, action, body) -> (status, json, err)`` bound to the owner's OpenAEV connection.
Call = Callable[[str, str, str, Any], Awaitable[tuple[int, Any, str | None]]]


def is_finding_key(key: str) -> bool:
    return str(key).startswith(FINDING_PREFIX)


def split_ids(ids: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """``(other ids, finding ids)`` of a sync's ``outbound_ids``."""
    others = {k: v for k, v in ids.items() if not is_finding_key(k)}
    findings = {k: v for k, v in ids.items() if is_finding_key(k)}
    return others, findings


def enabled(filters: Mapping[str, Any] | None) -> bool:
    """Whether the sync pushes findings (``filters.findings``); off by default (#4639 rule 3)."""
    return shared.enabled(filters)


def supported(settings: Any) -> bool:
    """Whether an OpenAEV ``GET /api/settings`` answer serves the external findings (pure)."""
    return isinstance(settings, Mapping) and settings.get(SETTINGS_FLAG) is True


def source_of(provider: str) -> str:
    """The OpenAEV ``source`` of a provider's findings: shown on the finding, part of the idempotency key."""
    return f"{shared.source_name(provider)} via XTM One"


def finding_key(source: str, external_id: str) -> str:
    return f"{FINDING_PREFIX}{source}:{external_id}"


def parse_key(key: str) -> tuple[str, str]:
    """``(source, external id)`` of an ``outbound_ids`` finding key."""
    source, _, external_id = key[len(FINDING_PREFIX) :].rpartition(":")
    return source, external_id


def _first(rows: Sequence[Mapping[str, Any]], name: str) -> str:
    for row in rows:
        value = str(row.get(name) or "").strip()
        if value:
            return value[:255]
    return ""


def _many(rows: Sequence[Mapping[str, Any]], name: str, cap: int = 20) -> list[str]:
    values: list[str] = []
    for row in rows:
        raw = row.get(name)
        for value in raw if isinstance(raw, list) else [raw]:
            text = str(value or "").strip()
            if text and text not in values:
                values.append(text[:64])
    return values[:cap]


def asset_identity(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The identity keys OpenAEV matches its endpoint on, from one XTM One asset's rows (pure)."""
    identity: dict[str, Any] = {}
    if name := _first(rows, "name"):
        identity["asset_name"] = name
    if host := _first(rows, "fqdn") or _first(rows, "hostname"):
        identity["hostname"] = host
    if ips := _many(rows, "ip"):
        identity["ips"] = ips
    if macs := _many(rows, "mac"):
        identity["mac_addresses"] = macs
    if cloud := _first(rows, "cloud_resource_id"):
        identity["cloud_id"] = cloud
    return identity


def finding_body(finding: Mapping[str, Any], identity: Mapping[str, Any]) -> dict[str, Any] | None:
    """The ingest item of one finding (a :func:`exposure_findings.to_dict` row), or ``None`` (pure)."""
    cve = str(finding.get("finding_key") or "").strip().upper()
    external_id = str(finding.get("id") or "").strip()
    if not _CVE.match(cve) or not external_id:
        return None
    if not any(identity.get(k) for k in ("hostname", "ips", "mac_addresses", "cloud_id")):
        return None
    body: dict[str, Any] = {"external_id": external_id[:256], "cve": cve, **identity}
    # #5242: the finding's own value, never the asset its title ends on.
    if name := str(finding.get("main_value") or finding.get("title") or "").strip():
        body["name"] = name[:255]
    if observed := finding.get("last_seen_at") or finding.get("first_seen_at"):
        body["observed_at"] = observed
    return body


@dataclass
class FindingPlan:
    """What a run pushes to OpenAEV's external findings (pure)."""

    #: ``source -> [(outbound_ids key, XTM One asset id, body)]`` of the findings to push.
    push: dict[str, list[tuple[str, str, dict[str, Any]]]] = field(default_factory=dict)
    #: ``outbound_ids`` keys of the findings this sync pushed that leave OpenAEV.
    withdraw: list[str] = field(default_factory=list)
    #: Why a finding read stayed home, counted.
    skipped: dict[str, int] = field(default_factory=dict)
    #: Whether the read was whole: a cut read withdraws nothing.
    complete: bool = True
    #: #5533: the findings a cut read left for the next run (0 when the read was whole).
    waiting: int = 0
    #: The destination state: ``ready``, or :data:`NOT_SUPPORTED` (nothing pushed, never an error).
    state: str = "ready"
    error: str = ""
    #: The findings the card's filters selected (#5062), before the asset match.
    in_scope: int = 0
    #: #5592: a paged run keeps a sample in ``push`` and counts every finding it planned here.
    planned: int = 0
    #: #5592: where a read cut by its time budget stopped; the next run resumes there ("" for a whole read).
    cursor: str = ""

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    @property
    def count(self) -> int:
        return self.planned or sum(len(v) for v in self.push.values())

    def summary(self) -> dict[str, Any]:
        rows = [(s, a, b) for s, items in self.push.items() for _, a, b in items]
        sample = [{"cve": b["cve"], "source": s, "asset_id": a} for s, a, b in rows[:20]]
        return {
            "state": self.state,
            "push": self.count,
            "withdraw": len(self.withdraw),
            "skipped": dict(sorted(self.skipped.items())),
            "complete": self.complete,
            "waiting": self.waiting,
            "cursor": self.cursor,
            "in_scope": self.in_scope,
            "sample": sample,
            "error": self.error,
        }


def plan_findings(
    findings: Iterable[Mapping[str, Any]],
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    previous: Mapping[str, str],
    *,
    complete: bool = True,
    wanted: set[str] | None = None,
    index: Mapping[str, str] | None = None,
) -> FindingPlan:
    """The findings to push and to withdraw (pure).

    *assets* is ``{XTM One asset id: its rows}``; *previous* the finding keys this sync pushed before.
    A finding named by no single asset, on an asset with no identity key OpenAEV matches on, or with no
    CVE is skipped and counted. A paged run (#5592) passes one *wanted* set and one asset *index* across pages.
    """
    plan = FindingPlan(complete=complete)
    index = shared.asset_key_index(assets) if index is None else index
    wanted = set() if wanted is None else wanted
    for finding in findings:
        asset_id, reason = shared.match_asset(finding, index)
        if not asset_id:
            plan.skip(reason)
            continue
        if not _CVE.match(str(finding.get("finding_key") or "").strip()):
            plan.skip("no_cve")
            continue
        body = finding_body(finding, asset_identity(assets.get(asset_id) or []))
        if body is None:
            plan.skip("asset_without_identity")
            continue
        source = source_of(str(finding.get("source_provider") or ""))
        key = finding_key(source, body["external_id"])
        if key in wanted:
            continue
        wanted.add(key)
        plan.push.setdefault(source, []).append((key, asset_id, body))
    if complete:
        plan.withdraw = [k for k in previous if k not in wanted]
    return plan


def _results(payload: Any) -> list[Mapping[str, Any]]:
    return [r for r in payload if isinstance(r, Mapping)] if isinstance(payload, list) else []


async def read_capability(call: Call) -> tuple[bool, str]:
    """``(served, error)``: the settings read; a failed read is an error (retried by the schedule)."""
    _, data, err = await call("get", "/api/settings", "read settings", None)
    if err:
        return False, f"OpenAEV settings: {err}"[:500]
    return supported(data), ""


async def run_findings(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID | None,
    filters: Mapping[str, Any] | None,
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    previous: Mapping[str, str],
    call: Call,
    apply: bool,
    start: Any = None,
    progress: Any = None,
) -> tuple[FindingPlan, dict[str, str]]:
    """Check the capability, plan and, with *apply*, push and withdraw; ``(plan, finding ids after)``.

    *call* is bound to the sync owner's OpenAEV connection and tenant, so the push runs as that user.
    An OpenAEV that does not serve the routes answers the :data:`NOT_SUPPORTED` state, keeps *previous*
    whole and counts no error: the next cycle checks again.

    #5592: the findings are read one page at a time from *start* (the cursor a run cut by its read budget left),
    each page planned and pushed before the next is read; only a whole read from the first finding withdraws.
    #6495: *progress* keeps each accepted page on the sync row, so a run cut after it resumes there.
    """
    out = dict(previous)
    served, unreadable = await read_capability(call)
    if unreadable:
        return FindingPlan(error=unreadable), out
    if not served:
        return FindingPlan(state=NOT_SUPPORTED), out
    if organization_id is None:
        return FindingPlan(), out
    from app.services.exposure_distribution import encode_cursor, gate_filter

    pager = shared.finding_pages(db, organization_id, filters, start=start)
    index = shared.asset_key_index(assets)
    wanted: set[str] = set()
    plan = FindingPlan()
    errors: list[str] = []
    if progress is not None:
        progress.track(out)
    async for page in pager.pages_iter():
        # #5136 asset scope (all / on inventory assets / opened a case): what it keeps home is a counted skip.
        kept, scope_skips = await gate_filter(db, organization_id, page, filters, assets=assets)
        part = plan_findings(kept, assets, previous, complete=False, wanted=wanted, index=index)
        plan.in_scope += len(page)
        plan.planned += sum(len(v) for v in part.push.values())
        for reason, count in [*part.skipped.items(), *scope_skips.items()]:
            plan.skipped[reason] = plan.skipped.get(reason, 0) + count
        for source, items in part.push.items():  # the sample the card shows
            room = 20 - sum(len(v) for v in plan.push.values())
            if room > 0:
                plan.push.setdefault(source, []).extend(items[:room])
        if apply and not errors:
            if progress is not None:
                await progress.release()
            if not await _push_page(call, part, plan, out, errors):
                plan.state = NOT_SUPPORTED
                return plan, out  # #6495: what OpenAEV took before stays known, so it is withdrawn one day
            await _mark_used(db, organization_id, page, out)
            if progress is not None and not errors:
                await progress.page_done(out, pager.next_cursor)
        del page, kept, part  # nothing of the page outlives it but the counters, the sample and the keys
    plan.waiting = pager.waiting
    plan.cursor = encode_cursor(pager.cursor)
    plan.complete = pager.whole
    if plan.complete:
        plan.withdraw = [k for k in previous if k not in wanted]
    if not apply:
        return plan, out
    if plan.withdraw and plan.complete and not errors:
        by_source: dict[str, list[str]] = {}
        for key in plan.withdraw:
            source, external_id = parse_key(key)
            by_source.setdefault(source, []).append(external_id)
        for source, external_ids in by_source.items():
            for start in range(0, len(external_ids), PUSH_BATCH):
                chunk = external_ids[start : start + PUSH_BATCH]
                status, _, err = await call(
                    "post", CLOSE_PATH, "withdraw external findings", {"source": source, "external_ids": chunk}
                )
                if status in _UNSERVED:
                    plan.state = NOT_SUPPORTED
                    return plan, out
                if err:
                    errors.append(str(err))
                    break
                for external_id in chunk:
                    out.pop(finding_key(source, external_id), None)
            if errors:
                break
    plan.error = "; ".join(errors)[:500]
    return plan, out


async def _push_page(call: Call, part: FindingPlan, plan: FindingPlan, out: dict[str, str], errors: list[str]) -> bool:
    """Push one page's findings by source in batches of :data:`PUSH_BATCH`; ``False`` when the route is not served."""
    for source, items in part.push.items():
        for begin in range(0, len(items), PUSH_BATCH):
            batch = items[begin : begin + PUSH_BATCH]
            status, data, err = await call(
                "post",
                INGEST_PATH,
                "push external findings",
                {"source": source, "origin": ORIGIN, "findings": [b for _, _, b in batch]},
            )
            if status in _UNSERVED:
                # The flag said yes but the route is not there (a proxy, a partial rollout): not supported.
                return False
            if err:
                errors.append(str(err))
                return True
            recorded = {str(r.get("external_id") or "") for r in _results(data) if r.get("outcome") != "rejected"}
            for key, asset_id, body in batch:
                if body["external_id"] in recorded:
                    out[key] = asset_id
                else:
                    plan.skip("rejected")
    return True


async def _mark_used(
    db: AsyncSession, organization_id: uuid.UUID, findings: Sequence[Mapping[str, Any]], pushed: Mapping[str, str]
) -> None:
    """The pushed findings are in use: the 30-day retention keeps them (#4642)."""
    from app.services import exposure_findings as ef

    ids = [
        str(f.get("id") or "")
        for f in findings
        if finding_key(source_of(str(f.get("source_provider") or "")), str(f.get("id") or "")) in pushed
    ]
    await ef.mark_ids_used(db, organization_id=organization_id, ids=ids)
