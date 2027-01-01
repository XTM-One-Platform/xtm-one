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

"""Platform Health XTM One platform checks (#101 S4a, ``dev-docs/platform-health.md`` section 4.2).

The configuration checks of the XTM One platform itself, registered on the
engine when this module is imported:

=================================  ==========  =============  ==============================================
Check                              Severity    Category       Fails when
=================================  ==========  =============  ==============================================
``xtm_one.registration_token``     critical    security       ``PLATFORM_REGISTRATION_TOKEN`` is the published default
``xtm_one.licence``                critical    licence        a Filigran licence is installed and refused
``xtm_one.licence_expiry``         warning     licence        the validated Filigran licence expires within 30 days
``xtm_one.smtp``                   info        configuration  no SMTP host is configured
``xtm_one.hub_registration``       info        configuration  XTM Hub is not registered, or its registration is not fine
``xtm_one.integration_broken``     warning     availability   a company-managed integration is in error, to re-authorize, or failing its test
``xtm_one.mcp_server_broken``      warning     availability   an enabled company-managed MCP server's OAuth refresh failed
``xtm_one.kb_indexing_stalled``    warning     performance    a knowledge base has documents processing for over 1 hour
``xtm_one.kb_stale_embeddings``    warning     configuration  a knowledge base was embedded with another model than the platform's
``xtm_one.default_model``          critical    configuration  no default model is set, so agents without a model of their own cannot run
``xtm_one.embedding_model``        critical    configuration  no embedding model is set, so knowledge bases cannot index or search
``xtm_one.quota_near_ceiling``     warning     capacity       a platform-wide agentic ceiling is over 90 % used in its current period
``xtm_one.dependency_unreachable`` critical    availability   Redis or the object storage does not answer its probe within 4 s
``xtm_one.trace_backlog``          warning     capacity       over 1,000 traces wait in the tracing overflow queue
``xtm_one.worker_absent``          critical    availability   no worker says it is running, so queued runs, renders and indexing wait
``xtm_one.worker_saturated``       warning     capacity       a worker is there but its event loop runs 1 s or more late (#6288)
``xtm_one.provider_error_rate``    warning     availability   over 5 % of a model's traces of the last hour failed (20 traces at least)
``xtm_one.maintenance_stalled``    warning     availability   the hourly maintenance (retention sweeps, purges) has not completed in two hours
``xtm_one.version_behind``         info/warn   configuration  a newer XTM One release is published (two or more: warning), read daily
``xtm_one.certificate_expiry``     warning     security       the TLS certificate of the public URL expires within 21 days or is refused, read daily
``xtm_one.ticketing_target``       warning     configuration  the CTEM ticketing project is missing or the integration may not create in it, read hourly
``xtm_one.ctem_source_unresolved`` warning     availability   half or more of one source's asset-naming CTEM signals of 24 h (5 at least) resolve to no asset (#5579, #6334)
``xtm_one.ctem_reader_missing`` warning    configuration  CTEM signals wait because no account can read the connected OpenCTI (#7323)
``xtm_one.worker_restarts``        warning     availability   more than 3 worker starts in an hour, or one after a stop without shutdown (OOMKilled) (#5703)
``xtm_one.assignment_dispatch_lag`` warning    capacity       the oldest queued assignment run waits more than 10 minutes (#5703)
``xtm_one.worker_memory_high``     warning     capacity       a worker's working set stays at or above 80 % of its limit for 10 minutes (#5738)
``xtm_one.runs_lost_unstarted``    warning     availability   a run of the last day lost its trigger: never started, or lost to restarts, never re-run (#5738)
=================================  ==========  =============  ==============================================

The per-subject checks answer one result per subject (an integration, a server, a
knowledge base) and close out the open findings whose subject they no longer
read (:func:`app.services.health.engine.close_out`), so fixing or deleting the
subject resolves its finding.

**Mode gate** (section 1.1): XTM One platform health is domain content. It
runs in the XTM One modes (``xtm_one`` and ``ai_disabled``) and records nothing
in the Copilot modes (``settings.is_copilot_like``), so no XTM One finding ever exists there.
Unlike the agent checks it does not read the AI switch: these reads run with AI
switched off too (``ai_disabled``). Each check reads a setting or one row,
calls no model and is never metered; only the two daily checks below and the
hourly ticketing target check reach the network.

The quota check reads the counters the gates read and moves none of them.

The dependency probe is the readiness probe of ``/health/ready`` (a Redis
``PING``, the bucket of the object storage), each bounded by
:data:`PROBE_TIMEOUT_SECONDS`; PostgreSQL needs no probe, the pass itself runs
on it. The trace backlog reads the length of the tracing overflow list.

The worker check reads the presence every worker publishes in Redis
(:mod:`app.services.worker_presence`); an unreadable Redis records nothing, that
is the dependency finding. The provider check counts the traces of the last
:data:`PROVIDER_ERROR_WINDOW` per model in PostgreSQL (every trace store writes
there), one finding per model, closed out when the model no longer fails.

The two daily checks (:data:`DAILY_CHECK_INTERVAL`) are the only ones that
leave the platform: the version check reads the public release list of
:data:`RELEASES_URL` and the certificate check opens a TLS handshake with the
host of ``FRONTEND_URL`` (verified as ``web_fetch`` verifies, administrator
trusted certificates included). A read that cannot reach its source (an
air-gapped platform, a URL the backend cannot resolve) records nothing.

The sandbox create latency needs a store every process writes (the
``xtmone_sandbox_create_seconds`` histogram is per process) and follows in a
later slice; the security audit stays its own page.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.docs_links import docs_url
from app.services.health.engine import (
    Check,
    CheckResult,
    Measure,
    apply_grace,
    close_out,
    in_startup_grace,
    register_check,
)

MODULE = "xtm_one"
#: The security option that switches the version check on (#7563).
VERSION_CHECK_OPTION = "version_check_enabled"
#: How often the platform checks run (section 3, "Scheduling": aligned on the registration heartbeat).
PLATFORM_CHECK_INTERVAL = timedelta(minutes=5)
#: A validated licence expiring sooner than this raises a warning.
LICENCE_EXPIRY_WARNING = timedelta(days=30)
#: Documents processing for longer than this mean a stalled indexing worker.
KB_STALLED_AFTER = timedelta(hours=1)
#: The integration states that stop its tools (as the agent check reads them).
BROKEN_INTEGRATION_STATUSES = frozenset({"error", "reauthorize"})
#: A platform-wide agentic ceiling used past this share of its period raises a warning.
QUOTA_WARNING_RATIO = 0.9
#: A dependency probe slower than this counts as unreachable (the readiness probe's bound).
PROBE_TIMEOUT_SECONDS = 4.0
#: Traces waiting in the tracing overflow list past this count raise a warning.
TRACE_BACKLOG_WARNING = 1000
#: The window the provider error rate is read over.
PROVIDER_ERROR_WINDOW = timedelta(hours=1)
#: A model whose failed share of its traces in the window passes this raises a warning.
PROVIDER_ERROR_RATIO = 0.05
#: Fewer traces than this in the window are too few to judge a model.
PROVIDER_MIN_TRACES = 20
#: How often the slow checks run (section 3, "Scheduling": version behind, certificate expiry).
DAILY_CHECK_INTERVAL = timedelta(days=1)
#: How often the declared CTEM ticketing target is read on its system (#2887).
TICKETING_CHECK_INTERVAL = timedelta(hours=1)
#: The window a CTEM source's unresolved share is read over (#5579).
UNRESOLVED_SOURCE_WINDOW = timedelta(hours=24)
#: A source whose signals of the window resolve to no asset at this share or more raises a warning (#5579).
UNRESOLVED_SOURCE_RATIO = 0.5
#: Fewer signals than this in the window are too few to judge a source.
UNRESOLVED_SOURCE_MIN_SIGNALS = 5
#: #7323: where an account that can read OpenCTI is chosen.
CTEM_OPENCTI_NO_ACCOUNT_RECOMMENDATION = (
    "Open CTEM > Signals > Configuration > Sources. Give the Run as user of the OpenCTI source an OpenCTI account "
    "that can read its knowledge, or choose another user. The waiting signals are then decided on their own."
)
#: #6334: the causes the unresolved-source check can tell, and nothing else.
CTEM_SOURCE_UNRESOLVED_RECOMMENDATION = (
    "Open CTEM > Signals filtered on this source and read the signals that name an asset: the source names "
    "its assets by an id the inventory does not know, or the asset sync that brings them in has not run."
)
#: The public release list of XTM One the version check reads.
RELEASES_URL = "https://api.github.com/repos/XTM-One-Platform/xtm-one/releases"
#: Newer releases from which being behind is a warning (one newer release is info).
VERSION_BEHIND_WARNING = 2
#: A certificate of the public URL expiring sooner than this raises a warning.
CERTIFICATE_EXPIRY_WARNING = timedelta(days=21)
#: The dependencies probed, in the order findings are recorded.
PROBED_DEPENDENCIES = ("redis", "object_storage")
#: Where a finding of these checks is explained.
DOC_LINK = docs_url("xtm-one/administer/platform-health")

PlatformRead = Callable[[AsyncSession, datetime], Awaitable[list[CheckResult]]]


def _result(
    check_id: str, severity: str, category: str, failing: bool, subject: dict[str, str] | None = None, **kw: Any
) -> CheckResult:
    return CheckResult(
        check_id=check_id,
        module=MODULE,
        category=category,
        severity=severity,
        failing=failing,
        subject=subject or {},
        doc_link=DOC_LINK,
        **kw,
    )


def _platform_check(read: PlatformRead) -> Callable[[AsyncSession, datetime], Awaitable[list[CheckResult]]]:
    """Run ``read`` in the XTM One modes only (section 1.1); Copilot mode records nothing."""

    async def run(db: AsyncSession, now: datetime) -> list[CheckResult]:
        from app.core.config import settings

        if settings.is_copilot_like:
            return []
        results = list(await read(db, now))
        if in_startup_grace(now):
            # XTM One just started: workers and dependencies still boot (#958).
            return apply_grace(results, lambda r: r.module == MODULE)
        return results

    run.__name__ = read.__name__
    run.__doc__ = read.__doc__
    return run


async def registration_token(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """``PLATFORM_REGISTRATION_TOKEN`` is the public default value, which authenticates nobody."""
    from app.core.registration_token import registration_token_state

    state = registration_token_state()
    return [
        _result(
            "xtm_one.registration_token",
            "critical",
            "security",
            state == "published_default",
            evidence={"values": {"state": state}, "source": "registration_token_state"},
            recommendation=(
                "Set PLATFORM_REGISTRATION_TOKEN to a random secret here and on every connected "
                "OpenCTI, OpenAEV or OpenCRQ platform, then restart them."
            ),
        )
    ]


async def _licence(db: AsyncSession) -> tuple[bool, Any]:
    """``(a licence is installed, its decoded info)`` for the Filigran licence of this platform."""
    from app.core.config import settings
    from app.models.platform_settings import PlatformSettings
    from app.services.xtm_license import resolve_xtm_license

    ps = (
        await db.execute(
            select(PlatformSettings).order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc()).limit(1)
        )
    ).scalar_one_or_none()
    installed = bool(settings.enterprise_license or (ps.enterprise_license if ps else None))
    return installed, resolve_xtm_license(ps)


async def licence(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A Filigran licence is installed and refused (no licence installed passes: Community Edition)."""
    installed, info = await _licence(db)
    refused = installed and not info.license_validated
    return [
        _result(
            "xtm_one.licence",
            "critical",
            "licence",
            refused,
            evidence={
                "values": {"installed": installed, "validated": bool(info.license_validated)},
                "reason": info.license_refusal_reason if refused else "",
            },
            recommendation="Install a valid Filigran licence in Administration > Filigran Experience, or contact Filigran.",
        )
    ]


