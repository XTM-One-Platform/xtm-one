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

"""Platform Health OpenAEV checks (#101 S6, ``dev-docs/platform-health.md`` section 4.4).

Registered on the engine when this module is imported, one result per registered
OpenAEV (subject ``{"registration_id": ...}``); healthchecks one per type,
integrations one per injector, collector or executor:

==================================  ==========  ============  ==============================================
Check                               Severity    Category      Fails when
==================================  ==========  ============  ==============================================
``openaev.heartbeat``               critical    availability  no registration heartbeat for 15 minutes
``openaev.healthcheck``             warn/crit   availability  OpenAEV reports a failing healthcheck (ERROR critical)
``openaev.integration_silent``      warning     availability  an injector, collector or executor silent for 60 minutes (E)
``openaev.agents_offline``          warning     availability  a server is offline for over 24 hours (inventory)
==================================  ==========  ============  ==============================================

The heartbeat reads ``PlatformRegistration.is_healthy``. Every other check reads
the latest fresh snapshot (same rule as the OpenCTI checks,
:mod:`app.services.health.opencti_checks`): a release that sends none records
nothing beyond the heartbeat, and a key the snapshot does not carry records
nothing for its check; the findings already there stay as they are (#6611).

The thresholds marked (E) are the defaults of
:class:`app.services.health.settings.HealthOpenAEVThresholds`; an administrator
edits them in Settings > Platform Health and the next pass reads them (#101 S10b).

A multi-tenant OpenAEV sends its entries per tenant (#2992): ``tenant_id`` joins
the subject (one finding per tenant, kept across a rename) and the tenant name
is the ``tenant`` evidence value, the only one shown. A snapshot without tenant
reads as before, same subjects.

The agents check (#7380) takes its counts from the snapshot and its verdict from
the stored inventory (:mod:`app.services.health.openaev_agents`): only a server
warns, whatever the share of laptops switched off, and one finding names them
all. An inventory record names no tenant, so with several tenants the finding is
the platform's and says so, never one per tenant.

Same gate as the XTM One platform checks: XTM One modes only, AI switched off
included, no model call, never metered, no network.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.docs_links import docs_url
from app.services.health.engine import Check, CheckResult, Measure, close_out, register_check
from app.services.health.openaev_agents import OFFLINE_AFTER, OfflineAgents, read_offline_agents
from app.services.health.opencti_checks import _registrations, not_read, with_restart_grace
from app.services.health.platform_checks import PLATFORM_CHECK_INTERVAL, _platform_check
from app.services.health.settings import HealthOpenAEVThresholds, load_health_settings
from app.services.health.snapshots import tenant_evidence, tenant_subject

MODULE = "openaev"
PLATFORM_IDENTIFIER = "openaev"
#: The thresholds when none is stored (Settings > Platform Health, #101 S10b).
DEFAULTS = HealthOpenAEVThresholds()
DOC_LINK = docs_url("xtm-one/administer/platform-health")
SOURCE = "OpenAEV health snapshot"
#: The read tools this module's checker may call (``module_analyst.MODULE_CHECKER_TOOLS``).
CHECKER_TOOLS: tuple[str, ...] = (
    "search_openaev_exercises",
    "get_openaev_exercise",
    "search_openaev_scenarios",
    "search_openaev_findings",
    "search_openaev_assets",
    "search_openaev_asset_groups",
    # S15b-2c: module health reads of ``providers/openaev/health_reads.py``.
    "get_openaev_platform_health",
    "list_openaev_expectations_due",
    # S15b-2c2: data health and error rate of the same file.
    "get_openaev_data_health",
    "get_openaev_error_rate",
)

#: The most offline servers one finding names; its count holds them all.
MAX_NAMED_SERVERS = 10

Read = Callable[[Any, dict[str, Any] | None, datetime, HealthOpenAEVThresholds], list[CheckResult]]


def _result(
    check_id: str, severity: str, category: str, failing: bool, subject: dict[str, str], **kw: Any
) -> CheckResult:
    return CheckResult(
        check_id=check_id,
        module=MODULE,
        category=category,
        severity=severity,
        failing=failing,
        subject=subject,
        doc_link=DOC_LINK,
        **kw,
    )


def _subject(registration: Any) -> dict[str, str]:
    return {"registration_id": str(registration.id)}


def heartbeat(
    registration: Any, snapshot: dict[str, Any] | None, now: datetime, limits: HealthOpenAEVThresholds = DEFAULTS
) -> list[CheckResult]:
    last = registration.last_heartbeat_at
    return [
        _result(
            "openaev.heartbeat",
            "critical",
            "availability",
            not registration.is_healthy(now),
            _subject(registration),
            evidence={
                "values": {"status": registration.status, "last_heartbeat_at": last.isoformat() if last else None},
                "threshold": "15 minutes",
                "source": "platform registration",
            },
            recommendation=(
                "Check that OpenAEV is running and reaches XTM One (the XTM One URL and token on the "
                "OpenAEV side, PLATFORM_REGISTRATION_TOKEN here)."
            ),
        )
    ]


def healthcheck(
    registration: Any, snapshot: dict[str, Any] | None, now: datetime, limits: HealthOpenAEVThresholds = DEFAULTS
) -> list[CheckResult]:
    """One result per healthcheck type OpenAEV reports, its most severe status wins."""
    if snapshot is None or "healthchecks" not in snapshot:
        return [not_read("openaev.healthcheck", MODULE, registration)]
    by_type: dict[str, dict[str, int]] = {}
    for row in snapshot["healthchecks"]:
        counts = by_type.setdefault(row["type"], {})
        counts[row["status"]] = counts.get(row["status"], 0) + row["count"]
    return [
        _result(
            "openaev.healthcheck",
            "critical" if "ERROR" in counts else "warning",
            "availability",
            True,
            {**_subject(registration), "type": kind},
            evidence={"values": {"type": kind, **counts}, "source": SOURCE},
            measure=Measure(sum(counts.values())),
            recommendation=(
                "Open the scenarios and simulations OpenAEV flags for this check and fix the service, "
                "agent, collector or content it names."
            ),
        )
        for kind, counts in sorted(by_type.items())
    ]


def integration_silent(
    registration: Any, snapshot: dict[str, Any] | None, now: datetime, limits: HealthOpenAEVThresholds = DEFAULTS
) -> list[CheckResult]:
    if snapshot is None or "integrations" not in snapshot:
        return [not_read("openaev.integration_silent", MODULE, registration)]
    silent_after = timedelta(minutes=limits.integration_silent_minutes)
    results = []
    for integration in snapshot["integrations"]:
        subject = {**tenant_subject(integration), "integration_id": integration["id"]}
        if "updated_at" not in integration:
            results.append(not_read("openaev.integration_silent", MODULE, registration, **subject))
            continue
        updated = datetime.fromisoformat(integration["updated_at"])
        results.append(
            _result(
                "openaev.integration_silent",
                "warning",
                "availability",
                now - updated > silent_after,
                {**_subject(registration), **subject},
                evidence={
                    "values": {
                        **tenant_evidence(integration),
                        "name": integration["name"],
                        "kind": integration["kind"],
                        "updated_at": integration["updated_at"],
                    },
                    "threshold": f"{limits.integration_silent_minutes} minutes",
                    "source": SOURCE,
                },
                recommendation=f"Restart the {integration['kind']} or check its logs; it has stopped reporting.",
            )
        )
    return results


def _named(servers: Sequence[tuple[str, datetime]]) -> str:
    """The first servers with the day they were last seen, and how many more there are."""
    first = [f"{name} (last seen {seen:%Y-%m-%d %H:%M} UTC)" for name, seen in servers[:MAX_NAMED_SERVERS]]
    more = len(servers) - len(first)
    return ", ".join(first) + (f" and {more} more" if more else "")


def agents_offline(
    registration: Any,
    snapshot: dict[str, Any] | None,
    now: datetime,
    limits: HealthOpenAEVThresholds = DEFAULTS,
    offline: OfflineAgents | None = None,
) -> list[CheckResult]:
    """One result for the platform, or for its tenant when it has only one: the servers of *offline*, never a share."""
    agents = (snapshot or {}).get("agents") or {}
    tenants: list[dict[str, Any]] = list(agents.get("tenants") or [])
    if not tenants and ("total" not in agents or "offline" not in agents):
        return [not_read("openaev.agents_offline", MODULE, registration)]
    found = offline or OfflineAgents()
    if found.unread and not found.servers:
        # What was found before stays: a sync that failed is no proof that a server is back.
        return [not_read("openaev.agents_offline", MODULE, registration)]
    tenant = tenants[0] if len(tenants) == 1 else {}
    rows = tenants or [agents]
    values: dict[str, Any] = {
        **tenant_evidence(tenant),
        "total": sum(row["total"] for row in rows),
        "offline": sum(row["offline"] for row in rows),
    }
    recommendation = ""
    if found.servers:
        values |= {
            "servers_offline": len(found.servers),
            "servers": [
                {"name": name, "last_seen_at": seen.isoformat()} for name, seen in found.servers[:MAX_NAMED_SERVERS]
            ],
            "user_devices_offline": found.personal,
            "type_unknown_offline": found.unknown,
        }
        recommendation = (
            f"Start these servers, or restart the agent on them: {_named(found.servers)}. Simulations cannot run on "
            "them meanwhile. Tag a server that is gone for good as retired in the inventory."
        )
        if len(tenants) > 1:
            values["tenant_known"] = False
            recommendation += " The inventory does not say which OpenAEV tenant each one belongs to."
    return [
        _result(
            "openaev.agents_offline",
            "warning",
            "availability",
            bool(found.servers),
            {**_subject(registration), **tenant_subject(tenant)},
            evidence={
                "values": values,
                "threshold": int(OFFLINE_AFTER.total_seconds()),
                "source": "OpenAEV health snapshot and XTM One inventory",
            },
            measure=Measure(len(found.servers)),
            recommendation=recommendation,
        )
    ]


async def _agents_offline(db: AsyncSession, now: datetime) -> Read:
    """:func:`agents_offline` on what the inventory holds at *now*."""
    return partial(agents_offline, offline=await read_offline_agents(db, now))


def _check(
    check_id: str, read: Read, prepare: Callable[[AsyncSession, datetime], Awaitable[Read]] | None = None
) -> Callable[[AsyncSession, datetime], Awaitable[list[CheckResult]]]:
    """``read`` over every registered OpenAEV with the stored thresholds; a registration or subject gone is closed out.

    *prepare* gives the reader of one pass when it needs more than the registration and its snapshot.
    """

    async def run(db: AsyncSession, now: datetime) -> list[CheckResult]:
        limits = (await load_health_settings(db)).openaev
        results: list[CheckResult] = []
        registrations = await _registrations(db, now, PLATFORM_IDENTIFIER)
        reader = await prepare(db, now) if prepare and registrations else read
        for registration, snapshot in registrations:
            results.extend(reader(registration, snapshot, now, limits))
        results = await with_restart_grace(db, now, results, PLATFORM_IDENTIFIER)
        return results + await close_out(db, check_id, results)

    run.__name__ = read.__name__
    run.__doc__ = read.__doc__
    return run


for _check_id, _read, _prepare in (
    ("openaev.heartbeat", heartbeat, None),
    ("openaev.healthcheck", healthcheck, None),
    ("openaev.integration_silent", integration_silent, None),
    ("openaev.agents_offline", agents_offline, _agents_offline),
):
    register_check(
        Check(
            check_id=_check_id,
            module=MODULE,
            interval=PLATFORM_CHECK_INTERVAL,
            run=_platform_check(_check(_check_id, _read, _prepare)),
        )
    )
