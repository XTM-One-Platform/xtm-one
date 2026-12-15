# SPDX-License-Identifier: Apache-2.0

"""SecurityScorecard ratings of tracked suppliers as path 11 CTEM signals (#3927, slice 5).

Once a day, each connected SecurityScorecard integration the signal sources
drawer keeps on ``securityscorecard:sync`` is read whole: every portfolio the
token sees (``GET /portfolios``) and the companies of each
(``GET /portfolios/{id}/companies``), with their score, grade and 30-day score
change. A company is matched to a tracked organization of XTM One by its name
or its domain; an unmatched company is never recorded (a portfolio may follow
companies nobody tracks here). A matched company is one finding when its grade
is D or F (score under :data:`POOR_SCORE`) or when its score dropped by
:data:`SCORE_DROP` points or more over 30 days: one path 11 signal
(``third_party_event``, lens ``world``, subject ``third_party``, the tracked
organization's name) per company, so the scope gate opens a case when a
primary asset depends on that organization and watches it otherwise. A company
a whole read no longer flags (its score recovered, or it left the portfolio)
closes its case members; a read that failed or was cut records and closes
nothing.

Read only: nothing is written to SecurityScorecard (following or unfollowing a
vendor stays the agent tools ``add_securityscorecard_portfolio_company`` and
``remove_securityscorecard_portfolio_company`` behind a person's decision).
Never runs on copilot.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.ctem_code_findings import FindingSpec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

PROVIDER = "securityscorecard"
TRIGGER_PATH = "third_party_event"
LENS = "world"
SUBJECT_KIND = "third_party"
#: The kind of the source on the drawer: ``securityscorecard:sync``.
SOURCE_KIND = "sync"
#: Under this score a company reads grade D or F on SecurityScorecard: a finding.
POOR_SCORE = 70
#: A 30-day score drop of this many points or more is a finding, whatever the grade.
SCORE_DROP = 7
#: Portfolios read at most, and companies per portfolio: past either the read is cut (and closes nothing).
MAX_PORTFOLIOS = 50
MAX_COMPANIES = 5000
_PORTFOLIO_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NAME_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class SupplierRating:
    """One tracked organization's SecurityScorecard rating that is a finding."""

    domain: str
    organization: str
    company: str = ""
    score: float | None = None
    grade: str = ""
    score_change_30d: float | None = None
    industry: str = ""
    relationship: str = ""
    criticality: str = ""
    portfolios: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def as_record(self, group: str) -> dict[str, Any]:
        return {
            "external_id": f"{group}:{self.domain}",
            "domain": self.domain,
            "organization": self.organization,
            "company": self.company,
            "score": self.score,
            "grade": self.grade,
            "score_change_30d": self.score_change_30d,
            "industry": self.industry,
            "relationship": self.relationship,
            "criticality": self.criticality,
            "portfolios": list(self.portfolios),
            "reasons": list(self.reasons),
        }


@dataclass
class RatingsRead:
    """The flagged ratings read from one integration, or the reason the read failed."""

    ratings: list[SupplierRating] = field(default_factory=list)
    error: str = ""


@dataclass(frozen=True)
class TrackedOrganization:
    """The fields of a tracked organization the match and the evidence read."""

    name: str
    relationship: str = ""
    criticality: str = ""


def _text(value: object) -> str:
    return str(value or "").strip()


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def match_key(value: object) -> str:
    """A name or domain reduced to lower-case letters and digits, for the match (pure)."""
    return _NAME_RE.sub("", _text(value).lower())


def _domain_keys(domain: str) -> set[str]:
    """The keys a domain matches on: the whole domain and its label left of the public suffix (pure)."""
    labels = [label for label in domain.split(".") if label]
    keys = {match_key(domain)}
    if len(labels) >= 2:
        keys.add(match_key(labels[-2]))
    return keys - {""}


def match_organization(
    company: Mapping[str, Any], tracked: Mapping[str, TrackedOrganization]
) -> TrackedOrganization | None:
    """The tracked organization a portfolio company is (pure): by name first, then by domain.

    *tracked* is keyed by :func:`match_key` of each organization's name.
    """
    by_name = tracked.get(match_key(company.get("name")))
    if by_name is not None:
        return by_name
    for key in sorted(_domain_keys(_text(company.get("domain")).lower())):
        if key in tracked:
            return tracked[key]
    return None


