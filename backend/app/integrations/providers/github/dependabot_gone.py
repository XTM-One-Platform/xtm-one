# SPDX-License-Identifier: Apache-2.0

"""Close the case members of Dependabot alerts GitHub deleted (#4224) or closed (#4356).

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
- a 200 whose ``state`` is ``fixed``, ``dismissed`` or ``auto_dismissed`` (#4356)
  closes the member with the reason ``alert <state> at GitHub``, with the time
  GitHub gives when present: the closing delivery for that alert was missed
  (lost, or processed before the signal existed). A ``fixed`` or ``auto_dismissed``
  alert is first checked against its manifest on the default branch, as a webhook
  delivery is (#4493, ``dependabot_close_guard``): still vulnerable records a
  ``source_contradiction`` and keeps the member open, unread closes nothing; a
  person's ``dismissed`` closes as it reads. A 200 ``open`` stays present;
- a 403, an error, a listing that did not answer or no credential closes nothing
  and is counted as an error: the next run tries again;
- each CLOSED member of an open case, or of a case resolved by a source close,
  whose alert number is in that open listing reopens (#4363): GitHub reopened
  the alert and the delivery was missed or predates the reopen path
  (``member_reopen.reopen_signal_members``), so no operator acts;
- except an archived repository (#4330): GitHub answers its listing 403 "Dependabot
  alerts are not available for archived repositories". When the inventory record
  of the repository carries the lifecycle tag ``archived`` (#4186), each member
  closes with the evidence ``asset archived`` (the record, the source, the read
  time) and no error is counted; without that tag nothing closes, as before.

Reads only (the Dependabot alerts REST API); nothing is written to GitHub. The
close goes through ``member_close.close_signal_members``, so a case whose last
open member closes is resolved on a provider re-scan, as for any close at source.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
#: The alert answered 200 in a closed state (#4356).
CLOSED = "closed"

#: The closed states of a Dependabot alert (the states behind ``DEPENDABOT_CLOSING_EVENTS``), with the
#: field that carries when GitHub closed it.
CLOSED_STATES: dict[str, str] = {
    "fixed": "fixed_at",
    "dismissed": "dismissed_at",
    "auto_dismissed": "auto_dismissed_at",
}
#: The evidence of a member closed because its alert is closed at GitHub (#4356).
CLOSED_EVIDENCE = "alert closed at GitHub"
#: The closed states the manifest guard checks before a close (#4493): a rule or the dependency graph, never a
#: person; a person's ``dismissed`` closes as it reads (``dependabot_close_guard.GUARDED_EVENTS``).
GUARDED_STATES: tuple[str, ...] = ("fixed", "auto_dismissed")


@dataclass(frozen=True)
class Member:
    """One open case member a Dependabot signal holds."""

    external_id: str
    repository: str
    number: str
    ghsa_id: str = ""
    package: str = ""
    #: #4442: the advisory score keys its evidence holds now, ``((key, value), ...)``.
    scores: tuple[tuple[str, Any], ...] = ()


#: #4442: the evidence keys the advisory's scores are kept under (``advisory_score_evidence``).
SCORE_KEYS: tuple[str, ...] = ("cvss_base_score", "cvss_version", "epss")


@dataclass
class Listing:
    """The repository's open alerts, ``ok`` False when the listing did not answer.

    ``archived`` (#4330): GitHub refused the listing because the repository is archived.
    """

    ok: bool
    open_alerts: list[Mapping[str, Any]] = field(default_factory=list)
    archived: bool = False
    #: Alert number -> what its by-number read said of a :data:`CLOSED` alert ("fixed on <time>", #4356).
    closed: dict[str, str] = field(default_factory=dict)
    #: Alert number -> the body of a :data:`CLOSED` alert's by-number read, for the manifest guard (#4493).
    closed_alerts: dict[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class Close:
    """A member to close, the reason the history writes and its evidence (#4330)."""

    external_id: str
    reason: str
    evidence: str = ""


#: The evidence of a member closed because its repository is archived (``close_reasons.ARCHIVED``).
ARCHIVED_EVIDENCE = "asset archived"


def _text(value: Any) -> str:
    return str(value or "").strip()


#: What GitHub's 403 says of an archived repository's Dependabot alerts (lower case).
ARCHIVED_MESSAGE = "not available for archived repositories"


def archived_refusal(status: int, body: Any) -> bool:
    """Whether a Dependabot read was refused because the repository is archived (pure, #4330)."""
    message = _text(body.get("message") if isinstance(body, dict) else body).lower()
    return status == 403 and ARCHIVED_MESSAGE in message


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
        scores=tuple((k, evidence[k]) for k in SCORE_KEYS if k in evidence),
    )


def score_refresh(member: Member, alert: Mapping[str, Any] | None) -> dict[str, Any]:
    """#4442: the advisory score keys *alert* gives that *member*'s evidence lacks or holds otherwise (pure).

    A signal stored before #4370 kept no CVSS, and one stored before #4442 no CVSS version; the
    daily pass reads the repository's open alerts anyway, so their advisory fills the evidence in.
    A score the advisory no longer gives is kept, never erased.
    """
    from .deliveries import advisory_score_evidence

    if not isinstance(alert, Mapping):
        return {}
    fresh = advisory_score_evidence(_obj(alert.get("security_advisory")))
    held = dict(member.scores)
    return {k: v for k, v in fresh.items() if held.get(k) != v}


async def refresh_scores(db: AsyncSession, organization_id: uuid.UUID, members: list[Member], listing: Listing) -> int:
    """#4442: write the advisory scores of the open alerts into their members' signal evidence; how many changed."""
    from app.models.ctem_signal import CtemSignal

    by_number = {_text(a.get("number")): a for a in listing.open_alerts}
    changed = 0
    for member in members:
        delta = score_refresh(member, by_number.get(member.number))
        if not delta:
            continue
        rows = (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == "github",
                    CtemSignal.source_external_id == member.external_id,
                )
            )
        ).scalars()
        for row in rows:
            # A new dict, so the JSON column is written.
            row.evidence = {**(row.evidence if isinstance(row.evidence, dict) else {}), **delta}
            changed += 1
    return changed


