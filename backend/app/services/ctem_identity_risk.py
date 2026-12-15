# SPDX-License-Identifier: Apache-2.0

"""Entra ID Protection risky accounts as path 10 CTEM signals (#3927, slice 3).

Once a day, each connected Microsoft Entra ID integration the signal sources
drawer keeps on ``entra:sync`` is read whole: the users Identity Protection
flags at risk or confirmed compromised (``/identityProtection/riskyUsers``)
and the open leaked-credentials detections
(``/identityProtection/riskDetections``). An account is one finding when its
risk is high, when it is confirmed compromised, or when Microsoft found its
credentials in a leak: one path 10 signal (``credential_leak``, lens
``inside``, subject the account's user principal name) per account, so one
case per account. An account a whole read no longer lists (its risk
remediated or dismissed in Entra) closes its case members; a read that failed
or was cut records and closes nothing.

The evidence names the risk level, state and detail, the detection types and
the account ids; no credential is ever read (Identity Protection exposes
none). Read only: nothing is written to Entra ID (confirming or dismissing a
risk stays an agent tool behind a person's decision). Never runs on copilot.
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

PROVIDER = "entra"
TRIGGER_PATH = "credential_leak"
LENS = "inside"
SUBJECT_KIND = "identity"
#: The kind of the source on the drawer: ``entra:sync``.
SOURCE_KIND = "sync"
#: The risk states that keep an account open; any other (remediated, dismissed, none) closes it.
OPEN_STATES = frozenset({"atrisk", "confirmedcompromised"})
#: The detection type Identity Protection writes when it finds an account's credentials in a leak.
LEAKED_CREDENTIALS = "leakedcredentials"
#: Pages read at most per collection: past it the read is cut (and closes nothing).
MAX_PAGES = 100
PAGE_SIZE = 500
_GRAPH = "https://graph.microsoft.com/"


@dataclass
class RiskyAccount:
    """One account Identity Protection holds at risk, with what made it a finding."""

    user_id: str
    upn: str
    display_name: str = ""
    risk_level: str = ""
    risk_state: str = ""
    risk_detail: str = ""
    risk_updated: str = ""
    detections: list[str] = field(default_factory=list)
    leaked: bool = False

    def as_record(self, group: str) -> dict[str, Any]:
        return {
            "external_id": f"{group}:{self.user_id}",
            "user_id": self.user_id,
            "upn": self.upn,
            "display_name": self.display_name,
            "risk_level": self.risk_level,
            "risk_state": self.risk_state,
            "risk_detail": self.risk_detail,
            "risk_updated": self.risk_updated,
            "detections": list(self.detections),
            "leaked_credentials": self.leaked,
        }


@dataclass
class IdentityRead:
    """The accounts read from one integration, or the reason the read failed."""

    accounts: list[RiskyAccount] = field(default_factory=list)
    error: str = ""


def _text(value: object) -> str:
    return str(value or "").strip()


def risky_accounts(users: list[Mapping[str, Any]], detections: list[Mapping[str, Any]]) -> list[RiskyAccount]:
    """The accounts that are findings (pure): high risk, confirmed compromised or leaked credentials.

    A medium or low risk with no leak is left to Entra's own policies: it is no case.
    """
    leaks: dict[str, set[str]] = {}
    names: dict[str, tuple[str, str]] = {}
    for d in detections:
        uid = _text(d.get("userId"))
        if not uid or _text(d.get("riskState")).lower() not in OPEN_STATES:
            continue
        leaks.setdefault(uid, set()).add(_text(d.get("riskEventType")))
        names.setdefault(uid, (_text(d.get("userPrincipalName")).lower(), _text(d.get("userDisplayName"))))
    out: dict[str, RiskyAccount] = {}
    for u in users:
        uid = _text(u.get("id"))
        state = _text(u.get("riskState")).lower()
        if not uid or state not in OPEN_STATES:
            continue
        level = _text(u.get("riskLevel")).lower()
        types = leaks.get(uid, set())
        leaked = any(t.lower() == LEAKED_CREDENTIALS for t in types)
        if level != "high" and state != "confirmedcompromised" and not leaked:
            continue
        out[uid] = RiskyAccount(
            user_id=uid,
            upn=_text(u.get("userPrincipalName")).lower(),
            display_name=_text(u.get("userDisplayName")),
            risk_level=level,
            risk_state=_text(u.get("riskState")),
            risk_detail=_text(u.get("riskDetail")),
            risk_updated=_text(u.get("riskLastUpdatedDateTime")),
            detections=sorted(t for t in types if t),
            leaked=leaked,
        )
    # A leaked-credentials detection on an account the risky users list does not carry still counts.
    for uid, types in leaks.items():
        if uid in out or not any(t.lower() == LEAKED_CREDENTIALS for t in types):
            continue
        upn, name = names.get(uid, ("", ""))
        out[uid] = RiskyAccount(
            user_id=uid, upn=upn, display_name=name, risk_state="atRisk", detections=sorted(types), leaked=True
        )
    return [out[k] for k in sorted(out)]


def identity_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 10 signal of one risky account (pure), ``None`` without its key or its account name."""
    external_id = _text(finding.get("external_id"))
    upn = _text(finding.get("upn")).lower()
    if not external_id or not upn:
        return None
    evidence: dict[str, Any] = {"event": "entra_risky_user", "account_login": upn}
    facts = {
        "user_id": _text(finding.get("user_id")),
        "display_name": _text(finding.get("display_name")),
        "risk_level": _text(finding.get("risk_level")),
        "risk_state": _text(finding.get("risk_state")),
        "risk_detail": _text(finding.get("risk_detail")),
        "risk_last_updated": _text(finding.get("risk_updated")),
    }
    evidence.update({k: v for k, v in facts.items() if v and v.lower() not in ("none", "unknown")})
    detections = [d for d in finding.get("detections") or [] if _text(d)]
    if detections:
        evidence["risk_detections"] = detections
    evidence["leaked_credentials"] = bool(finding.get("leaked_credentials"))
    evidence["assets"] = list(dict.fromkeys(a for a in (upn, facts["user_id"]) if a))
    return {"external_id": external_id, "ref": upn, "label": upn, "evidence": evidence}


