# SPDX-License-Identifier: Apache-2.0

"""Prisma Cloud open alerts as CTEM signals (#3929, Prisma Cloud sources).

Prisma Cloud (CSPM) evaluates its policies on the cloud resources of the
onboarded accounts and raises one alert per resource that violates a policy. A
scheduled read (:func:`scheduled_pass`, every :data:`CADENCE_SECONDS`) asks each
connected Prisma Cloud integration for its open alerts of every age
(``POST /v2/alert``, time range ``to_now`` / ``EPOCH``, status ``open``) of the
policy types each source reads, mirroring the Wiz model of #3925:

- a ``network`` policy alert (a resource reachable from the internet, an
  exposed port, a permissive security group) is a path 5 signal
  (``new_exposure``, lens ``outside``, subject ``asset``);
- a ``config`` policy alert (a misconfigured resource) is a path 3 signal
  (``code_flaw``, lens ``inside``, subject ``asset``);
- a ``workload_vulnerability`` policy alert (a vulnerable package on a host,
  image or function Prisma Cloud scans) is a path 1 signal
  (``new_vulnerability``, lens ``inside``, subject ``asset``).

The same read asks the Code Security periodic scan for its open secrets
(``POST /code/api/v2/code-issues/branch_scan``, category ``Secrets``, status
``Error``): each one is a path 10 signal (``credential_leak``, lens ``world``,
subject ``code``) on its repository, keyed on the violation and the file; the
secret itself is never read (the scan answers the policy, the file and the
repository only) and the intake masks the evidence of a leak anyway.

Each alert is keyed ``<path>|<cloud account id>:<alert id>`` and recorded
through :func:`ctem_code_findings.record_findings`; the evidence names the
policy, its severity and type, the resource (id, name, type, region, cloud) and
writes the resource id, its RRN and name to ``evidence.assets`` so the scope gate
resolves it against the Prisma Cloud inventory. An alert a cloud account read
whole no longer lists (resolved, dismissed or snoozed in Prisma Cloud) closes
its case members; a read that fails or is cut records and closes nothing.

The sources are ``prisma_cloud:sync`` on paths 1, 3, 5 and 10 of the signal
sources dialog, all off by default (#2436: new sources that mirror no default-on one);
an administrator includes them, or takes one integration off them, there. Never
on copilot. Read-only: nothing is written to Prisma Cloud.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.ctem_code_findings import FindingSpec
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PROVIDER = "prisma_cloud"
#: The kind of the sources on the drawer: ``prisma_cloud:sync``.
SOURCE_KIND = "sync"
SUBJECT_KIND = "asset"
#: The Prisma Cloud policy type each path reads, with its lens.
PATH_POLICY_TYPES: dict[str, tuple[str, str]] = {
    "new_exposure": ("network", "outside"),
    "code_flaw": ("config", "inside"),
    "new_vulnerability": ("workload_vulnerability", "inside"),
}
#: The path the Code Security open secrets are recorded on (lens ``world``, subject ``code``).
SECRETS_PATH = "credential_leak"
#: Every path the read serves, in the order it reads them.
PATHS: tuple[str, ...] = (*PATH_POLICY_TYPES, SECRETS_PATH)
#: The group the open secrets are read whole in: a clean scan closes every secret it opened.
#: :func:`sync` scopes it to the integration that read it (:func:`scope_secrets`).
SECRETS_GROUP = f"{SECRETS_PATH}|code"


def secrets_group(integration_id: str) -> str:
    """The secrets group of one integration: two tenants never close each other's secrets."""
    return f"{SECRETS_GROUP}-{integration_id.replace(':', '_')}"


def scope_secrets(groups: Mapping[str, list[dict[str, Any]]], integration_id: str) -> dict[str, list[dict[str, Any]]]:
    """The secrets of a read re-keyed on *integration_id*, group and external ids alike (pure)."""
    scoped = secrets_group(integration_id)
    out: dict[str, list[dict[str, Any]]] = {}
    for group, items in groups.items():
        if group != SECRETS_GROUP:
            out[group] = list(items)
            continue
        out[scoped] = [
            {**item, "external_id": scoped + _text(item.get("external_id"))[len(SECRETS_GROUP) :]}
            if _text(item.get("external_id")).startswith(f"{SECRETS_GROUP}:")
            else dict(item)
            for item in items
        ]
    return out


PAGE_SIZE = 1000
#: Pages read at most per policy type: past it the read is cut and records and closes nothing.
MAX_PAGES = 20
_SUMMARY_CAP = 300