async def licence_expiry(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """The validated Filigran licence expires within :data:`LICENCE_EXPIRY_WARNING`."""
    _installed, info = await _licence(db)
    if not info.license_validated:
        return [
            _result("xtm_one.licence_expiry", "warning", "licence", False, evidence={"values": {"validated": False}})
        ]
    expires = info.license_expiration_date
    left = expires - now
    return [
        _result(
            "xtm_one.licence_expiry",
            "warning",
            "licence",
            left < LICENCE_EXPIRY_WARNING,
            evidence={
                "values": {"expires": expires.isoformat(), "days_left": max(0, left.days)},
                "threshold": f"{LICENCE_EXPIRY_WARNING.days} days",
            },
            recommendation="Renew the Filigran licence before it expires.",
        )
    ]


async def smtp(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """No SMTP host is configured: no email leaves the platform (alerts, invitations, digests)."""
    from app.services.email import is_email_configured

    configured = is_email_configured()
    return [
        _result(
            "xtm_one.smtp",
            "info",
            "configuration",
            not configured,
            evidence={"values": {"configured": configured}, "source": "SMTP_HOSTNAME"},
            recommendation="Set SMTP_HOSTNAME and its credentials so the platform can send email.",
        )
    ]


async def hub_registration(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """XTM Hub is not registered, or its registration lost connectivity or needs registering again."""
    from app.models.xtm_hub_registration import STATUS_REGISTERED, XtmHubRegistration

    status = (await db.execute(select(XtmHubRegistration.status).limit(1))).scalar_one_or_none()
    return [
        _result(
            "xtm_one.hub_registration",
            "info",
            "configuration",
            status != STATUS_REGISTERED,
            evidence={"values": {"status": status or "unregistered"}},
            recommendation="Register this platform with XTM Hub from Settings, or register it again.",
        )
    ]


async def integration_broken(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A company-managed integration is in error, to re-authorize, or failed its last connection test."""
    from app.models.integration import Integration

    rows = (
        await db.execute(
            select(Integration.id, Integration.provider, Integration.status, Integration.connection_test_status).where(
                # access_restricted: bypass - an administrator health signal on every company-managed
                # integration, read for no acting user; lists nothing to a caller.
                Integration.is_company_managed.is_(True)
            )
        )
    ).all()
    results = [
        _result(
            "xtm_one.integration_broken",
            "warning",
            "availability",
            status in BROKEN_INTEGRATION_STATUSES or tested == "error",
            subject={"integration_id": str(iid)},
            evidence={"values": {"provider": provider, "status": status, "connection_test": tested}},
            recommendation="Re-authorize the integration or fix its credentials, then test its connection.",
        )
        for iid, provider, status, tested in rows
    ]
    return results + await close_out(db, "xtm_one.integration_broken", results)


async def mcp_server_broken(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """An enabled company-managed MCP server's OAuth token refresh failed (``oauth_status`` error)."""
    from app.models.mcp_server import MCPServer

    rows = (
        await db.execute(
            select(MCPServer.id, MCPServer.oauth_status).where(
                MCPServer.is_company_managed.is_(True), MCPServer.enabled.is_(True)
            )
        )
    ).all()
    results = [
        _result(
            "xtm_one.mcp_server_broken",
            "warning",
            "availability",
            oauth_status == "error",
            subject={"mcp_server_id": str(sid)},
            evidence={"values": {"oauth_status": oauth_status}},
            recommendation="Connect the MCP server again so its OAuth token is renewed.",
        )
        for sid, oauth_status in rows
    ]
    return results + await close_out(db, "xtm_one.mcp_server_broken", results)


#: How long a distribution destination may go without a good push, by its sync's frequency, before it lags.
DISTRIBUTION_LAG = {"hourly": timedelta(hours=3), "daily": timedelta(days=2), "weekly": timedelta(days=8)}


def distribution_lagging(view: dict[str, Any], frequency: str, now: datetime) -> bool:
    """Whether a destination went longer than its frequency's limit without a good push.

    The lag runs from the last good push; a destination with no good push yet (a sync that last ran
    before the run record existed, or one whose findings were just switched on) is measured from its
    last run instead, so it is never flagged before the limit has passed (review on #4740).
    """
    if view["state"] == "never_run":
        return False
    reference = view["last_success_at"] or view["last_run_at"]
    if not reference:
        return False
    limit = DISTRIBUTION_LAG.get(frequency, DISTRIBUTION_LAG["daily"])
    return now - datetime.fromisoformat(reference) > limit


def distribution_cause(view: dict[str, Any], lagging: bool) -> str:
    """Why a destination fails, as its evidence states it (UX round 1 B2 on #4740: never a bare "ok" on a failing row).

    One of error, paused, rejected, lagging, then the view's own state (ok, never_run, not_supported).
    """
    if view["state"] == "error" or (view.get("deletions") or {}).get("refused"):
        return "error"
    if view["paused_reason"]:
        return "paused"
    if view["rejected"] > 0:
        return "rejected"
    if lagging and view["state"] != "not_supported":
        return "lagging"
    return str(view["state"])


async def distribution_destination(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """An exposure findings destination (#4645) failed its last push, had findings rejected or lags.

    One result per outbound sync that carries findings (:func:`exposure_distribution.is_destination`). A
    module that lacks the push is never failing: the admin view says "Module does not support this push yet".
    """
    from app.models.organization_profile import OrganizationContextSync
    from app.services import exposure_distribution as distribution
    from app.services.inventory.outbound_opencti import refused_text

    syncs = (
        (
            await db.execute(
                select(OrganizationContextSync).where(
                    OrganizationContextSync.direction == "outbound",
                    OrganizationContextSync.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    results: list[CheckResult] = []
    for sync in syncs:
        if not distribution.is_destination(sync):
            continue
        view = distribution.destination_view(sync)
        lagging = distribution_lagging(view, str(sync.frequency), now)
        failing = view["state"] != "not_supported" and (
            distribution_cause(view, lagging) == "error"
            or view["rejected"] > 0
            or bool(view["paused_reason"])
            or lagging
        )
        values: dict[str, Any] = {
            "destination": view["destination"],
            "state": distribution_cause(view, lagging),
            "pushed": view["pushed"],
            "withdrawn": view["withdrawn"],
            "rejected": view["rejected"],
            "last_success_at": view["last_success_at"] or "",
        }
        refused = view["deletions"].get("refused", 0)
        last_error = (view["error"] or view["paused_reason"] or (refused_text(refused) if refused else ""))[:400]
        if last_error:
            values["last_error"] = last_error
        results.append(
            _result(
                "xtm_one.distribution_destination",
                "warning",
                "availability",
                failing,
                subject={"sync_id": view["sync_id"]},
                evidence={"values": values},
                recommendation=(
                    "Open the destination in the CTEM signals configuration, read its last error, fix the module "
                    "connection or the run-as user's rights, then run the sync again."
                ),
            )
        )
    return results + await close_out(db, "xtm_one.distribution_destination", results)


async def kb_indexing_stalled(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A knowledge base has documents in ``processing`` untouched for over :data:`KB_STALLED_AFTER`."""
    from app.models.knowledge_base import KnowledgeDocument

    rows = (
        await db.execute(
            select(KnowledgeDocument.knowledge_base_id, func.count())
            .where(KnowledgeDocument.status == "processing", KnowledgeDocument.updated_at < now - KB_STALLED_AFTER)
            .group_by(KnowledgeDocument.knowledge_base_id)
        )
    ).all()
    results = [
        _result(
            "xtm_one.kb_indexing_stalled",
            "warning",
            "performance",
            True,
            subject={"knowledge_base_id": str(kb_id)},
            evidence={"values": {"documents": count}, "threshold": "1 hour"},
            measure=Measure(count),
            recommendation="Check that the background worker runs, then reprocess the stalled documents.",
        )
        for kb_id, count in rows
    ]
    return results + await close_out(db, "xtm_one.kb_indexing_stalled", results)


async def kb_stale_embeddings(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A knowledge base's embedding model is not the platform's, so its search reads stale vectors."""
    from app.models.knowledge_base import KnowledgeBase
    from app.models.platform_settings import PlatformSettings

    expected = (
        await db.execute(
            select(PlatformSettings.embedding_model)
            .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    results: list[CheckResult] = []
    if expected:
        rows = (await db.execute(select(KnowledgeBase.id, KnowledgeBase.embedding_model))).all()
        results = [
            _result(
                "xtm_one.kb_stale_embeddings",
                "warning",
                "configuration",
                (model or "") != expected,
                subject={"knowledge_base_id": str(kb_id)},
                evidence={"values": {"model": model, "platform_model": expected}},
                recommendation="Re-embed the knowledge base with the platform's embedding model.",
            )
            for kb_id, model in rows
        ]
    return results + await close_out(db, "xtm_one.kb_stale_embeddings", results)


async def _platform_settings(db: AsyncSession) -> Any:
    from app.models.platform_settings import PlatformSettings

    return (
        await db.execute(
            select(PlatformSettings).order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc()).limit(1)
        )
    ).scalar_one_or_none()


async def default_model(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """No platform default model: an agent with no model of its own has nothing to run on."""
    from app.llm.router import get_platform_default_model

    model = await get_platform_default_model(db)
    return [
        _result(
            "xtm_one.default_model",
            "critical",
            "configuration",
            not model,
            evidence={"values": {"model": model or "unset"}, "source": "agent_default_model"},
            recommendation="Choose a default model in Settings > Platform.",
        )
    ]


async def embedding_model(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """No platform embedding model: knowledge bases can neither index nor search."""
    ps = await _platform_settings(db)
    model = getattr(ps, "embedding_model", None)
    return [
        _result(
            "xtm_one.embedding_model",
            "critical",
            "configuration",
            not model,
            evidence={"values": {"model": model or "unset"}, "source": "embedding_model"},
            recommendation="Choose an embedding model in Settings > Platform.",
        )
    ]


async def quota_near_ceiling(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A platform-wide agentic ceiling is used past :data:`QUOTA_WARNING_RATIO` in its current period."""
    from app.services.quota import platform_agentic_usage

    results = [
        _result(
            "xtm_one.quota_near_ceiling",
            "warning",
            "capacity",
            row["used"] >= QUOTA_WARNING_RATIO * row["limit"],
            subject={"period": row["period"]},
            evidence={"values": dict(row), "threshold": "90 %"},
            measure=Measure(row["used"] / row["limit"] * 100, percent=True),
            recommendation=(
                "Agentic runs stop for everyone once the ceiling is reached: raise it with Filigran "
                "or reduce the scheduled and event-driven runs."
            ),
        )
        for row in await platform_agentic_usage(db, now)
    ]
    return results + await close_out(db, "xtm_one.quota_near_ceiling", results)


async def _probe_redis() -> None:
    from app.core.redis import redis_client

    client = await redis_client()
    # redis-py 7.x stubs type ping() as Awaitable[bool] | bool (as /health/ready reads it).
    await cast(Awaitable[bool], client.ping())


async def _probe_object_storage() -> None:
    import asyncio

    from app.services.file_storage import file_storage

    if not await asyncio.to_thread(lambda: file_storage.client.bucket_exists(file_storage._bucket)):
        raise RuntimeError("bucket not found")


_PROBES: dict[str, Callable[[], Awaitable[None]]] = {
    "redis": _probe_redis,
    "object_storage": _probe_object_storage,
}


async def _probe(name: str) -> str:
    """``"ok"`` or the error the probe of ``name`` met, bounded by :data:`PROBE_TIMEOUT_SECONDS`."""
    import asyncio

    try:
        await asyncio.wait_for(_PROBES[name](), timeout=PROBE_TIMEOUT_SECONDS)
    except TimeoutError:
        return f"timed out after {PROBE_TIMEOUT_SECONDS:g} s"
    except Exception as exc:  # any failure is the finding
        return f"{type(exc).__name__}: {exc}"[:200]
    return "ok"


async def dependency_unreachable(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """Redis or the object storage does not answer: runs, files and sessions stop."""
    results = []
    for name in PROBED_DEPENDENCIES:
        outcome = await _probe(name)
        results.append(
            _result(
                "xtm_one.dependency_unreachable",
                "critical",
                "availability",
                outcome != "ok",
                subject={"dependency": name},
                evidence={"values": {"probe": outcome}, "source": "readiness probe"},
                recommendation=f"Check that {name.replace('_', ' ')} is up and reachable from the backend and the worker.",
            )
        )
    return results


async def _trace_backlog_length() -> int:
    """Traces waiting in the tracing overflow list (a read, nothing popped)."""
    from app.core.redis import redis_client
    from app.services.tracing.dispatcher import OVERFLOW_KEY

    client = await redis_client()
    return int(await cast(Awaitable[int], client.llen(OVERFLOW_KEY)) or 0)


async def trace_backlog(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """Traces pile up in the overflow list: the trace store is slow or down, analytics lag."""
    from app.services.tracing.dispatcher import OVERFLOW_KEY

    try:
        waiting = await _trace_backlog_length()
    except Exception:  # Redis down is the dependency check's finding
        return []
    return [
        _result(
            "xtm_one.trace_backlog",
            "warning",
            "capacity",
            waiting > TRACE_BACKLOG_WARNING,
            evidence={"values": {"waiting": waiting}, "threshold": TRACE_BACKLOG_WARNING, "source": OVERFLOW_KEY},
            measure=Measure(waiting),
            recommendation="Check the trace store: traces are queued until it accepts them again.",
        )
    ]


async def _running_workers() -> int | None:
    """Workers whose presence says running now; ``None`` when Redis cannot be read."""
    from app.services import worker_presence

    return await worker_presence.count()


async def worker_absent(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """No worker is running: queued runs, renders and indexing wait until one starts."""
    running = await _running_workers()
    if running is None:  # Redis down is the dependency check's finding
        return []
    return [
        _result(
            "xtm_one.worker_absent",
            "critical",
            "availability",
            running == 0,
            evidence={"values": {"running": running}, "source": "worker presence"},
            recommendation="Start the worker deployment, or read its logs for why it stopped.",
        )
    ]


async def worker_saturated(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A worker is there but its event loop runs late: work waits behind a busy loop, it is not lost (#6288).

    Read from the loop lag every worker's presence carries (``worker_presence.PresenceKeeper``): absent and
    saturated are two findings, so a busy worker is never reported as gone.
    """
    from app.services import worker_presence

    found = await worker_presence.present()
    if found is None:  # Redis down is the dependency check's finding
        return []
    busy = [record for record in found if worker_presence.saturated(record)]
    values: dict[str, Any] = {"workers": len(found), "saturated": len(busy)}
    if busy:
        values["loop_lag_seconds"] = round(
            max(float(record.get("loop_lag_max_seconds") or record.get("loop_lag_seconds") or 0) for record in busy), 1
        )
    return [
        _result(
            "xtm_one.worker_saturated",
            "warning",
            "capacity",
            bool(busy),
            evidence={
                "values": values,
                "threshold": worker_presence.SATURATED_LAG_SECONDS,
                "source": "worker presence",
            },
            measure=Measure(values["loop_lag_seconds"]) if busy else None,
            recommendation=(
                "Give the worker more CPU or another replica, and read its logs for the stalls the event-loop "
                "watchdog names: the worker is alive but its work waits behind a busy loop."
            ),
        )
    ]


#: Worker starts in the last hour past this count, or one start after an unclean stop, raise a warning (#5703).
WORKER_RESTARTS_PER_HOUR = 3


async def worker_restarts(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """The worker restarts in a loop, or stopped without its shutdown step (OOMKilled): its runs restart (#5703)."""
    from app.services import worker_memory

    read = await worker_memory.restarts_since(3600)
    if read is None:  # Redis down is the dependency check's finding
        return []
    starts, unclean, highest = read
    values: dict[str, Any] = {"restarts": starts, "unclean_stops": unclean}
    if highest is not None:
        values["memory_used_percent"] = round(highest * 100)
    return [
        _result(
            "xtm_one.worker_restarts",
            "warning",
            "availability",
            starts > WORKER_RESTARTS_PER_HOUR or unclean > 0,
            evidence={"values": values, "threshold": WORKER_RESTARTS_PER_HOUR, "source": worker_memory.RESTARTS_KEY},
            measure=Measure(starts),
            recommendation=(
                "Read the worker's container events: an OOMKilled worker needs a higher memory limit or a lower "
                "WORKER_CONCURRENCY; read its memory for a leak."
            ),
        )
    ]


#: The oldest queued assignment delivery past this many seconds raises a warning (#5703).
DISPATCH_LAG_WARNING_SECONDS = 600


#: Seconds a worker's working set stays at or above 80 % of its limit before it is reported (#5738).
WORKER_MEMORY_HIGH_SECONDS = 600


async def worker_memory_high(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A worker's working set stays at or above 80 % of its limit for 10 minutes: an OOM kill is near (#5738).

    Seen only: the worker never stops claiming on memory.
    """
    from app.services import worker_memory

    marks = await worker_memory.memory_high_workers()
    if marks is None:  # Redis down is the dependency check's finding
        return []
    lasting = [(host, seconds, share) for host, seconds, share in marks if seconds >= WORKER_MEMORY_HIGH_SECONDS]
    values: dict[str, Any] = {"workers": len(lasting)}
    if lasting:
        values["memory_percent"] = round(max(share for _host, _seconds, share in lasting) * 100)
        values["high_for_seconds"] = int(max(seconds for _host, seconds, _share in lasting))
    return [
        _result(
            "xtm_one.worker_memory_high",
            "warning",
            "capacity",
            bool(lasting),
            evidence={
                "values": values,
                # The time above the line (80 % of the limit, MEMORY_HIGH_SHARE), drawn as a duration.
                "threshold": WORKER_MEMORY_HIGH_SECONDS,
                "source": worker_memory.MEMORY_HIGH_KEY,
            },
            measure=Measure(values["memory_percent"], percent=True) if lasting else None,
            recommendation=(
                "Give the worker a higher memory limit or a lower WORKER_CONCURRENCY, and read its memory over the "
                "last hours for a leak: it keeps claiming work whatever its memory."
            ),
        )
    ]


async def runs_lost_unstarted(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """Assignment runs of the last day whose trigger was lost: never started before their queue bound, or
    lost to restarts and never resumed, and never queued again (#5738). Each can be re-run once."""
    from app.services import lost_runs

    lost = await lost_runs.lost_runs(db, now=now)
    values: dict[str, Any] = {"runs": len(lost)}
    samples = lost[: lost_runs.LOST_SAMPLES]
    return [
        _result(
            "xtm_one.runs_lost_unstarted",
            "warning",
            "availability",
            bool(lost),
            evidence={"values": values, "runs": samples, "source": "assignment runs"},
            measure=Measure(len(lost)),
            recommendation=(
                "Each run listed names its trigger, assignment and correlation key or event: re-run it if its "
                "trigger still holds, or re-drive it from its fleet, then check that the workers claim."
            ),
        )
    ]


async def assignment_dispatch_lag(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """Queued assignment runs wait past the threshold: workers do not take them in time (#5703)."""
    from app.services.assignment_dispatch import read_dispatch_stats

    stats = await read_dispatch_stats(db)
    oldest = int(stats.get("oldest_age_seconds") or 0)
    return [
        _result(
            "xtm_one.assignment_dispatch_lag",
            "warning",
            "capacity",
            oldest > DISPATCH_LAG_WARNING_SECONDS,
            evidence={
                "values": {"oldest_age_seconds": oldest, "queued": int(stats.get("queued") or 0)},
                "threshold": DISPATCH_LAG_WARNING_SECONDS,
                "source": "assignment dispatch",
            },
            measure=Measure(oldest),
            recommendation=(
                "Check that the workers run and are not restarting (the worker restarts finding), then raise the "
                "worker count or MAX_CONCURRENT_RUNS if they are only busy."
            ),
        )
    ]


async def maintenance_stalled(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """The hourly maintenance has not completed in two intervals: files, purges and retention pile up."""
    from app.services import wall_clock_schedule

    job = wall_clock_schedule.HOURLY_MAINTENANCE
    state = await wall_clock_schedule.status(job, now=now)
    if state.since is None and state.last_completed_at is None:  # never scheduled yet, or Redis unreadable
        return []
    # The row reads what is true (UX round 3 B1, B2 on #769): when the job became overdue (two
    # intervals after its last completed pass, or after it was first scheduled), and the last
    # completed pass only when one exists, never an English "never" printed as a value.
    reference = state.last_completed_at or state.since
    overdue_since = reference + 2 * job.interval if state.overdue and reference else None
    # A literal "values" block, so the frontend label gate (health-modules.test.ts) sees its keys;
    # an absent value is left out rather than printed as "null".
    evidence = {
        "values": {
            "last_completed_at": state.last_completed_at.isoformat() if state.last_completed_at else None,
            "overdue_since": overdue_since.isoformat() if overdue_since else None,
        },
        "threshold": "2 hours",
        "source": "scheduler schedule hourly_maintenance",
    }
    evidence["values"] = {key: value for key, value in evidence["values"].items() if value is not None}
    if state.last_completed_at:
        recommendation = (
            f"Hourly maintenance has not run since {state.last_completed_at.isoformat()}: read the web process "
            "logs for 'Schedule of hourly_maintenance' and the errors of the scheduler tick."
        )
    else:
        recommendation = (
            "Hourly maintenance has never completed since it was first scheduled: read the web process logs "
            "for 'Schedule of hourly_maintenance' and the errors of the scheduler tick."
        )
    return [
        _result(
            "xtm_one.maintenance_stalled",
            "warning",
            "availability",
            state.overdue,
            evidence=evidence,
            recommendation=recommendation,
        )
    ]


async def _model_trace_counts(db: AsyncSession, since: datetime) -> list[tuple[str, int, int]]:
    """``(model, traces, failed)`` per model of the traces started since ``since``."""
    from app.models.llm_trace import LLMTrace

    rows = await db.execute(
        select(
            LLMTrace.model,
            func.count(LLMTrace.id),
            func.count(LLMTrace.id).filter(LLMTrace.status == "error"),
        )
        .where(LLMTrace.started_at >= since, LLMTrace.model.is_not(None))
        .group_by(LLMTrace.model)
        .order_by(LLMTrace.model)
    )
    return [(str(model), int(total), int(failed)) for model, total, failed in rows.all()]


async def provider_error_rate(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A model fails over :data:`PROVIDER_ERROR_RATIO` of its traces of the last hour."""
    results = [
        _result(
            "xtm_one.provider_error_rate",
            "warning",
            "availability",
            failed > PROVIDER_ERROR_RATIO * total,
            subject={"model": model},
            evidence={
                "values": {"traces": total, "failed": failed, "rate": round(failed / total, 3)},
                "threshold": "5 %",
                "source": "traces of the last hour",
            },
            measure=Measure(failed / total * 100, percent=True),
            recommendation="Check the provider's status and the model's credentials, or switch the agents to another model.",
        )
        for model, total, failed in await _model_trace_counts(db, now - PROVIDER_ERROR_WINDOW)
        if total >= PROVIDER_MIN_TRACES
    ]
    return results + await close_out(db, "xtm_one.provider_error_rate", results)


def _version_core(raw: str) -> tuple[int, int, int] | None:
    """The ``(x, y, z)`` core of a version or release tag (``1.261119.1``, ``v1.2.3-dev.abc``); ``None`` otherwise."""
    import re

    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", raw.strip())
    if not match:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


async def _released_versions() -> list[str] | None:
    """The tags of the published XTM One releases (drafts and pre-releases left out); ``None`` when unreadable."""
    import httpx

    try:
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=True, headers={"Accept": "application/vnd.github+json"}
        ) as client:
            response = await client.get(RELEASES_URL, params={"per_page": 30})
            response.raise_for_status()
            return [
                str(release.get("tag_name") or "")
                for release in response.json()
                if not release.get("draft") and not release.get("prerelease")
            ]
    except (httpx.HTTPError, ValueError, AttributeError, TypeError):
        return None


async def version_behind(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A newer XTM One release is published: its fixes and features are not running here.

    Off until an administrator turns it on (#7563): the version is then not checked, neither up to date nor behind.
    """
    from app.core.security_options import security_option
    from app.services.xtm_hub_registration import registration_platform_version

    if not security_option(VERSION_CHECK_OPTION):
        off = _result(
            "xtm_one.version_behind",
            "info",
            "configuration",
            False,
            not_read=True,
            subject={"setting": VERSION_CHECK_OPTION},
            evidence={},
            recommendation="Turn the version check on in Settings > Access and security to know when a newer release is published.",
        )
        # A finding an earlier read opened is closed: nothing says any more that it still holds.
        return [off, *await close_out(db, "xtm_one.version_behind", [])]
    current = registration_platform_version()
    running = _version_core(current)
    if running is None or running == (0, 0, 0):  # a local build has no release to compare
        return []
    released = await _released_versions()
    if released is None:  # no network to the release list: nothing to judge
        return []
    newer = sorted(
        {tag for tag in released if (core := _version_core(tag)) is not None and core > running},
        key=lambda tag: _version_core(tag) or (0, 0, 0),
    )
    return [
        _result(
            "xtm_one.version_behind",
            "warning" if len(newer) >= VERSION_BEHIND_WARNING else "info",
            "configuration",
            bool(newer),
            evidence={
                "values": {"running": current, "newer": newer[-5:], "behind": len(newer)},
                "threshold": f"{VERSION_BEHIND_WARNING} releases behind for a warning",
                "source": RELEASES_URL,
            },
            recommendation="Upgrade XTM One to the latest release; its release notes list what changed.",
        )
    ]


async def _certificate_expiry(host: str, port: int) -> datetime:
    """When the certificate ``host:port`` presents expires; raises when the handshake fails."""
    import asyncio
    import ssl

    from app.core.pinned_request import fetch_ssl_context

    _, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=fetch_ssl_context(), server_hostname=host),
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    try:
        certificate = writer.get_extra_info("peercert") or {}
    finally:
        writer.close()
    return datetime.fromtimestamp(ssl.cert_time_to_seconds(str(certificate["notAfter"])), tz=UTC)


async def certificate_expiry(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """The TLS certificate of the public URL expires soon or is refused: browsers will stop connecting."""
    import ssl
    from urllib.parse import urlsplit

    from app.core.config import settings

    check_id = "xtm_one.certificate_expiry"
    url = urlsplit(settings.frontend_url or "")
    if url.scheme != "https" or not url.hostname:  # no TLS to check: a host read before left the scope
        return await close_out(db, check_id, [])
    values: dict[str, Any]
    try:
        expires = await _certificate_expiry(url.hostname, url.port or 443)
    except ssl.SSLCertVerificationError as exc:  # expired, untrusted or for another name
        failing, values = True, {"error": str(getattr(exc, "verify_message", None) or exc)[:200]}
    except (OSError, TimeoutError, KeyError, ValueError):  # unreachable from here: nothing to judge
        # The finding of this host stands; one of a former host left the scope.
        return [r for r in await close_out(db, check_id, []) if r.subject.get("host") != url.hostname]
    else:
        failing = expires - now < CERTIFICATE_EXPIRY_WARNING
        values = {"expires_at": expires.isoformat(), "days_left": (expires - now).days}
    results = [
        _result(
            check_id,
            "warning",
            "security",
            failing,
            subject={"host": url.hostname},
            evidence={"values": values, "threshold": "21 days", "source": "TLS handshake with FRONTEND_URL"},
            recommendation="Renew the TLS certificate of the public URL, or fix its chain and host name.",
        )
    ]
    return results + await close_out(db, check_id, results)


def _json_names_values(value: Any) -> Any:
    """Whether a ``json`` member holds a value: a non-empty list or string (``json_typeof`` and
    ``json_array_length`` read the stored text and never fail, ``core/json_sql.py``)."""
    from sqlalchemy import case

    return case(
        (func.json_typeof(value) == "array", func.json_array_length(value) > 0),
        (func.json_typeof(value) == "string", func.length(value.as_string()) > 0),
        else_=False,
    )


def ctem_names_an_asset() -> Any:
    """#6334: the CTEM signals whose subject names a concrete asset, host, address, repository or device id.

    An ``asset`` or ``code`` subject, or an evidence naming assets (the scope gate's asset and identity keys)
    or a source id the listener could not resolve (#5579). A CVE or threat subject naming none is world
    intelligence: its software matching nothing of the organization is the expected outcome, never a sync
    failure, so the unresolved-source check leaves it out of both counts.
    """
    from sqlalchemy import or_

    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.scoping.scope_gate import ASSET_EVIDENCE_KEYS, IDENTITY_EVIDENCE_KEYS

    keys = (*ASSET_EVIDENCE_KEYS, *IDENTITY_EVIDENCE_KEYS, "unresolved_source_ids")
    return or_(
        CtemSignal.subject_kind.in_(("asset", "code")),
        *(_json_names_values(CtemSignal.evidence[key]) for key in keys),
    )


async def ctem_source_unresolved(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """One CTEM signal source names assets the inventory does not know (#5579, #6334).

    Per source provider, the signals recorded in :data:`UNRESOLVED_SOURCE_WINDOW` whose subject names an
    asset (:func:`ctem_names_an_asset`) and those of them parked ``to_validate`` / ``subject_unresolved``; a
    source at :data:`UNRESOLVED_SOURCE_RATIO` or more of at least :data:`UNRESOLVED_SOURCE_MIN_SIGNALS` such
    signals fails. A CVE or threat with no asset named (OpenCTI world intelligence about products the
    organization does not run) is never counted. #7317: nor is, in either count, a finding its source linked to
    no asset, nor an asset created since the last run of its source's asset sync while that sync runs well
    (``assets_awaited_since``). One result per source read; a source with no such signal in the window closes out.
    """
    from sqlalchemy import and_, case, or_

    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.scoping import watched_findings
    from app.services.ctem.signals.listed_assets import LISTED_EVENT
    from app.services.inventory.sync import assets_awaited_since

    check_id = "xtm_one.ctem_source_unresolved"
    unresolved = and_(
        CtemSignal.state == "to_validate",
        func.coalesce(CtemSignal.decision["reason_code"].as_string(), "") == "subject_unresolved",
    )
    counted = [ctem_names_an_asset(), ~watched_findings.unmatched_finding()]
    awaited = [
        and_(CtemSignal.source_provider == source, CtemSignal.created_at >= since)
        for source, since in (await assets_awaited_since(db, now)).items()
    ]
    if awaited:
        listed = func.coalesce(CtemSignal.evidence["event"].as_string(), "") == LISTED_EVENT
        counted.append(~and_(unresolved, listed, or_(*awaited)))
    rows = (
        await db.execute(
            select(
                CtemSignal.source_provider,
                func.count(),
                func.sum(case((unresolved, 1), else_=0)),
            )
            .where(CtemSignal.created_at >= now - UNRESOLVED_SOURCE_WINDOW, *counted)
            .group_by(CtemSignal.source_provider)
        )
    ).all()
    results: list[CheckResult] = []
    for provider, total, parked in rows:
        total, parked = int(total or 0), int(parked or 0)
        failing = total >= UNRESOLVED_SOURCE_MIN_SIGNALS and parked >= total * UNRESOLVED_SOURCE_RATIO
        results.append(
            _result(
                check_id,
                "warning",
                "availability",
                failing,
                subject={"source": str(provider)},
                evidence={"values": {"source": str(provider), "signals": total, "unresolved": parked}},
                measure=Measure(parked / total * 100, percent=True) if total else None,
                recommendation=CTEM_SOURCE_UNRESOLVED_RECOMMENDATION,
            )
        )
    return results + await close_out(db, check_id, results)


async def ctem_reader_missing(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """CTEM signals wait because no account XTM One can act as reads the connected OpenCTI (#7323).

    An OpenCTI that is not connected is no finding: the signals are decided without it.
    """
    from app.services.ctem.signals.signals import signals_without_opencti_account

    waiting = await signals_without_opencti_account(db)
    return [
        _result(
            "xtm_one.ctem_reader_missing",
            "warning",
            "configuration",
            waiting > 0,
            evidence={"values": {"signals": waiting}},
            measure=Measure(waiting),
            recommendation=CTEM_OPENCTI_NO_ACCOUNT_RECOMMENDATION,
        )
    ]


async def ticketing_target(db: AsyncSession, now: datetime) -> list[CheckResult]:
    """A ticket behaviour's project is missing or its integration may not create in it (#2887, #5258).

    Each configured ticket behaviour is read on its system with the integration's
    credential, so the gap shows before the first Mobilize instead of as a stalled case.
    No credential or an unreachable system records nothing for that behaviour; a
    behaviour no longer configured closes out.
    """
    from app.services.ctem.ticketing import ticket_behaviors as tb
    from app.services.ctem.ticketing.ticketing import check_target
    from app.services.organization import profile as oc

    check_id = "xtm_one.ticketing_target"
    row = await oc.current_version(db)
    behaviors = await tb.load(db, row.organization_id) if row is not None else tb.TicketBehaviors()
    results: list[CheckResult] = []
    unjudged: list[dict[str, str]] = []
    for behavior in behaviors.configured():
        project = behavior.project.strip() or behavior.repository.strip()
        if not project:
            continue
        subject = {"integration_id": behavior.integration, "project": project}
        checked = await check_target(db, behavior)
        if checked.ok is None:  # nothing to judge: the finding of this behaviour stands
            unjudged.append(subject)
            continue
        results.append(
            _result(
                check_id,
                "warning",
                "configuration",
                not checked.ok,
                subject=subject,
                evidence={"values": {"project": project, "error": checked.problem[:200]}, "source": "ticketing"},
                recommendation=(
                    "Fix the project of this ticket behavior in CTEM > Cases > Configuration > Response, or grant "
                    "the integration's account the permission to create issues in it."
                ),
            )
        )
    closed = await close_out(db, check_id, results)
    return results + [r for r in closed if r.subject not in unjudged]


for _check_id, _run in (
    ("xtm_one.registration_token", registration_token),
    ("xtm_one.licence", licence),
    ("xtm_one.licence_expiry", licence_expiry),
    ("xtm_one.smtp", smtp),
    ("xtm_one.hub_registration", hub_registration),
    ("xtm_one.integration_broken", integration_broken),
    ("xtm_one.mcp_server_broken", mcp_server_broken),
    ("xtm_one.kb_indexing_stalled", kb_indexing_stalled),
    ("xtm_one.kb_stale_embeddings", kb_stale_embeddings),
    ("xtm_one.default_model", default_model),
    ("xtm_one.embedding_model", embedding_model),
    ("xtm_one.quota_near_ceiling", quota_near_ceiling),
    ("xtm_one.dependency_unreachable", dependency_unreachable),
    ("xtm_one.trace_backlog", trace_backlog),
    ("xtm_one.worker_absent", worker_absent),
    ("xtm_one.worker_saturated", worker_saturated),
    ("xtm_one.worker_restarts", worker_restarts),
    ("xtm_one.worker_memory_high", worker_memory_high),
    ("xtm_one.runs_lost_unstarted", runs_lost_unstarted),
    ("xtm_one.assignment_dispatch_lag", assignment_dispatch_lag),
    ("xtm_one.provider_error_rate", provider_error_rate),
    ("xtm_one.maintenance_stalled", maintenance_stalled),
    ("xtm_one.distribution_destination", distribution_destination),
    ("xtm_one.ctem_source_unresolved", ctem_source_unresolved),
    ("xtm_one.ctem_reader_missing", ctem_reader_missing),
):
    register_check(
        Check(check_id=_check_id, module=MODULE, interval=PLATFORM_CHECK_INTERVAL, run=_platform_check(_run))
    )

for _check_id, _run, _option in (
    ("xtm_one.version_behind", version_behind, VERSION_CHECK_OPTION),
    ("xtm_one.certificate_expiry", certificate_expiry, ""),
):
    register_check(
        Check(
            check_id=_check_id,
            module=MODULE,
            interval=DAILY_CHECK_INTERVAL,
            run=_platform_check(_run),
            option=_option,
        )
    )

register_check(
    Check(
        check_id="xtm_one.ticketing_target",
        module=MODULE,
        interval=TICKETING_CHECK_INTERVAL,
        run=_platform_check(ticketing_target),
    )
)
