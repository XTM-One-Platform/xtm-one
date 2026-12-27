# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The `passive_dns` investigation source: what a subject resolved to, from VirusTotal.

The adapter of that kind: the VirusTotal API, its quota and its pages are known
here only. Reached through :func:`make_passive_dns_querier`, one of the queriers
``investigation_queriers.make_dispatching_querier`` routes to.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote as url_quote

import httpx

from app.core.utils import format_exception_message, safe_uuid
from app.services.investigation_opencti import SEED_IP_SEPARATOR
from app.services.investigation_orchestrator import Evidence, SourceOutcome, SourceQuerier
from app.services.investigation_packs import (
    ACTION_MAP_INFRASTRUCTURE,
    ACTION_PIVOT_NEIGHBOURS,
    HOSTNAME_KEYWORD_SETS,
    PASSIVE_DNS_MAX_PAGES,
    SHARED_IP_MIN_SEEDS,
    SourceDefinition,
    ascii_host,
    classify_subject,
    display_host,
    neighbour_leads,
    pivot_cap,
    pivot_leads,
    seed_ip_leads,
    site_of,
)
from app.services.investigation_queriers import (
    _MARKUP,
    DEFAULT_SOURCE_TIMEOUT,
    _passage,
    _status_error_type,
    _third_party_detail,
)

logger = logging.getLogger(__name__)

#: The integration a `passive_dns` source reads through, and its name.
PROVIDER = "virustotal"
PROVIDER_NAME = "VirusTotal"

#: Resolutions read per passive-DNS step: one VirusTotal page at the API's
#: maximum. One request per step, because a free key allows four a minute and
#: a run queries its sources back to back. A subject with more resolutions is
#: `degraded` and says so — the newest ones were read, not all of them.
PASSIVE_DNS_PAGE_SIZE = 40

#: Pages read when host names are filtered: 1,000 resolutions, the budget the
#: OpenCTI VirusTotal connector gives the same pivot (`ip_resolutions_max_pages`
#: 25). On a shared-hosting IP the newest resolutions are other people's sites
#: and five pages reached back two months, short of a network registered the
#: year before. Each page is one VirusTotal request; a page that fails after
#: the first (a free key's rate limit) keeps what was read and the step is
#: `degraded`.
#:
#: The 1,000 resolutions are a premium key's ceiling. A free key allows four
#: requests a minute and 500 a day: its read ends on a 429 after about four
#: pages (160 resolutions), `degraded`, and one full read would spend 5 % of
#: its day. A 429 naming a short `Retry-After` (`SEED_RETRY_AFTER_MAX`) is
#: waited out once per page; a minute's quota is not.
PASSIVE_DNS_FILTERED_MAX_PAGES = PASSIVE_DNS_MAX_PAGES

#: Wall-clock budget of one passive-DNS read, every page together.
#: Each request has its own timeout, which bounds an operation and not a
#: response or a run of pages; this bounds the step. Longer than
#: `SOURCE_CALL_TIMEOUT` because a filtered read is up to
#: `PASSIVE_DNS_FILTERED_MAX_PAGES` requests. A read the deadline cuts after
#: its first page keeps what was read and is `degraded`, like one a failed
#: page cuts.
PASSIVE_DNS_STEP_TIMEOUT = 60

#: Resolutions a passive-DNS step lists as evidence, the most recent first.
#: Each is a citation persisted on the step and in the run's report
#: sources and rendered one per line: a busy shared-hosting IP would make it
#: hundreds. The count of matches is still the step's finding count, and a
#: step that lists fewer than it kept is `degraded` and says how many it shows.
PASSIVE_DNS_MAX_EVIDENCE = 100

#: Seeds of a list resolved at once: one request each, bounded so a long list
#: does not burst a VirusTotal quota.
SEED_CONCURRENCY = 6
#: Longest `Retry-After` a list's seeds wait out once, on a 429; a longer one
#: (or a second 429) stops the read: the key's quota is spent for now.
SEED_RETRY_AFTER_MAX = 5


