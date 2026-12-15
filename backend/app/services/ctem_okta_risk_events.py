# SPDX-License-Identifier: Apache-2.0

"""Okta identities at risk as path 10 CTEM signals (#3929, Okta ``credential_leak`` source).

Okta writes to its System Log the events that say an account may be in the
wrong hands: an Identity Threat Protection risk detection or risk level change
(``user.risk.detect``, ``user.risk.change``), a user reporting a sign-in or a
factor enrolment they did not make
(``user.account.report_suspicious_activity_by_enduser``), and a session seen
from a second network (``security.session.detect_client_roaming``).

A scheduled read (:func:`scheduled_pass`, hourly per connected Okta
integration) asks the System Log for those event types over the last
:data:`LOOKBACK_HOURS` and keeps, per Okta user, the newest one
(:func:`risk_findings`). An identity at risk is one path 10 signal
(``credential_leak``, lens ``world``, subject ``identity``: the user's login),
its key ``<okta user id>:risk``, recorded through
:func:`ctem_code_findings.record_findings` as the scanner findings are. A user
whose newest event lowers the risk to ``LOW`` (or ``NONE``) is read whole with
no open finding, so its case members close. Only the login, the user id, the
risk level, the detection names and the client context are kept: an Okta event
carries no credential value, and nothing is written to Okta.

It is the ``okta:sync`` source of path 10 in the signal sources dialog, off by
default (#2436: a new source that mirrors no default-on one); an administrator
includes it, or takes one integration off it, there. Never on copilot. A read
that fails or is cut records and closes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.ctem_code_findings import FindingSpec
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PROVIDER = "okta"
TRIGGER_PATH = "credential_leak"
LENS = "world"
SUBJECT_KIND = "identity"
#: The kind of the source on the drawer: ``okta:sync``.
SOURCE_KIND = "sync"

#: The System Log event types read, each with the risk level it stands for when the event names none.
RISK_EVENT_TYPES: dict[str, str] = {
    "user.risk.detect": "HIGH",
    "user.risk.change": "MEDIUM",
    "user.account.report_suspicious_activity_by_enduser": "HIGH",
    "security.session.detect_client_roaming": "MEDIUM",
}
#: The risk levels that close the identity's signal: Okta lowered the risk.
CLOSED_LEVELS = frozenset({"LOW", "NONE"})
LOOKBACK_HOURS = 24
PAGE_SIZE = 1000
#: Pages read at most per integration: past it the read is cut and records and closes nothing.
MAX_PAGES = 20

_LEVEL = re.compile(r"(?<![A-Za-z_])level\s*[=:]\s*\"?([A-Za-z]+)")
_DETECTION = re.compile(r"detectionName\s*[=:]\s*\"?([^,}\"]+)")


@dataclass
class RiskRead:
    """What one Okta read answers: per Okta user id, the open findings (an empty list closes)."""

    findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    error: str = ""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _debug_data(event: Mapping[str, Any]) -> Mapping[str, Any]:
    debug = event.get("debugContext")
    data = debug.get("debugData") if isinstance(debug, Mapping) else None
    return data if isinstance(data, Mapping) else {}


def risk_level(event: Mapping[str, Any]) -> str:
    """The risk level an event states (``debugData.risk`` or ``riskLevel``), else the one its type stands for."""
    data = _debug_data(event)
    for raw in (data.get("risk"), data.get("riskLevel"), data.get("risk_level")):
        text = _text(raw)
        match = _LEVEL.search(text)
        if match:
            return match.group(1).upper()
        if text.isalpha():
            return text.upper()
    return RISK_EVENT_TYPES.get(_text(event.get("eventType")), "MEDIUM")


def _target_user(event: Mapping[str, Any]) -> Mapping[str, Any]:
    targets = [t for t in (event.get("target") or []) if isinstance(t, Mapping)]
    user = next((t for t in targets if _text(t.get("type")) == "User"), None)
    if user is None:
        actor = event.get("actor")
        if isinstance(actor, Mapping) and _text(actor.get("type")) == "User":
            user = actor
    return user or {}


def finding_of(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """The finding of one risk event (pure): the user, the level and the context, ``None`` without a user."""
    user = _target_user(event)
    user_id = _text(user.get("id"))
    if not user_id:
        return None
    client = _mapping(event.get("client"))
    geo = _mapping(client.get("geographicalContext"))
    data = _debug_data(event)
    detections = _DETECTION.findall(_text(data.get("risk")))
    reasons = _text(data.get("reasons") or data.get("risk_reasons"))
    outcome = _mapping(event.get("outcome"))
    return {
        "external_id": f"{user_id}:risk",
        "okta_user_id": user_id,
        "login": _text(user.get("alternateId")),
        "display_name": _text(user.get("displayName")),
        "event_type": _text(event.get("eventType")),
        "event_id": _text(event.get("uuid")),
        "published": _text(event.get("published")),
        "risk_level": risk_level(event),
        "detections": [d.strip() for d in detections if d.strip()],
        "reasons": reasons[:300],
        "outcome": _text(outcome.get("result")),
        "client_ip": _text(client.get("ipAddress")),
        "city": _text(geo.get("city")),
        "country": _text(geo.get("country")),
    }


def risk_findings(events: list[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Per Okta user id, the newest risk event as an open finding, or ``[]`` when it lowered the risk (pure)."""
    newest: dict[str, dict[str, Any]] = {}
    for event in events:
        finding = finding_of(event)
        if finding is None:
            continue
        held = newest.get(finding["okta_user_id"])
        if held is None or finding["published"] >= held["published"]:
            newest[finding["okta_user_id"]] = finding
    return {
        user_id: ([] if finding["risk_level"] in CLOSED_LEVELS else [finding]) for user_id, finding in newest.items()
    }