@dataclass
class PrismaRead:
    """What one Prisma Cloud read answers: per path, per group key read whole, the open findings."""

    findings: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def group_key(path: str, account_id: str) -> str:
    """The group an alert is read whole in: its path and its cloud account (no ``:``, the key separator)."""
    return f"{path}|{account_id.replace(':', '_') or 'unknown'}"


def account_ids(body: Any) -> list[str]:
    """The ids of the cloud accounts ``GET /cloud/name`` answers (pure)."""
    rows = body if isinstance(body, list) else []
    return [i for r in rows if (i := _text(_mapping(r).get("id")))]


def alert_finding(path: str, alert: Mapping[str, Any]) -> dict[str, Any] | None:
    """The finding of one open Prisma Cloud alert (pure), ``None`` without its id or for one not open."""
    alert_id = _text(alert.get("id"))
    if not alert_id or path not in PATH_POLICY_TYPES or _text(alert.get("status")).lower() not in ("", "open"):
        return None
    policy = _mapping(alert.get("policy"))
    resource = _mapping(alert.get("resource"))
    account_id = _text(resource.get("accountId"))
    return {
        "external_id": f"{group_key(path, account_id)}:{alert_id}",
        "alert_id": alert_id,
        "policy_id": _text(policy.get("policyId") or alert.get("policyId")),
        "policy_name": _text(policy.get("name")),
        "policy_type": _text(policy.get("policyType")).lower(),
        "severity": _text(policy.get("severity")).lower(),
        "resource_id": _text(resource.get("id")),
        "resource_name": _text(resource.get("name")),
        "resource_type": _text(resource.get("resourceType")),
        "rrn": _text(resource.get("rrn")),
        "cloud_type": _text(resource.get("cloudType")).lower(),
        "account": _text(resource.get("account")),
        "account_id": account_id,
        "region": _text(resource.get("region")),
    }