def flag_reasons(score: float | None, change: float | None) -> list[str]:
    """Why a rating is a finding (pure): a poor grade, a sharp drop, both, or nothing."""
    reasons = []
    if score is not None and score < POOR_SCORE:
        reasons.append("poor_grade")
    if change is not None and change <= -SCORE_DROP:
        reasons.append("score_drop")
    return reasons


def supplier_ratings(
    companies: list[tuple[str, Mapping[str, Any]]], tracked: Mapping[str, TrackedOrganization]
) -> list[SupplierRating]:
    """The ratings that are findings (pure), one per domain, from ``(portfolio name, company)`` pairs."""
    out: dict[str, SupplierRating] = {}
    for portfolio, company in companies:
        domain = _text(company.get("domain")).lower()
        if not domain:
            continue
        org = match_organization(company, tracked)
        if org is None:
            continue
        if domain in out:
            if portfolio and portfolio not in out[domain].portfolios:
                out[domain].portfolios.append(portfolio)
            continue
        score = _number(company.get("score"))
        # The portfolio companies list writes ``last30days_score_change``, the company read ``last30day_score_change``.
        change = _number(company.get("last30days_score_change", company.get("last30day_score_change")))
        reasons = flag_reasons(score, change)
        if not reasons:
            continue
        out[domain] = SupplierRating(
            domain=domain,
            organization=org.name,
            company=_text(company.get("name")),
            score=score,
            grade=_text(company.get("grade")).upper(),
            score_change_30d=change,
            industry=_text(company.get("industry")),
            relationship=org.relationship,
            criticality=org.criticality,
            portfolios=[portfolio] if portfolio else [],
            reasons=reasons,
        )
    return [out[k] for k in sorted(out)]


def rating_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 11 signal of one flagged rating (pure), ``None`` without its key or its organization."""
    external_id = _text(finding.get("external_id"))
    organization = _text(finding.get("organization"))
    domain = _text(finding.get("domain")).lower()
    if not external_id or not organization or not domain:
        return None
    evidence: dict[str, Any] = {"event": "securityscorecard_supplier_rating", "domain": domain}
    facts = {
        "company": _text(finding.get("company")),
        "grade": _text(finding.get("grade")),
        "industry": _text(finding.get("industry")),
        "relationship": _text(finding.get("relationship")),
        "organization_criticality": _text(finding.get("criticality")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    for key in ("score", "score_change_30d"):
        value = _number(finding.get(key))
        if value is not None:
            evidence[key] = value
    portfolios = [p for p in finding.get("portfolios") or [] if _text(p)]
    if portfolios:
        evidence["portfolios"] = portfolios
    evidence["reasons"] = [r for r in finding.get("reasons") or [] if _text(r)]
    evidence["assets"] = list(dict.fromkeys(a for a in (organization, domain) if a))
    return {"external_id": external_id, "ref": organization, "label": organization, "evidence": evidence}


#: The SecurityScorecard ratings of the daily sync: path 11, lens world, source ``securityscorecard:sync``.
SUPPLIER_RATING = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, rating_signal_fields, source_kind=SOURCE_KIND)


class _CutReadError(Exception):
    """A read that failed or was cut: it records and closes nothing."""


#: ``(path, action) -> (json body, error)``: the one GET the read makes, swappable in tests.
GetJson = Callable[[str, str], Awaitable[tuple[dict[str, Any] | None, str | None]]]


def _entries(data: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    rows = data.get("entries") if isinstance(data, Mapping) else None
    return [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, Mapping)]


async def _read(get_json: GetJson, path: str, action: str) -> list[Mapping[str, Any]]:
    data, err = await get_json(path, action)
    if err or data is None:
        raise _CutReadError(err or f"SecurityScorecard: {action} unread")
    return _entries(data)


def _http_get(token: str) -> GetJson:
    from app.core.egress import egress_client
    from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request
    from app.integrations.providers.securityscorecard import (
        SECURITYSCORECARD_API, build_securityscorecard_headers)

    headers = build_securityscorecard_headers(token)

    async def _get(path: str, action: str) -> tuple[dict[str, Any] | None, str | None]:
        async with egress_client(timeout=30) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{SECURITYSCORECARD_API}{path}",
                "SecurityScorecard",
                action,
                headers=headers,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return None, err or f"SecurityScorecard: {action} unread"
        try:
            body = resp.json()
        except ValueError:
            return None, f"SecurityScorecard: {action} answered no JSON"
        return (body if isinstance(body, dict) else {}), None

    return _get


async def read_securityscorecard(
    token: str, tracked: Mapping[str, TrackedOrganization], *, get_json: GetJson | None = None
) -> RatingsRead:
    """The flagged ratings of the tracked organizations one token's portfolios follow, read whole; never raises."""
    result = RatingsRead()
    try:
        get = get_json or _http_get(token)
        portfolios = await _read(get, "/portfolios", "list portfolios")
        if len(portfolios) > MAX_PORTFOLIOS:
            raise _CutReadError(f"SecurityScorecard: portfolios cut at {MAX_PORTFOLIOS}")
        companies: list[tuple[str, Mapping[str, Any]]] = []
        for portfolio in portfolios:
            pid = _text(portfolio.get("id"))
            if not _PORTFOLIO_ID_RE.fullmatch(pid):
                continue
            rows = await _read(get, f"/portfolios/{pid}/companies", f"list the companies of portfolio {pid}")
            if len(rows) > MAX_COMPANIES:
                raise _CutReadError(f"SecurityScorecard: portfolio {pid} cut at {MAX_COMPANIES} companies")
            name = _text(portfolio.get("name")) or pid
            companies.extend((name, row) for row in rows)
        result.ratings = supplier_ratings(companies, tracked)
    except _CutReadError as cut:
        result.error = str(cut)
    except Exception as exc:  # reported, never guessed
        logger.warning("SecurityScorecard ratings read failed: %s", type(exc).__name__)
        result.error = f"SecurityScorecard: {type(exc).__name__}"
    return result


