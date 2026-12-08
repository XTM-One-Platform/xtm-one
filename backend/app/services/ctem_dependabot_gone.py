# SPDX-License-Identifier: Apache-2.0

"""Close the case members of Dependabot alerts GitHub deleted (#4224).

GitHub sends no webhook when it deletes a Dependabot alert: an advisory whose
vulnerable range is revised makes Dependabot drop alert N and raise a new alert
M for the same GHSA. The closing deliveries (``DEPENDABOT_CLOSING_EVENTS``:
``fixed``, ``dismissed``, ``auto_dismissed``) never come for N, so its case
member stayed open next to M's, with the same CVE, and a by-number read of N
answers 404.

This pass reads, once a day, each open case member a Dependabot signal holds:

- the repository's open alerts are listed first with the same credential: that
  read answering is what proves the repository's alerts are readable;
- each member's alert is then read by number. A 404 while the listing answered
  closes the member with the reason ``alert deleted at GitHub``, and ``superseded
  by alert M`` when the repository holds an open alert of the same GHSA (and the
  same package when both name one); M's member stays as it is;
- a 403, an error, a listing that did not answer or no credential closes nothing
  and is counted as an error: the next run tries again.

Reads only (the Dependabot alerts REST API); nothing is written to GitHub. The
close goes through ``ctem_case_loop.close_signal_members``, so a case whose last
open member closes is resolved on a provider re-scan, as for any close at source.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The reason a member closes on, as the case history shows it.
GONE_REASON = "alert deleted at GitHub"
#: How often the pass runs, in hours.
CADENCE_HOURS = 24
#: Repositories one run reads at most; the rest waits for the cursor's next run.
MAX_REPOSITORIES = 50
#: Members read by number per repository at most.
MAX_MEMBERS_PER_REPOSITORY = 50
_SLOT_KEY = "ctem:dependabot-gone:pass"
#: The repository the last cut run stopped before (repositories are read in name order).
_CURSOR_KEY = "ctem:dependabot-gone:cursor"
_CURSOR_SECONDS = 2 * 24 * 3600

#: The outcomes of one by-number read.
PRESENT = "present"
GONE = "gone"
UNREADABLE = "unreadable"


@dataclass(frozen=True)
class Member:
    """One open case member a Dependabot signal holds."""

    external_id: str
    repository: str
    number: str
    ghsa_id: str = ""
    package: str = ""


@dataclass
class Listing:
    """The repository's open alerts, ``ok`` False when the listing did not answer."""

    ok: bool
    open_alerts: list[Mapping[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Close:
    """A member to close and the reason the history writes."""

    external_id: str
    reason: str


def _text(value: Any) -> str:
    return str(value or "").strip()


def member_of(external_id: str | None, evidence: Mapping[str, Any] | None) -> Member | None:
    """The :class:`Member` of a Dependabot signal, ``None`` for any other signal (pure)."""
    evidence = evidence or {}
    if not _text(evidence.get("event")).startswith("dependabot_alert."):
        return None
    _, _, number = _text(external_id).rpartition(":")
    repository = _text(evidence.get("repository"))
    if not number or "/" not in repository:
        return None
    return Member(
        external_id=_text(external_id),
        repository=repository,
        number=number,
        ghsa_id=_text(evidence.get("ghsa_id")),
        package=_text(evidence.get("affected_package")),
    )


def _obj(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _superseding(member: Member, open_alerts: Iterable[Mapping[str, Any]]) -> str | None:
    """The number of an open alert of the same GHSA (and package when both name one), ``None`` without one."""
    if not member.ghsa_id:
        return None
    for alert in open_alerts:
        advisory = _obj(alert.get("security_advisory"))
        number = _text(alert.get("number"))
        if not number or number == member.number or _text(advisory.get("ghsa_id")) != member.ghsa_id:
            continue
        name = _text(_obj(_obj(alert.get("dependency")).get("package")).get("name"))
        if member.package and name and name.lower() != member.package.lower():
            continue
        return number
    return None


def decide(members: Iterable[Member], listing: Listing, reads: Mapping[str, str]) -> tuple[list[Close], int]:
    """``(the members to close, the reads that failed)`` for one repository (pure).

    *reads* maps a member's alert number to :data:`PRESENT`, :data:`GONE` or
    :data:`UNREADABLE`. Nothing closes when the listing did not answer: a 404 is
    then not told apart from a repository the credential no longer reads.
    """
    members = list(members)
    errors = sum(1 for m in members if reads.get(m.number) == UNREADABLE)
    if not listing.ok:
        return [], errors or len(members)
    out: list[Close] = []
    for member in members:
        if reads.get(member.number) != GONE:
            continue
        by = _superseding(member, listing.open_alerts)
        reason = f"{GONE_REASON} (superseded by alert {by})" if by else GONE_REASON
        out.append(Close(member.external_id, f"{reason}: {member.repository} alert {member.number}"))
    return out, errors


#: ``GET`` of a GitHub API path: ``(status, json body)``; raises on a transport failure.
Get = Callable[[str], Awaitable[tuple[int, Any]]]


async def read_repository(get: Get, repository: str, members: list[Member]) -> tuple[Listing, dict[str, str]]:
    """The repository's open alerts, then each member's alert by number."""
    repo = "/".join(quote(part, safe="") for part in repository.split("/", 1))
    try:
        status, body = await get(f"/repos/{repo}/dependabot/alerts?state=open&per_page=100")
    except Exception:
        logger.info("CTEM Dependabot gone: the open alerts of %s were not listed", repository, exc_info=True)
        status, body = 0, None
    alerts = body if status == 200 and isinstance(body, list) else []
    listing = Listing(ok=status == 200, open_alerts=[a for a in alerts if isinstance(a, dict)])
    reads: dict[str, str] = {}
    if not listing.ok:
        return listing, reads
    open_numbers = {_text(a.get("number")) for a in listing.open_alerts}
    to_read: list[Member] = []
    for member in members:
        if member.number in open_numbers:
            reads[member.number] = PRESENT
        else:
            to_read.append(member)
    # The cap counts only the by-number reads, oldest alert first: a member the
    # listing already answered spends nothing, and the order is stable run to run.
    to_read.sort(key=lambda m: (int(m.number) if m.number.isdigit() else 0, m.number))
    for member in to_read[:MAX_MEMBERS_PER_REPOSITORY]:
        try:
            status, _ = await get(f"/repos/{repo}/dependabot/alerts/{quote(member.number, safe='')}")
        except Exception:
            status = 0
        reads[member.number] = PRESENT if status == 200 else GONE if status == 404 else UNREADABLE
    return listing, reads


async def open_members(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[Member]]:
    """The open members Dependabot signals hold, per repository full name."""
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_loop import SIGNAL_SOURCE

    rows = (
        await db.execute(
            select(CtemSignal.source_external_id, CtemSignal.evidence)
            .join(
                CtemCaseIssue,
                (CtemCaseIssue.case_id == CtemSignal.case_id)
                & (CtemCaseIssue.source == SIGNAL_SOURCE)
                & (CtemCaseIssue.external_id == cast(CtemSignal.id, String))
                & CtemCaseIssue.open.is_(True),
            )
            .where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.source_provider == "github",
                CtemSignal.case_id.is_not(None),
            )
        )
    ).all()
    out: dict[str, list[Member]] = {}
    seen: set[str] = set()
    for external_id, evidence in rows:
        member = member_of(external_id, evidence if isinstance(evidence, dict) else {})
        if member is None or member.external_id in seen:
            continue
        seen.add(member.external_id)
        out.setdefault(member.repository, []).append(member)
    return out


async def run_pass(
    db: AsyncSession,
    organization_id: uuid.UUID,
    get: Get,
    *,
    deadline: float | None = None,
    after: str = "",
    close: Callable[..., Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """One run over the repositories after *after*, in name order; the counts and where it stopped."""
    from app.services import ctem_case_loop

    close = close or ctem_case_loop.close_signal_members
    by_repository = await open_members(db, organization_id)
    counts: dict[str, Any] = {"repositories": 0, "read": 0, "closed": 0, "superseded": 0, "errors": 0}
    pending = ctem_case_loop.PendingEvents()
    stopped_at = ""
    names = [r for r in sorted(by_repository) if r > after]
    for index, repository in enumerate(names):
        if index >= MAX_REPOSITORIES or (deadline is not None and time.monotonic() >= deadline):
            stopped_at = repository
            break
        members = by_repository[repository]
        listing, reads = await read_repository(get, repository, members)
        closes, errors = decide(members, listing, reads)
        counts["repositories"] += 1
        counts["read"] += len(reads)
        counts["errors"] += errors
        for item in closes:
            closed = await close(
                db,
                organization_id=organization_id,
                provider="github",
                external_id=item.external_id,
                events=pending,
                note=item.reason,
            )
            counts["closed"] += closed
            if closed and "superseded by" in item.reason:
                counts["superseded"] += closed
        await db.commit()
    await ctem_case_loop.publish_pending(pending)
    counts["stopped_at"] = stopped_at
    return counts


def github_get(token: str, client: Any) -> Get:
    """A :data:`Get` on the GitHub REST API with *token*."""
    from app.services.organization_context_code import GITHUB, GITHUB_API, _get, _headers

    headers = _headers(GITHUB, token)

    async def get(path: str) -> tuple[int, Any]:
        resp = await _get(client, f"{GITHUB_API}{path}", headers)
        try:
            body = resp.json() if resp.status_code == 200 else None
        except ValueError:
            body = None
        return int(resp.status_code), body

    return get


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def scheduled_pass(db: AsyncSession, *, deadline: float | None = None) -> dict[str, Any] | None:
    """The daily run on the primary organization; ``None`` when not due or there is no GitHub credential."""
    from app.core.egress import egress_client
    from app.services import ctem_dependabot_close_guard as guard
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    try:
        client = await _redis()
        if not await client.set(_SLOT_KEY, "1", nx=True, ex=CADENCE_HOURS * 3600):
            return None
        after = _text(await client.get(_CURSOR_KEY))
    except Exception:  # no Redis: the run is idempotent (a closed member is not read again)
        client, after = None, ""
    token = await guard._token(None)
    if not token:
        return None
    async with egress_client(timeout=30) as http:
        counts = await run_pass(db, primary.id, github_get(token, http), deadline=deadline, after=after)
    if client is not None:
        try:
            if counts["stopped_at"]:
                # Cut by the deadline or the cap: go on from there at the next cycle.
                await client.set(_CURSOR_KEY, counts["stopped_at"][:300], ex=_CURSOR_SECONDS)
                await client.delete(_SLOT_KEY)
            else:
                await client.delete(_CURSOR_KEY)
        except Exception:
            logger.debug("CTEM Dependabot gone: cursor not kept", exc_info=True)
    return counts