def alert_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of one Prisma Cloud finding (pure), ``None`` without its key."""
    external_id = _text(finding.get("external_id"))
    if not external_id:
        return None
    resource = _text(finding.get("resource_name")) or _text(finding.get("resource_id"))
    policy = _text(finding.get("policy_name"))
    evidence: dict[str, Any] = {"event": "prisma_cloud_alert"}
    facts = {
        "alert_id": _text(finding.get("alert_id")),
        "policy_id": _text(finding.get("policy_id")),
        "summary": policy[:_SUMMARY_CAP],
        "policy_type": _text(finding.get("policy_type")),
        "severity": _text(finding.get("severity")),
        "resource_type": _text(finding.get("resource_type")),
        "cloudPlatform": _text(finding.get("cloud_type")),
        "cloud_account": _text(finding.get("account")),
        "subscriptionExternalId": _text(finding.get("account_id")),
        "region": _text(finding.get("region")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    assets = [_text(finding.get(k)) for k in ("resource_id", "rrn", "resource_name")]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    ref = resource or policy or f"prisma cloud alert {external_id}"
    label = f"{policy} on {resource}" if policy and resource else ref
    return {"external_id": external_id, "ref": ref[:_SUMMARY_CAP], "label": label[:_SUMMARY_CAP], "evidence": evidence}


def secret_finding(issue: Mapping[str, Any]) -> dict[str, Any] | None:
    """The finding of one open Code Security secret (pure), ``None`` without its violation or not open."""
    violation = _text(issue.get("violationId") or issue.get("policy"))
    status = _text(issue.get("status") or issue.get("checkStatus")).lower()
    if not violation or status not in ("", "error", "open"):
        return None
    resource = _text(issue.get("resourceUuid") or issue.get("resourceName"))
    repository = _text(issue.get("repository"))
    key = "|".join(p.replace(":", "_") for p in (violation, repository, resource) if p)
    return {
        "external_id": f"{SECRETS_GROUP}:{key}",
        "violation_id": violation,
        "policy": _text(issue.get("policy")),
        "severity": _text(issue.get("severity")).lower(),
        "repository": repository,
        "file": _text(issue.get("resourceName")),
        "first_detected": _text(issue.get("firstDetected")),
    }


def secret_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 10 signal of one Code Security secret (pure): its repository is the asset, never the secret."""
    external_id = _text(finding.get("external_id"))
    if not external_id:
        return None
    repository = _text(finding.get("repository"))
    policy = _text(finding.get("policy")) or _text(finding.get("violation_id"))
    evidence: dict[str, Any] = {"event": "prisma_cloud_secret"}
    facts = {
        "violation_id": _text(finding.get("violation_id")),
        "summary": policy[:_SUMMARY_CAP],
        "severity": _text(finding.get("severity")),
        "repository": repository,
        "file_path": _text(finding.get("file")),
        "first_seen": _text(finding.get("first_detected")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    evidence["assets"] = [repository] if repository else []
    ref = repository or policy or f"prisma cloud secret {external_id}"
    label = f"{policy} in {repository}" if policy and repository else ref
    return {"external_id": external_id, "ref": ref[:_SUMMARY_CAP], "label": label[:_SUMMARY_CAP], "evidence": evidence}


#: Per path, the spec its findings are recorded with: provider ``prisma_cloud``, source ``sync``; an alert
#: is on the cloud resource (subject ``asset``), a secret on its repository (subject ``code``, lens ``world``).
SPECS: dict[str, FindingSpec] = {
    **{
        path: FindingSpec(PROVIDER, path, lens, SUBJECT_KIND, alert_signal_fields, source_kind=SOURCE_KIND)
        for path, (_type, lens) in PATH_POLICY_TYPES.items()
    },
    SECRETS_PATH: FindingSpec(PROVIDER, SECRETS_PATH, "world", "code", secret_signal_fields, source_kind=SOURCE_KIND),
}


def alert_query(policy_type: str, page_token: str = "") -> dict[str, Any]:
    """The ``POST /v2/alert`` body of the open alerts of one policy type, of every age (pure)."""
    body: dict[str, Any] = {
        "detailed": True,
        "limit": PAGE_SIZE,
        "timeRange": {"type": "to_now", "value": "EPOCH"},
        "filters": [
            {"name": "alert.status", "operator": "=", "value": "open"},
            {"name": "policy.type", "operator": "=", "value": policy_type},
        ],
    }
    if page_token:
        body["pageToken"] = page_token
    return body


def secrets_query(offset: int = 0) -> dict[str, Any]:
    """The ``POST /code/api/v2/code-issues/branch_scan`` body of the open secrets, one page (pure)."""
    return {"filters": {"codeCategories": ["Secrets"], "checkStatus": "Error"}, "limit": PAGE_SIZE, "offset": offset}


async def read_alerts(token: str, paths: tuple[str, ...], *, client: Any = None) -> PrismaRead:
    """The open alerts of *paths* the integration reaches (``api_url||access_key_id||secret_key``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import (TRANSIENT_RETRY_STATUSES,
                                       parse_compound_token, safe_request)
    from app.integrations.providers.prisma_cloud import (build_prisma_headers,
                                                         prisma_api_url,
                                                         request_prisma_token)

    result = PrismaRead()
    raw_url, access_key_id, secret_key = (p.strip() for p in parse_compound_token(token or "", 3, greedy_last=True))
    if not (access_key_id and secret_key):
        result.errors.append("Prisma Cloud: no access key")
        return result
    api = prisma_api_url(raw_url)
    try:
        jwt, login_error = await request_prisma_token(api, access_key_id, secret_key)
        if not jwt:
            result.errors.append(f"Prisma Cloud: login failed ({login_error})")
            return result
        headers = build_prisma_headers(jwt)
        own = client is None
        http = client or egress_client(timeout=60)
        if own:
            http = await http.__aenter__()
        try:
            # The cloud accounts the key reaches: one read whole with no open alert left closes what it opened.
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/cloud/name",
                "Prisma Cloud",
                "list cloud accounts",
                headers=headers,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
            if err or resp is None:
                result.errors.append(err or "Prisma Cloud: cloud accounts unread")
                return result
            accounts = account_ids(resp.json())
            for path in paths:
                if path == SECRETS_PATH:
                    secrets, secrets_error = await _read_secrets(http, api, headers)
                    if secrets_error:
                        result.errors.append(secrets_error)
                    else:
                        result.findings[path] = {SECRETS_GROUP: secrets}
                    continue
                policy_type = PATH_POLICY_TYPES[path][0]
                groups: dict[str, list[dict[str, Any]]] = {group_key(path, a): [] for a in accounts}
                page_token, whole = "", False
                for _page in range(MAX_PAGES):
                    resp, err = await safe_request(
                        http,
                        "post",
                        f"{api}/v2/alert",
                        "Prisma Cloud",
                        f"list {policy_type} alerts",
                        headers=headers,
                        json=alert_query(policy_type, page_token),
                        retry_statuses=TRANSIENT_RETRY_STATUSES,
                    )
                    if err or resp is None:
                        result.errors.append(err or f"Prisma Cloud: {policy_type} alerts unread")
                        break
                    body = _mapping(resp.json())
                    for alert in body.get("items") or []:
                        found = alert_finding(path, _mapping(alert))
                        if found is not None:
                            account = found["external_id"].split(":", 1)[0]
                            groups.setdefault(account, []).append(found)
                    page_token = _text(body.get("nextPageToken"))
                    if not page_token:
                        whole = True
                        break
                else:
                    result.errors.append(f"Prisma Cloud: {policy_type} alerts cut at {MAX_PAGES} pages")
                if whole:
                    result.findings[path] = groups
        finally:
            if own:
                await http.__aexit__(None, None, None)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Prisma Cloud alerts read failed: %s", type(exc).__name__)
        result.errors.append(f"Prisma Cloud: {type(exc).__name__}")
        result.findings = {}
        return result


async def _read_secrets(http: Any, api: str, headers: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    """The open Code Security secrets, read whole, or the error that cut the read (nothing is kept then)."""
    from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request

    found: list[dict[str, Any]] = []
    for page in range(MAX_PAGES):
        resp, err = await safe_request(
            http,
            "post",
            f"{api}/code/api/v2/code-issues/branch_scan",
            "Prisma Cloud",
            "list open secrets",
            headers=headers,
            json=secrets_query(page * PAGE_SIZE),
            retry_statuses=TRANSIENT_RETRY_STATUSES,
        )
        if err or resp is None:
            return [], err or "Prisma Cloud: secrets unread"
        body = _mapping(resp.json())
        found.extend(f for issue in body.get("data") or [] if (f := secret_finding(_mapping(issue))) is not None)
        if not body.get("hasNext"):
            return found, ""
    return [], f"Prisma Cloud: secrets cut at {MAX_PAGES} pages"


Reader = Callable[[str, tuple[str, ...]], Awaitable[PrismaRead]]


async def sync(
    db: AsyncSession, organization_id: uuid.UUID, paths: tuple[str, ...], *, reader: Reader = read_alerts
) -> dict[str, int]:
    """Read every connected Prisma Cloud integration the sources keep and record its open alerts. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import (excluded_integrations,
                                                  integration_excluded,
                                                  platform_connected_ids)
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    if not paths:
        return counts
    connected = await platform_connected_ids(db, (PROVIDER,))
    # #2736: an integration taken off ``prisma_cloud:sync`` in the drawer is never read nor recorded.
    taken_off = await excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(PROVIDER) or set()):
        if integration_excluded(taken_off, PROVIDER, SOURCE_KIND, "", integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, PROVIDER, user_id=owner, integ=integration)
        if not token:
            counts["failed"] += 1
            continue
        read = await reader(str(token).strip(), paths)
        if read.errors:
            logger.info("CTEM Prisma Cloud alerts partly unread on %s: %s", integration_id, read.errors[:3])
            counts["failed"] += 1
        for path, groups in read.findings.items():
            if not groups:
                continue
            if path == SECRETS_PATH:
                groups = scope_secrets(groups, integration_id)
            done = await ctem_code_findings.record_findings(
                db, groups, organization_id=organization_id, spec=SPECS[path]
            )
            await db.commit()
            counts["recorded"] += done["recorded"]
            counts["closed"] += done["closed"]
    return counts


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_SECONDS = 6 * 3600
_SLOT_KEY = "ctem:prisma-cloud-alerts-sync"
_RUNNING: set[asyncio.Task[Any]] = set()
_TASK_NAME = "ctem-prisma-cloud-alerts-sync"


async def _take_slot(seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY, "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def paths_on() -> tuple[str, ...]:
    """The paths whose ``prisma_cloud:sync`` source is included (all off by default)."""
    from app.core.database import async_session
    from app.services.ctem_signal_sources import (cached_exclusions,
                                                  excluded_sources,
                                                  is_excluded,
                                                  remember_exclusions)
    from app.services.organizations import get_primary

    cached = cached_exclusions()
    if cached is None:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return ()
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return tuple(p for p in PATHS if not is_excluded(excluded, p, PROVIDER, SOURCE_KIND))


async def _run(paths: tuple[str, ...]) -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync(db, primary.id, paths)
        logger.info("CTEM Prisma Cloud alerts sync: %s", counts)
    except Exception:
        logger.warning("CTEM Prisma Cloud alerts sync failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start, detached, the Prisma Cloud alerts read when a source is on and the slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    if any(t.get_name() == _TASK_NAME and not t.done() for t in _RUNNING):
        return False
    paths = await paths_on()
    if not paths:
        return False
    if not await _take_slot(CADENCE_SECONDS):
        return False
    task = asyncio.create_task(_run(paths), name=_TASK_NAME)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return True