#: The Entra ID Protection findings of the daily sync: path 10, lens inside, source ``entra:sync``.
ENTRA_RISK = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, identity_signal_fields, source_kind=SOURCE_KIND)


class _CutReadError(Exception):
    """A paged read that failed or was cut: it records and closes nothing."""


GetJson = Callable[..., Awaitable[tuple[dict[str, Any] | None, str | None]]]


async def _collection(get_json: GetJson, path: str, action: str, params: dict[str, Any]) -> list[Mapping[str, Any]]:
    items: list[Mapping[str, Any]] = []
    url, query = path, {"$top": PAGE_SIZE, **params}
    for _page in range(MAX_PAGES):
        data, err = await get_json(url, action, params=query)
        if err or data is None:
            raise _CutReadError(err or f"Entra: {action} unread")
        rows = data.get("value") if isinstance(data, Mapping) else None
        items.extend(r for r in (rows if isinstance(rows, list) else []) if isinstance(r, Mapping))
        next_link = _text(data.get("@odata.nextLink")) if isinstance(data, Mapping) else ""
        if not next_link:
            return items
        # The next page is followed on Microsoft Graph only, never on a host the answer names.
        if not next_link.startswith(_GRAPH):
            raise _CutReadError(f"Entra: {action} next page outside Microsoft Graph")
        url, query = next_link, {}
    raise _CutReadError(f"Entra: {action} cut at {MAX_PAGES} pages")


async def read_entra(token: str, *, get_json: GetJson | None = None) -> IdentityRead:
    """The risky accounts of one Entra ID tenant, read whole; never raises."""
    result = IdentityRead()
    if get_json is None:
        from app.integrations.providers.entra._common import EntraClient

        get_json = EntraClient(token).get_json
    try:
        users = await _collection(
            get_json,
            "/identityProtection/riskyUsers",
            "list risky users",
            {"$filter": "riskState eq 'atRisk' or riskState eq 'confirmedCompromised'"},
        )
        detections = await _collection(
            get_json,
            "/identityProtection/riskDetections",
            "list leaked credentials detections",
            {"$filter": "riskEventType eq 'leakedCredentials'"},
        )
        result.accounts = risky_accounts(users, detections)
    except _CutReadError as cut:
        result.error = str(cut)
    except Exception as exc:  # reported, never guessed
        logger.warning("Entra ID Protection read failed: %s", type(exc).__name__)
        result.error = f"Entra: {type(exc).__name__}"
    return result


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
_SLOT_KEY = "ctem:identity-risk-sync:entra"
_RUNNING: set[asyncio.Task[Any]] = set()


async def _set_slot(seconds: int, *, only_free: bool) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY, "1", nx=only_free, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def sync_entra(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected Entra ID integration not taken off ``entra:sync`` and record its accounts."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import (excluded_integrations,
                                                  integration_excluded,
                                                  platform_connected_ids)
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    connected = await platform_connected_ids(db, (PROVIDER,))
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
        read = await read_entra(str(token).strip())
        if read.error:
            logger.info("CTEM Entra ID Protection sync unread on %s: %s", integration_id, read.error)
            counts["failed"] += 1
            continue
        # One group per integration, read whole: an account it no longer lists closes.
        findings = {integration_id: [a.as_record(integration_id) for a in read.accounts]}
        done = await ctem_code_findings.record_findings(db, findings, organization_id=organization_id, spec=ENTRA_RISK)
        await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
    return counts


async def source_off() -> bool:
    """Whether ``entra:sync`` is off on path 10 (default off: until an administrator includes it)."""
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
            counts = await sync_entra(db, primary.id)
        if counts["failed"]:
            await _set_slot(BACKOFF_SECONDS, only_free=False)
        logger.info("CTEM Entra ID Protection sync: %s", counts)
    except Exception:
        await _set_slot(BACKOFF_SECONDS, only_free=False)
        logger.warning("CTEM Entra ID Protection sync failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start, detached, the daily Entra ID Protection read when its slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    if any(not t.done() for t in _RUNNING):
        return False
    if await source_off():
        return False
    if not await _set_slot(CADENCE_HOURS * 3600, only_free=True):
        return False
    task = asyncio.create_task(_run(), name="ctem-identity-risk-sync:entra")
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return True