async def tracked_organizations(db: AsyncSession) -> dict[str, TrackedOrganization]:
    """The live tracked organizations, keyed by :func:`match_key` of their name."""
    from app.models.organization import Organization

    rows = (
        await db.execute(
            select(Organization.name, Organization.relationship, Organization.criticality).where(
                Organization.role == "tracked", Organization.archived_at.is_(None)
            )
        )
    ).all()
    out: dict[str, TrackedOrganization] = {}
    for name, relationship, criticality in rows:
        key = match_key(name)
        if key:
            out.setdefault(key, TrackedOrganization(_text(name), _text(relationship), _text(criticality)))
    return out


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
_SLOT_KEY = "ctem:supplier-ratings-sync:securityscorecard"
_RUNNING: set[asyncio.Task[Any]] = set()


async def _set_slot(seconds: int, *, only_free: bool) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY, "1", nx=only_free, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def sync_securityscorecard(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected SecurityScorecard integration not taken off the source and record its ratings."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import (excluded_integrations,
                                                  integration_excluded,
                                                  platform_connected_ids)
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    connected = await platform_connected_ids(db, (PROVIDER,))
    if not connected.get(PROVIDER):
        return counts
    tracked = await tracked_organizations(db)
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
        read = await read_securityscorecard(str(token).strip(), tracked)
        if read.error:
            logger.info("CTEM SecurityScorecard sync unread on %s: %s", integration_id, read.error)
            counts["failed"] += 1
            continue
        # One group per integration, read whole: a company it no longer flags closes.
        findings = {integration_id: [r.as_record(integration_id) for r in read.ratings]}
        done = await ctem_code_findings.record_findings(
            db, findings, organization_id=organization_id, spec=SUPPLIER_RATING
        )
        await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
    return counts


async def source_off() -> bool:
    """Whether ``securityscorecard:sync`` is off on path 11 (default off: until an administrator includes it)."""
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
            counts = await sync_securityscorecard(db, primary.id)
        if counts["failed"]:
            await _set_slot(BACKOFF_SECONDS, only_free=False)
        logger.info("CTEM SecurityScorecard sync: %s", counts)
    except Exception:
        await _set_slot(BACKOFF_SECONDS, only_free=False)
        logger.warning("CTEM SecurityScorecard sync failed", exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> bool:
    """Start, detached, the daily SecurityScorecard read when its slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    if any(not t.done() for t in _RUNNING):
        return False
    if await source_off():
        return False
    if not await _set_slot(CADENCE_HOURS * 3600, only_free=True):
        return False
    task = asyncio.create_task(_run(), name="ctem-supplier-ratings-sync:securityscorecard")
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return True
