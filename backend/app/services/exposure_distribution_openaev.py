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
- ``GET /api/settings`` answers ``platform_external_findings_ingest: true`` on a release that serves them.

Rules (#4639):

- capability first: before any push the settings are read; the flag absent or false, or a 404 / 405 on
  the route, is the destination state :data:`NOT_SUPPORTED`: nothing pushed, no error counted and no retry,
  the next cycle checks again, so the push lights up by itself once OpenAEV ships;
- asset first: a finding is pushed only when it sits on a stable identity key that names one XTM One
  asset; OpenAEV matches (or creates) its endpoint from that asset's identity keys;
- a finding with no CVE stays home (OpenAEV's external finding is keyed on a CVE); a secret never leaves;
- decay, never closure (#4943, Sam, 11 Dec 2026): each run re-sends the findings still selected, which
  refreshes their last seen in OpenAEV; a finding fixed, purged or out of the filters is simply no longer
  sent and ages there by its last seen. XTM One never calls OpenAEV's close route
  (``.../findings/external/close``); switching the push off stops the refresh of every finding it sent;
- the first error stops the run (back-pressure, a 429 included).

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

#: OpenAEV's ingest route (openaev#10472); ``_api`` scopes it to the tenant. Its close route is never called (#4943).
INGEST_PATH = "/api/findings/external"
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
    if title := str(finding.get("title") or "").strip():
        body["name"] = title[:255]
    if observed := finding.get("last_seen_at") or finding.get("first_seen_at"):
        body["observed_at"] = observed
    return body


@dataclass
class FindingPlan:
    """What a run pushes to OpenAEV's external findings (pure)."""

    #: ``source -> [(outbound_ids key, XTM One asset id, body)]`` of the findings to push.
    push: dict[str, list[tuple[str, str, dict[str, Any]]]] = field(default_factory=dict)
    #: ``outbound_ids`` keys among :attr:`push` this sync had pushed before: the run refreshes their last seen.
    refresh: list[str] = field(default_factory=list)
    #: ``outbound_ids`` keys this sync pushed before and no longer sends: they age in OpenAEV by their last seen.
    stale: list[str] = field(default_factory=list)
    #: Why a finding read stayed home, counted.
    skipped: dict[str, int] = field(default_factory=dict)
    #: Whether the read was whole: after a cut read the keys not sent are kept, never counted stale.
    complete: bool = True
    #: The destination state: ``ready``, or :data:`NOT_SUPPORTED` (nothing pushed, never an error).
    state: str = "ready"
    error: str = ""

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.push.values())

    def summary(self) -> dict[str, Any]:
        rows = [(s, a, b) for s, items in self.push.items() for _, a, b in items]
        sample = [{"cve": b["cve"], "source": s, "asset_id": a} for s, a, b in rows[:20]]
        return {
            "state": self.state,
            "push": self.count,
            "refresh": len(self.refresh),
            "stale": len(self.stale),
            "skipped": dict(sorted(self.skipped.items())),
            "complete": self.complete,
            "sample": sample,
            "error": self.error,
        }


def plan_findings(
    findings: Iterable[Mapping[str, Any]],
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    previous: Mapping[str, str],
    *,
    complete: bool = True,
) -> FindingPlan:
    """The findings to push, those of them already pushed (refreshed) and those no longer sent (pure).

    *assets* is ``{XTM One asset id: its rows}``; *previous* the finding keys this sync pushed before.
    A finding named by no single asset, on an asset with no identity key OpenAEV matches on, or with no
    CVE is skipped and counted.
    """
    plan = FindingPlan(complete=complete)
    index = shared.asset_key_index(assets)
    wanted: set[str] = set()
    for finding in findings:
        keys = [str(finding.get("asset_key") or ""), *[str(k) for k in finding.get("identity_keys") or []]]
        matches = {index[n] for n in (shared._norm(k) for k in keys) if n in index}
        if len(matches) != 1:
            plan.skip("asset_unresolved" if not matches else "asset_ambiguous")
            continue
        asset_id = next(iter(matches))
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
        if key in previous:
            plan.refresh.append(key)
    if complete:
        plan.stale = [k for k in previous if k not in wanted]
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
) -> tuple[FindingPlan, dict[str, str]]:
    """Check the capability, plan and, with *apply*, push; ``(plan, finding ids after)``.

    *call* is bound to the sync owner's OpenAEV connection and tenant, so the push runs as that user.
    An OpenAEV that does not serve the routes answers the :data:`NOT_SUPPORTED` state, keeps *previous*
    whole and counts no error: the next cycle checks again. Nothing is ever closed (#4943): after a whole
    read and a clean push the ids kept are the findings sent and recorded, so a finding no longer sent is
    forgotten here and ages in OpenAEV by its last seen.
    """
    out = dict(previous)
    served, unreadable = await read_capability(call)
    if unreadable:
        return FindingPlan(error=unreadable), out
    if not served:
        return FindingPlan(state=NOT_SUPPORTED), out
    if organization_id is None:
        return FindingPlan(), out
    findings, complete = await shared.read_findings(db, organization_id, filters)
    plan = plan_findings(findings, assets, previous, complete=complete)
    if not apply:
        return plan, out
    errors: list[str] = []
    recorded_keys: dict[str, str] = {}
    for source, items in plan.push.items():
        for start in range(0, len(items), PUSH_BATCH):
            batch = items[start : start + PUSH_BATCH]
            status, data, err = await call(
                "post",
                INGEST_PATH,
                "push external findings",
                {"source": source, "origin": ORIGIN, "findings": [b for _, _, b in batch]},
            )
            if status in _UNSERVED:
                # The flag said yes but the route is not there (a proxy, a partial rollout): not supported.
                plan.state = NOT_SUPPORTED
                return plan, dict(previous)
            if err:
                errors.append(str(err))
                break
            recorded = {str(r.get("external_id") or "") for r in _results(data) if r.get("outcome") != "rejected"}
            for key, asset_id, body in batch:
                if body["external_id"] in recorded:
                    out[key] = asset_id
                    recorded_keys[key] = asset_id
                else:
                    plan.skip("rejected")
        if errors:
            break
    if plan.complete and not errors:
        # A whole read and a clean push: the ids are what OpenAEV holds fresh; the rest decays there.
        out = recorded_keys
    await _mark_used(db, organization_id, findings, out)
    plan.error = "; ".join(errors)[:500]
    return plan, out


async def _mark_used(
    db: AsyncSession, organization_id: uuid.UUID, findings: Sequence[Mapping[str, Any]], pushed: Mapping[str, str]
) -> None:
    """The pushed findings are in use: the 30-day retention keeps them (#4642)."""
    from app.services import exposure_findings as ef

    by_provider: dict[str, list[str]] = {}
    for f in findings:
        provider = str(f.get("source_provider") or "")
        if finding_key(source_of(provider), str(f.get("id") or "")) in pushed:
            by_provider.setdefault(provider, []).append(str(f.get("finding_key") or ""))
    for provider, keys in by_provider.items():
        await ef.mark_used(db, organization_id=organization_id, provider=provider, finding_keys=keys)