def _public_ip(value: str) -> str | None:
    """*value* as an IP, if it is a globally routable one. A parked or
    sinkholed domain resolves to `0.0.0.0`, `127.0.0.1` or a private range:
    pivoting on that maps nobody's infrastructure and spends a pivot slot."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return str(address) if address.is_global else None


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _retry_after(response: httpx.Response) -> float | None:
    """A 429's `Retry-After` in seconds, when it is given as a number."""
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return None


#: ``(integration_id, user_id) -> api key or None``.
ApiKeyLoader = Callable[[str | None, Any], Awaitable[str | None]]


async def load_virustotal_route(integration_id: str | None):
    """The egress route of the VirusTotal integration a run reads (``None``:
    direct). An admin may route an integration through a relay group; its
    requests then leave from that group, never from the platform. Read on a
    short session of its own, like the key; a lookup that fails fails the step
    rather than falling back to a direct connection.
    """
    from app.core.database import async_session
    from app.services.relays import integration_egress_route_by_id

    async with async_session() as session:
        return await integration_egress_route_by_id(session, integration_id)


async def load_virustotal_api_key(integration_id: str | None, user_id) -> str | None:
    """The VirusTotal key a run may use, or None.

    Re-checked at QUERY time against the caller's visibility, for the reason
    the knowledge-base querier gives: the pack was built from what the caller
    could see when they chose it, and a stored ref outlives that. The same
    three-tier rule the picker used (`user_visible_filter`, no admin bypass),
    on a connected VirusTotal integration holding a key. No caller, no key: a
    person's quota is never spent on behalf of nobody.

    On its own short session, so a failed read fails this step and never the
    transaction the run records its next step on.
    """
    from sqlalchemy import select

    from app.api.v1.helpers import get_user_group_ids, user_visible_filter
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.vault import SecretUnavailableError, reveal_field

    integration_uuid = safe_uuid(str(integration_id or ""))
    uid = safe_uuid(str(user_id)) if user_id else None
    if integration_uuid is None or uid is None:
        return None
    async with async_session() as session:
        group_ids = await get_user_group_ids(session, uid)
        integration = (
            await session.execute(
                select(Integration).where(
                    Integration.id == integration_uuid,
                    Integration.provider == PROVIDER,
                    Integration.status == "connected",
                    user_visible_filter(Integration, uid, group_ids),
                )
            )
        ).scalar_one_or_none()
    if integration is None or not integration.api_key_enc:
        return None
    try:
        # A vault reference is resolved; the vault's failure is recorded on the integration.
        api_key = await reveal_field(integration, "api_key_enc")
    except SecretUnavailableError:
        return None
    except Exception:
        logger.warning("could not decrypt the key of VirusTotal integration %s", integration_uuid)
        return None
    return (api_key or "").strip() or None


def _resolution_date(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(value), UTC).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _next_cursor(payload: dict) -> str | None:
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    cursor = meta.get("cursor")
    if cursor:
        return str(cursor)
    links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
    nxt = links.get("next")
    if isinstance(nxt, str) and nxt:
        from urllib.parse import parse_qs, urlsplit

        found = parse_qs(urlsplit(nxt).query).get("cursor")
        return found[0] if found else None
    return None


def passive_dns_quote(host: str, ip: str, last_seen: str | None, resolver: str | None) -> str:
    """The citable record of one resolution, every value copied from it."""
    site = site_of(host)
    readable = display_host(site)
    named = f"{readable} ({site})" if readable != site else site
    if site != host:
        named = f"{host}, a host name of the site {named},"
    sentence = f"VirusTotal passive DNS records that {named} resolved to {ip}"
    if last_seen:
        sentence += f", last observed on {last_seen}"
    if resolver:
        sentence += f", as seen by the resolver {resolver}"
    return _passage(sentence + ".")