def _obj(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def closed_state(body: Any) -> str:
    """What a by-number read says of a closed alert, ``""`` when it is not closed (pure, #4356).

    ``"fixed on 2026-12-08T13:00:00Z"``, or the state alone when GitHub gives no time.
    """
    body = _obj(body)
    state = _text(body.get("state")).lower()
    if state not in CLOSED_STATES:
        return ""
    at = _text(body.get(CLOSED_STATES[state]))
    return f"{state} on {at}" if at else state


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


def decide(
    members: Iterable[Member], listing: Listing, reads: Mapping[str, str], archived: str = ""
) -> tuple[list[Close], int]:
    """``(the members to close, the reads that failed)`` for one repository (pure).

    *reads* maps a member's alert number to :data:`PRESENT`, :data:`GONE`,
    :data:`CLOSED` (the state in ``listing.closed``, #4356) or :data:`UNREADABLE`.
    Nothing closes when the listing did not answer: a 404 is then not told apart
    from a repository the credential no longer reads. *archived* is the close
    reason when the inventory states the repository archived (#4330): a listing
    GitHub refused for that reason then closes every member, no error.
    """
    members = list(members)
    if listing.archived and archived:
        return [Close(m.external_id, f"{archived}, alert {m.number}"[:300], ARCHIVED_EVIDENCE) for m in members], 0
    errors = sum(1 for m in members if reads.get(m.number) == UNREADABLE)
    if not listing.ok:
        return [], errors or len(members)
    out: list[Close] = []
    for member in members:
        read = reads.get(member.number)
        if read == CLOSED:
            state, _, at = _text(listing.closed.get(member.number)).partition(" on ")
            when = f" on {at}" if at else ""
            reason = f"alert {state or 'closed'} at GitHub{when}: {member.repository} alert {member.number}"
            out.append(Close(member.external_id, reason[:300], CLOSED_EVIDENCE))
            continue
        if read != GONE:
            continue
        by = _superseding(member, listing.open_alerts)
        reason = f"{GONE_REASON} (superseded by alert {by})" if by else GONE_REASON
        out.append(Close(member.external_id, f"{reason}: {member.repository} alert {member.number}"))
    return out, errors


#: ``GET`` of a GitHub API path: ``(status, json body)``; raises on a transport failure.
Get = Callable[[str], Awaitable[tuple[int, Any]]]
#: The manifest guard of a closed alert (#4493): the delivery-shaped payload in, the guard's verdict out.
Guard = Callable[[Mapping[str, Any]], Awaitable[Any]]


def guarded_payload(repository: str, alert: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The delivery-shaped payload ``dependabot_close_guard.check`` reads, ``None`` when not guarded (pure, #4493).

    Only a ``fixed`` or ``auto_dismissed`` alert is guarded (:data:`GUARDED_STATES`); the REST alert
    body carries the dependency and the vulnerability the webhook does. The default branch is left
    empty: the guard then reads the repository's ``HEAD``, its default branch.
    """
    body = _obj(alert)
    if _text(body.get("state")).lower() not in GUARDED_STATES:
        return None
    return {"alert": body, "repository": {"full_name": repository, "default_branch": ""}}


async def _default_guard(payload: Mapping[str, Any]) -> Any:
    from . import dependabot_close_guard as guard

    return await guard.check(payload, None)


async def read_repository(get: Get, repository: str, members: list[Member]) -> tuple[Listing, dict[str, str]]:
    """The repository's open alerts, then each member's alert by number."""
    repo = "/".join(quote(part, safe="") for part in repository.split("/", 1))
    try:
        status, body = await get(f"/repos/{repo}/dependabot/alerts?state=open&per_page=100")
    except Exception:
        logger.info("CTEM Dependabot gone: the open alerts of %s were not listed", repository, exc_info=True)
        status, body = 0, None
    alerts = body if status == 200 and isinstance(body, list) else []
    listing = Listing(
        ok=status == 200,
        open_alerts=[a for a in alerts if isinstance(a, dict)],
        archived=archived_refusal(status, body),
    )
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
            status, alert = await get(f"/repos/{repo}/dependabot/alerts/{quote(member.number, safe='')}")
        except Exception:
            status, alert = 0, None
        if status == 200:
            # Closed at GitHub while its closing delivery was missed (#4356); an open alert stays present.
            state = closed_state(alert)
            if state:
                listing.closed[member.number] = state
                listing.closed_alerts[member.number] = _obj(alert)
            reads[member.number] = CLOSED if state else PRESENT
        else:
            reads[member.number] = GONE if status == 404 else UNREADABLE
    return listing, reads


async def open_members(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[Member]]:
    """The open members Dependabot signals hold, per repository full name."""
    return await _members(db, organization_id, open_=True)


async def closed_members(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[Member]]:
    """The closed members Dependabot signals hold on an open or resolved case, per repository (#4363).

    A case a person closed otherwise (accepted risk, a false positive) is not read: the
    daily pass only heals what a source close left behind.
    """
    return await _members(db, organization_id, open_=False)


async def _members(db: AsyncSession, organization_id: uuid.UUID, *, open_: bool) -> dict[str, list[Member]]:
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    query = (
        select(CtemSignal.source_external_id, CtemSignal.evidence)
        .join(
            CtemCaseIssue,
            (CtemCaseIssue.case_id == CtemSignal.case_id)
            & (CtemCaseIssue.source == SIGNAL_SOURCE)
            & (CtemCaseIssue.external_id == cast(CtemSignal.id, String))
            & CtemCaseIssue.open.is_(open_),
        )
        .where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == "github",
            CtemSignal.case_id.is_not(None),
        )
    )
    if not open_:
        query = query.join(CtemCase, CtemCase.id == CtemCaseIssue.case_id).where(
            CtemCase.state.in_((*OPEN_STATES, "resolved"))
        )
    rows = (await db.execute(query)).all()
    out: dict[str, list[Member]] = {}
    seen: set[str] = set()
    for external_id, evidence in rows:
        member = member_of(external_id, evidence if isinstance(evidence, dict) else {})
        if member is None or member.external_id in seen:
            continue
        seen.add(member.external_id)
        out.setdefault(member.repository, []).append(member)
    return out


async def archived_reason(db: AsyncSession, organization_id: uuid.UUID, repository: str, now: datetime) -> str:
    """The close reason of an archived repository's members, ``""`` unless the inventory states the end (#4330).

    Read from the stored records under the case retire rule (``ctem_case_asset_retire``): every
    record of the repository carries a lifecycle tag; an activity status alone never counts.
    """
    from app.services.ctem.cases import case_asset_retire as retire
    from app.services.ctem.risks import close_reasons

    key = retire.subject_key(repository)
    hit = (await retire._retired(db, organization_id, [key])).get(key)
    if hit is None or hit.evidence != close_reasons.ARCHIVED:
        return ""
    return f"{close_reasons.ARCHIVED}: {repository} ({hit.detail()}, archived, read {now:%Y-%m-%dT%H:%M:%SZ})"


#: The reason a member the daily pass reopens carries, as the case history shows it (#4363).
REOPEN_REASON = "alert open again at GitHub"


def to_reopen(closed: Iterable[Member], listing: Listing) -> list[Close]:
    """The closed members whose alert the repository's open listing holds (pure, #4363).

    Nothing reopens when the listing did not answer: a member is reopened only on GitHub's word.
    """
    if not listing.ok:
        return []
    open_numbers = {_text(a.get("number")) for a in listing.open_alerts}
    return [
        Close(m.external_id, f"{REOPEN_REASON}: {m.repository} alert {m.number}"[:300])
        for m in closed
        if m.number in open_numbers
    ]


async def run_pass(
    db: AsyncSession,
    organization_id: uuid.UUID,
    get: Get,
    *,
    deadline: float | None = None,
    after: str = "",
    close: Callable[..., Awaitable[int]] | None = None,
    archived: Callable[[str], Awaitable[str]] | None = None,
    reopen: Callable[..., Awaitable[int]] | None = None,
    guard: Guard | None = None,
    contradict: Callable[..., Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """One run over the repositories from *after* on, in name order; the counts and where it stopped.

    *after* is a previous run's ``stopped_at``: a repository that run did not finish (not started,
    or cut by the deadline inside it), so it is read again here (#4506 review); its closes are idempotent.

    *archived* answers the close reason of a repository the inventory states archived (#4330),
    ``""`` otherwise; read only when GitHub refuses the listing for that reason. *reopen*
    (#4363) reopens a closed member whose alert the open listing holds again. *guard* (#4493):
    a ``fixed`` or ``auto_dismissed`` alert is checked against its manifest on the default branch,
    as a webhook delivery is (``dependabot_close_guard.check``): ``close`` closes with the
    guard's note, ``contradiction`` records a ``source_contradiction`` (*contradict*) and keeps the
    member open, ``unread`` closes nothing and counts an error. A person's ``dismissed`` closes as before.
    """
    from app.services.ctem.cases import case_publish, member_close, member_reopen, source_contradiction
    from app.services.ctem.scoping import pending_events

    from . import dependabot_close_guard as close_guard

    close = close or member_close.close_signal_members
    reopen = reopen or member_reopen.reopen_signal_members
    guard = guard or _default_guard
    contradict = contradict or source_contradiction.record_source_contradiction
    now = datetime.now(UTC)

    async def _archived(repository: str) -> str:
        return await archived_reason(db, organization_id, repository, now)

    archived = archived or _archived
    by_repository = await open_members(db, organization_id)
    closed_by_repository = await closed_members(db, organization_id)
    counts: dict[str, Any] = {
        "repositories": 0,
        "read": 0,
        "closed": 0,
        "superseded": 0,
        "archived": 0,
        "reopened": 0,
        "closed_at_source": 0,
        "contradicted": 0,
        "scores_refreshed": 0,
        "errors": 0,
    }
    pending = pending_events.PendingEvents()
    stopped_at = ""
    names = [r for r in sorted({*by_repository, *closed_by_repository}) if r >= after]
    for index, repository in enumerate(names):
        if index >= MAX_REPOSITORIES or (deadline is not None and time.monotonic() >= deadline):
            stopped_at = repository
            break
        members = by_repository.get(repository, [])
        listing, reads = await read_repository(get, repository, members)
        reason = await archived(repository) if listing.archived else ""
        closes, errors = decide(members, listing, reads, reason) if members else ([], 0)
        if members and listing.ok:
            counts["scores_refreshed"] += await refresh_scores(db, organization_id, members, listing)
        if not members and not listing.ok and not listing.archived:
            # A repository read only for its closed members: its listing failing is one error.
            errors = 1
        counts["repositories"] += 1
        counts["read"] += len(reads)
        counts["errors"] += errors
        cut = False
        for item in closes:
            note = item.reason
            if item.evidence == CLOSED_EVIDENCE:
                number = item.external_id.rpartition(":")[2]
                payload = guarded_payload(repository, listing.closed_alerts.get(number))
                if payload is not None:
                    # #4502 review: each guard read is a manifest fetch, inside a pass whose deadline was
                    # only read between repositories. Past it the repository stops here and commits what
                    # it closed; its other members are read again at the next round (idempotent).
                    if deadline is not None and time.monotonic() >= deadline:
                        cut = True
                        break
                    try:
                        verdict = await _bounded(guard(payload), deadline)
                    except TimeoutError:
                        counts["errors"] += 1
                        cut = True
                        break
                    action = getattr(verdict, "action", close_guard.UNREAD)
                    if action == close_guard.CONTRADICTION:
                        counts["contradicted"] += await contradict(
                            db,
                            organization_id=organization_id,
                            provider="github",
                            external_id=item.external_id,
                            reason=getattr(verdict, "note", "") or note,
                            evidence=getattr(verdict, "facts", None) or {},
                        )
                        continue
                    if action != close_guard.CLOSE:
                        # The manifest was not read: nothing closes on doubt, the next run tries again.
                        counts["errors"] += 1
                        continue
                    note = f"{note}; {getattr(verdict, 'note', '')}".strip("; ")[:300]
            closed = await close(
                db,
                organization_id=organization_id,
                provider="github",
                external_id=item.external_id,
                events=pending,
                note=note,
            )
            counts["closed"] += closed
            if closed and item.evidence == ARCHIVED_EVIDENCE:
                counts["archived"] += closed
            elif closed and item.evidence == CLOSED_EVIDENCE:
                counts["closed_at_source"] += closed
            elif closed and "superseded by" in item.reason:
                counts["superseded"] += closed
        if cut:
            await db.commit()
            stopped_at = repository
            break
        for item in to_reopen(closed_by_repository.get(repository, []), listing):
            counts["reopened"] += await reopen(
                db,
                organization_id=organization_id,
                provider="github",
                external_id=item.external_id,
                events=pending,
                note=item.reason,
            )
        await db.commit()
    await case_publish.publish_pending(pending)
    counts["stopped_at"] = stopped_at
    return counts


#: Past the pass deadline, how long one guard read may still run before it is given up (inside the cycle's grace).
GUARD_GRACE_SECONDS = 5.0


async def _bounded(read: Awaitable[Any], deadline: float | None) -> Any:
    """*read*, given up with :class:`TimeoutError` once the deadline and the guard grace have run."""
    if deadline is None:
        return await read
    return await asyncio.wait_for(read, timeout=max(deadline - time.monotonic(), 0.0) + GUARD_GRACE_SECONDS)


def github_get(token: str, client: Any) -> Get:
    """A :data:`Get` on the GitHub REST API with *token*."""
    from app.integrations.providers.github._common import GITHUB_API
    from app.services.inventory.connectors.code import GITHUB, _get, _headers

    headers = _headers(GITHUB, token)

    async def get(path: str) -> tuple[int, Any]:
        resp = await _get(client, f"{GITHUB_API}{path}", headers)
        try:
            # A 403 body says why (an archived repository, #4330); any other refusal's body is ignored.
            body = resp.json() if resp.status_code in (200, 403) else None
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
    from app.services.organizations import get_primary

    from . import dependabot_close_guard as guard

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