def risk_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 10 signal of one identity at risk (pure), ``None`` without its key or its login.

    The subject is the user's login, so the scope gate reads it against the owned domains; the evidence
    names the Okta user id, the event, the level and the client context. ``account_enabled`` is never
    guessed: the risk read does not say whether the user is suspended.
    """
    external_id = _text(finding.get("external_id"))
    login = _text(finding.get("login"))
    if not external_id or not login:
        return None
    evidence: dict[str, Any] = {"event": "okta_identity_risk"}
    facts = {
        "okta_user_id": _text(finding.get("okta_user_id")),
        "okta_event_type": _text(finding.get("event_type")),
        "okta_event_id": _text(finding.get("event_id")),
        "published": _text(finding.get("published")),
        "risk_level": _text(finding.get("risk_level")),
        "reasons": _text(finding.get("reasons")),
        "outcome": _text(finding.get("outcome")),
        "client_ip": _text(finding.get("client_ip")),
        "city": _text(finding.get("city")),
        "country": _text(finding.get("country")),
        "display_name": _text(finding.get("display_name")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    detections = [d for d in (finding.get("detections") or []) if _text(d)]
    if detections:
        evidence["detections"] = detections
    evidence["assets"] = list(dict.fromkeys(a for a in (login, facts["okta_user_id"]) if a))
    level = facts["risk_level"]
    label = f"{login} at {level.lower()} risk in Okta" if level else login
    return {"external_id": external_id, "ref": login, "label": label, "evidence": evidence}


#: The Okta identity risk findings: path 10, lens world, subject identity, source ``okta:sync``.
OKTA_RISK = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, risk_signal_fields, source_kind=SOURCE_KIND)


def event_filter() -> str:
    """The System Log ``filter`` that asks for the risk event types alone."""
    return " or ".join(f'eventType eq "{e}"' for e in RISK_EVENT_TYPES)


async def read_risk_events(token: str, *, client: Any = None, now: datetime | None = None) -> RiskRead:
    """The identities at risk in the System Log of the last :data:`LOOKBACK_HOURS` (``org_url||token``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import (TRANSIENT_RETRY_STATUSES,
                                       parse_compound_token, safe_request)
    from app.integrations.providers.okta import (build_okta_headers,
                                                 next_cursor, okta_org_url)

    result = RiskRead()
    base_url, api_token = (p.strip() for p in parse_compound_token(token or "", 2, greedy_last=True))
    org_url = okta_org_url(base_url)
    if not org_url or not api_token:
        result.error = "Okta: no org URL or API token"
        return result
    since = (now or datetime.now(UTC)) - timedelta(hours=LOOKBACK_HOURS)
    params: dict[str, Any] = {
        "since": since.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "filter": event_filter(),
        "limit": PAGE_SIZE,
        "sortOrder": "ASCENDING",
    }
    headers = build_okta_headers(api_token)
    own = client is None
    http = client or egress_client(timeout=60)
    events: list[Mapping[str, Any]] = []
    try:
        if own:
            http = await http.__aenter__()
        for _page in range(MAX_PAGES):
            resp, err = await safe_request(
                http,
                "get",
                f"{org_url}/api/v1/logs",
                "Okta",
                "read the risk events",
                headers=headers,
                params=params,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
            if err or resp is None:
                result.error = err or "Okta: risk events unread"
                return result
            body = resp.json()
            page = [e for e in (body if isinstance(body, list) else []) if isinstance(e, Mapping)]
            events.extend(page)
            cursor = next_cursor(resp.headers.get("link"))
            # An ASCENDING System Log read always links a next page (a polling cursor): an empty or short
            # page is the end of what was written so far.
            if not cursor or len(page) < PAGE_SIZE:
                break
            params = {**params, "after": cursor}
        else:
            result.error = f"Okta: risk events cut at {MAX_PAGES} pages"
            return result
        result.findings = risk_findings(events)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Okta risk events read failed: %s", type(exc).__name__)
        result.error = f"Okta: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


Reader = Callable[[str], Awaitable[RiskRead]]


async def sync(db: AsyncSession, organization_id: uuid.UUID, *, reader: Reader = read_risk_events) -> dict[str, int]:
    """Read every connected Okta integration the source keeps and record its identities at risk. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import (excluded_integrations,
                                                  integration_excluded,
                                                  platform_connected_ids)
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    connected = await platform_connected_ids(db, (PROVIDER,))
    # #2736: an integration taken off ``okta:sync`` in the drawer is never read nor recorded.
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
        read = await reader(str(token).strip())
        if read.error:
            logger.info("CTEM Okta risk read unread on %s: %s", integration_id, read.error)
            counts["failed"] += 1
            continue
        done = await ctem_code_findings.record_findings(
            db, read.findings, organization_id=organization_id, spec=OKTA_RISK
        )
        await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
    return counts


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_SECONDS = 3600
_SLOT_KEY = "ctem:okta-risk-sync"
_RUNNING: set[asyncio.Task[Any]] = set()
_TASK_NAME = "ctem-okta-risk-sync"


async def _take_slot(seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY, "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def source_off() -> bool:
    """Whether ``okta:sync`` is excluded from path 10 (off by default): then no slot is taken and Okta is not read."""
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
                return True
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return is_excluded(excluded, TRIGGER_PATH, PROVIDER, SOURCE_KIND)


async def _run() -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync(db, primary.id)
        logger.info("CTEM Okta risk sync: %s", counts)
    except Exception:
        logger.warning("CTEM Okta risk sync failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start, detached, the hourly Okta risk read when the source is on and the slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    if any(t.get_name() == _TASK_NAME and not t.done() for t in _RUNNING):
        return False
    if await source_off():
        return False
    if not await _take_slot(CADENCE_SECONDS):
        return False
    task = asyncio.create_task(_run(), name=_TASK_NAME)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return True