def make_passive_dns_querier(
    *,
    user_id=None,
    timeout: int = DEFAULT_SOURCE_TIMEOUT,
    deadline: float = PASSIVE_DNS_STEP_TIMEOUT,
    key_loader: ApiKeyLoader | None = None,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> SourceQuerier:
    """Read what a subject resolved to, from VirusTotal's passive DNS.

    For a domain the findings are the IPs it resolved to; for an IP, the host
    names that resolved to it — one finding and one citation per distinct
    resolution, linked to the VirusTotal page of the other end, which is the
    next subject an analyst investigates.

    With ``hostname_keywords`` only the host names that match count. The rest
    are not hidden: the step says how many of how many were kept, and the
    pattern is in its query.

    ``key_loader`` and ``client_factory`` are injected for the reason the
    orchestrator's querier is: the error mapping is the part most likely to be
    wrong, and it is testable without a network or a database. ``timeout``
    bounds each request, ``deadline`` the read of a subject's pages.
    """
    load_key = key_loader or load_virustotal_api_key

    async def _client(integration_id: str | None) -> httpx.AsyncClient:
        if client_factory is not None:
            return client_factory()
        from app.core.egress import egress_client

        # Pinned to the integration's route: its requests follow the relay
        # group an admin set on it, whatever context the run's task carries.
        return egress_client(timeout=timeout, route=await load_virustotal_route(integration_id))

    async def _seeds_query(source: SourceDefinition, api_key: str) -> SourceOutcome:
        """A list subject: the newest public IP each seed resolved to, one page
        each, then the hops: the IPs at least `SHARED_IP_MIN_SEEDS` seeds share,
        or every seed's IP (`pivot_scope`), most-shared first. A seed resolving
        only to non-public addresses is set aside and counted. The first 429
        stops the read (one short `Retry-After` is waited out): the seeds not
        read yet are counted, not sent."""
        from app.integrations.providers.virustotal import VT_API, build_vt_headers
        from app.integrations.providers.virustotal._common import gui_link

        gate = asyncio.Semaphore(SEED_CONCURRENCY)
        quota_spent = asyncio.Event()

        async def _newest(client: httpx.AsyncClient, seed: str) -> tuple[str, Any]:
            async with gate:
                for attempt in (1, 2):
                    if quota_spent.is_set():
                        return seed, "not_read"
                    try:
                        resp = await client.get(
                            f"{VT_API}/domains/{url_quote(ascii_host(seed).lower(), safe='')}/resolutions",
                            headers=build_vt_headers(api_key),
                            params={"limit": PASSIVE_DNS_PAGE_SIZE},
                            timeout=timeout,
                        )
                    except (httpx.HTTPError, TimeoutError):
                        return seed, "failed"
                    if resp.status_code != 429:
                        break
                    wait = _retry_after(resp)
                    if attempt == 2 or wait is None or wait > SEED_RETRY_AFTER_MAX:
                        quota_spent.set()
                        return seed, "rate_limited"
                    await asyncio.sleep(wait)
            if resp.status_code == 404:
                return seed, None  # VirusTotal holds no resolution for it
            if resp.status_code >= 400:
                return seed, "failed"
            try:
                payload = resp.json()
            except ValueError:
                return seed, "failed"
            only_private = False
            for record in (payload.get("data") if isinstance(payload, dict) else None) or []:
                attributes = record.get("attributes") if isinstance(record, dict) else None
                if not isinstance(attributes, dict):
                    continue
                raw = _MARKUP.sub("", str(attributes.get("ip_address") or "")).strip()[:64]
                ip = _public_ip(raw)
                if ip:
                    resolver = _MARKUP.sub("", str(attributes.get("resolver") or "")).strip()[:80]
                    return seed, (ip, _resolution_date(attributes.get("date")), resolver or None)
                # An address, just not a public one (a value that is no
                # address at all is no resolution).
                only_private = only_private or _is_ip(raw)
            return seed, ("set_aside" if only_private else None)

        async with await _client(source.integration_id) as client:
            answers = await asyncio.gather(*(_newest(client, seed) for seed in source.seed_values))
        failed = [seed for seed, answer in answers if answer == "failed"]
        # Refused by the key's rate limit, and not sent once it was hit.
        limited = [seed for seed, answer in answers if answer in ("rate_limited", "not_read")]
        set_aside = [seed for seed, answer in answers if answer == "set_aside"]
        resolved = [(seed, answer) for seed, answer in answers if isinstance(answer, tuple)]
        if not resolved and limited and not failed:
            return SourceOutcome(
                error_type=_status_error_type(429),
                detail=f"VirusTotal's rate limit (HTTP 429): {len(limited)} of {len(source.seed_values)} seeds not read",
                detail_code="source.http_status",
                detail_params={"status": 429},
            )
        if not resolved and (failed or limited):
            return SourceOutcome(
                error_type="unreachable",
                detail=f"VirusTotal answered for none of the {len(failed) + len(limited)} seeds",
            )
        by_ip: dict[str, list[str]] = {}
        for seed, (ip, _seen, _resolver) in resolved:
            by_ip.setdefault(ip, []).append(seed)
        # Most seeds first, then the order the seeds were given in.
        ranked = [ip for ip, _seeds in sorted(by_ip.items(), key=lambda kv: -len(kv[1]))]
        shared = [ip for ip in ranked if len(by_ip[ip]) >= SHARED_IP_MIN_SEEDS]
        pivots = (ranked if source.pivot_scope == "all" else shared)[: pivot_cap(source.pivot_scope)]
        # No step to pivot into (a built pack's pivot step switched off): the
        # seeds are mapped, no IP is hopped to. Same rule as `_goal_hops`.
        if not (source.hop_action or source.action == ACTION_MAP_INFRASTRUCTURE):
            pivots = []
        evidence = [
            Evidence(
                kind="url",
                label=f"{display_host(seed)}{SEED_IP_SEPARATOR}{ip}",
                href=gui_link("ip_addresses", ip),
                quote=passive_dns_quote(ascii_host(seed).lower(), ip, last_seen, resolver),
            )
            for seed, (ip, last_seen, resolver) in resolved
        ]
        detail = (
            f"{len(resolved)} of {len(source.seed_values)} seeds resolved to {len(by_ip)} IP(s), "
            f"{len(shared)} shared by {SHARED_IP_MIN_SEEDS} seeds or more; pivoting on {len(pivots)}"
        )
        if failed:
            detail += f"; VirusTotal did not answer for {len(failed)}"
        if limited:
            detail += f"; {len(limited)} not read: VirusTotal's rate limit (HTTP 429)"
        if set_aside:
            detail += f"; {len(set_aside)} resolved only to a non-public address, set aside"
        params: dict[str, int] = {
            "resolved": len(resolved),
            "seeds": len(source.seed_values),
            "ips": len(by_ip),
            "shared": len(shared),
            "pivoted": len(pivots),
        }
        # Said only when they happened, each by its own clause in the block
        # (`DETAIL_CODE_OPTIONAL_PARAMS`): the cause of a gap is shown, not
        # only its size.
        for name, seeds in (("set_aside", set_aside), ("not_read", limited), ("failed", failed)):
            if seeds:
                params[name] = len(seeds)
        return SourceOutcome(
            findings_count=len(resolved),
            evidence=tuple(evidence),
            # A seed VirusTotal did not answer for, or was not asked about,
            # is a gap in the map.
            partial=bool(failed or limited),
            detail=detail,
            detail_code="source.passive_dns_seeds",
            detail_params=params,
            leads=seed_ip_leads(source, pivots),
        )

    async def _query(source: SourceDefinition, subject_value: str, _asked: str) -> SourceOutcome:
        from app.integrations.providers.virustotal import VT_API, build_vt_headers
        from app.integrations.providers.virustotal._common import gui_link

        api_key = await load_key(source.integration_id, user_id)
        if api_key is None:
            return SourceOutcome(
                error_type="not_found",
                detail="no connected VirusTotal integration is available to you",
                detail_code="source.vt_unavailable",
                detail_params={},
            )

        if source.seed_values:
            return await _seeds_query(source, api_key)
        if "domain_list" in source.subject_types and source.subject is None:
            # A list subject's resolutions are its seeds': without them there
            # is nothing to ask, and the summary is not a host name.
            return SourceOutcome(
                error_type="invalid_response",
                detail="a list subject reached passive DNS without its domains",
            )

        value = source.query_value(subject_value).strip().lower()
        subject_is_ip = classify_subject(value) == "ip"
        collection = "ip_addresses" if subject_is_ip else "domains"
        max_pages = source.max_pages or (PASSIVE_DNS_FILTERED_MAX_PAGES if source.hostname_keywords else 1)

        records: list = []
        cursor: str | None = None
        # Whether VirusTotal said more exists after the last page read, even
        # through a `next` link this code cannot follow.
        more_listed = False
        pages = 0
        # A page that fails after the first one keeps what was already read:
        # the run reports `degraded` instead of throwing away good pages.
        cut_short = False

        async def _page(client: httpx.AsyncClient, params: dict) -> tuple[dict | None, SourceOutcome | None]:
            """One page: ``(payload, None)`` or ``(None, failure)``. A 429
            naming a short `Retry-After` is waited out once."""
            for attempt in (1, 2):
                try:
                    resp = await client.get(
                        f"{VT_API}/{collection}/{url_quote(value, safe='')}/resolutions",
                        headers=build_vt_headers(api_key),
                        params=params,
                        timeout=timeout,
                    )
                except (httpx.TimeoutException, TimeoutError):
                    return None, SourceOutcome(
                        error_type="timeout",
                        detail=f"no response in {timeout}s",
                        detail_code="source.timed_out",
                        detail_params={"seconds": timeout},
                    )
                except httpx.HTTPError as exc:
                    return None, SourceOutcome(
                        error_type="unreachable",
                        detail=_third_party_detail(format_exception_message(exc)),
                    )
                wait = _retry_after(resp) if resp.status_code == 429 else None
                if attempt == 1 and wait is not None and wait <= SEED_RETRY_AFTER_MAX:
                    await asyncio.sleep(wait)
                    continue
                break
            if resp.status_code >= 400:
                return None, SourceOutcome(
                    error_type=_status_error_type(resp.status_code),
                    detail=f"HTTP {resp.status_code}",
                    detail_code="source.http_status",
                    detail_params={"status": resp.status_code},
                )
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                return None, SourceOutcome(
                    error_type="invalid_response",
                    detail="VirusTotal answered with something that is not a JSON document",
                )
            return payload, None

        async with await _client(source.integration_id) as client:
            try:
                # Every page together, in this task: the deadline cancels the
                # request in flight and keeps the pages already read.
                async with asyncio.timeout(deadline):
                    while pages < max_pages:
                        params: dict = {"limit": PASSIVE_DNS_PAGE_SIZE}
                        if cursor:
                            params["cursor"] = cursor
                        payload, failure = await _page(client, params)
                        if failure is not None:
                            if pages == 0:
                                return failure
                            cut_short = True
                            break
                        page_records = payload.get("data")
                        records += page_records if isinstance(page_records, list) else []
                        pages += 1
                        cursor = _next_cursor(payload)
                        links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
                        more_listed = bool(cursor or links.get("next"))
                        if not cursor:
                            break
            except TimeoutError:
                if pages == 0:
                    return SourceOutcome(
                        error_type="timeout",
                        detail=f"VirusTotal was not read within {deadline}s",
                        detail_code="source.timed_out",
                        detail_params={"seconds": deadline},
                    )
                cut_short = True
        has_more = more_listed or cut_short

        resolutions: list[tuple[str, str, str | None, str | None]] = []
        seen: set[tuple[str, str]] = set()
        for record in records:
            attributes = record.get("attributes") if isinstance(record, dict) else None
            if not isinstance(attributes, dict):
                continue
            host = _MARKUP.sub("", str(attributes.get("host_name") or "")).strip().lower()[:253]
            ip = _MARKUP.sub("", str(attributes.get("ip_address") or "")).strip()[:64]
            # One site, one finding: its panel's host names are the same site
            # seen through the hosting, and the newest record (VirusTotal lists
            # newest first) is the one kept.
            if not host or not ip or (site_of(host), ip) in seen:
                continue
            seen.add((site_of(host), ip))
            resolver = _MARKUP.sub("", str(attributes.get("resolver") or "")).strip()[:80]
            resolutions.append((host, ip, _resolution_date(attributes.get("date")), resolver or None))

        keywords = HOSTNAME_KEYWORD_SETS.get(source.hostname_keywords) if source.hostname_keywords else None
        kept = [r for r in resolutions if keywords is None or keywords.matches(r[0])]
        # The most recent ones (VirusTotal lists newest first) are cited; the
        # count of matches stays the finding count.
        listed = kept[:PASSIVE_DNS_MAX_EVIDENCE]
        capped = len(listed) < len(kept)

        evidence = tuple(
            Evidence(
                kind="url",
                # The other end of the resolution: the next subject.
                label=display_host(site_of(host)) if subject_is_ip else ip,
                href=gui_link("domains", site_of(host)) if subject_is_ip else gui_link("ip_addresses", ip),
                quote=passive_dns_quote(host, ip, last_seen, resolver),
            )
            for host, ip, last_seen, resolver in listed
        )
        if keywords is not None:
            # Both facts when both hold: a filtered read that stopped before
            # VirusTotal's last page must not read as the whole shared IP.
            detail = f"{len(kept)} of {len(resolutions)} resolved sites match the keywords"
            detail_code = "source.passive_dns_filtered"
            if has_more:
                detail += "; VirusTotal holds more that were not read"
                detail_code = "source.passive_dns_filtered_more"
            detail_params: dict | None = {"kept": len(kept), "fetched": len(resolutions)}
            if capped:
                # Its own clause (`DETAIL_CODE_OPTIONAL_PARAMS`): a list cut
                # here never reads as every match.
                detail += f"; only the {len(listed)} most recent are shown"
                detail_params["shown"] = len(listed)
        elif has_more or capped:
            # Up to: malformed and repeated records are dropped from a page.
            # Either VirusTotal listed more than was read, or more was read
            # than is shown: in both cases it holds more than the list.
            limit = min(pages * PASSIVE_DNS_PAGE_SIZE, PASSIVE_DNS_MAX_EVIDENCE)
            detail = f"showing up to the {limit} most recent resolutions; VirusTotal holds more"
            detail_code = "source.passive_dns_more"
            detail_params = {"limit": limit}
        else:
            detail, detail_code, detail_params = None, None, None
        return SourceOutcome(
            findings_count=len(kept),
            evidence=evidence,
            partial=has_more or capped,
            detail=detail,
            detail_code=detail_code,
            detail_params=detail_params,
            # Hops are taken from what is cited, newest first.
            leads=_goal_hops(source, subject_is_ip, listed),
        )

    return _query


def _goal_hops(
    source: SourceDefinition,
    subject_is_ip: bool,
    kept: Sequence[tuple[str, str, str | None, str | None]],
) -> tuple[SourceDefinition, ...]:
    """The next hop of a goal plan, from what this resolution read found.

    Only for a source serving a goal-plan action, and newest first, because
    VirusTotal lists newest first and the network being mapped is the one in
    use now: the IP a domain last resolved to, then the sites that IP served
    most recently.
    """
    if not kept:
        return ()
    # A built pack names the action its hops serve (`hop_action`); the
    # built-in plan hops by its own action names.
    if not subject_is_ip and (source.hop_action or source.action == ACTION_MAP_INFRASTRUCTURE):
        return pivot_leads(source, kept[0][1])
    if subject_is_ip and (source.hop_action or source.action == ACTION_PIVOT_NEIGHBOURS):
        sites = list(dict.fromkeys(site_of(host) for host, _ip, _seen, _resolver in kept))
        return neighbour_leads(
            sites, knowledge=source.hop_knowledge, fingerprint=source.hop_fingerprint, action=source.hop_action
        )
    return ()
