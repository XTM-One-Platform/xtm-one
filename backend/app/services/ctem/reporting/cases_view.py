# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases as one viewer sees them: the source products are the only judge (#11613).

Cases are shared by the organization and store no source content
(``models/ctem_case.py``). What a viewer sees is decided here, at read time,
from the viewer's OWN read of OpenCTI and OpenAEV (their own JWT, the same
reads recompute makes, ``cases_view.read_view``). XTM One mirrors no
group, role, marking, organization or scope: whatever the source returns to
that viewer is what they see.

- :func:`viewer_view` is the read, cached per user and vertical in Redis for
  :data:`VIEW_TTL_SECONDS`; the member ids it found are also kept, ids only,
  for :data:`LAST_SEEN_TTL_SECONDS`, so a source that is unreachable later
  still answers which cases the viewer may see (shown with their details
  marked unavailable, never empty and never someone else's).
- :func:`hydrate` renders one case for one viewer: ``None`` when none of its
  member issues is visible to them (absent from lists and counts, 404 on
  read); otherwise every visible issue in full, every other member as a
  ``{"restricted": true}`` row (the OpenCTI "Restricted" pattern), the
  priority, scores, assets and primary assets computed on the visible issues
  only, the member count total with the restricted count, and the history
  with "Restricted" in place of an issue the viewer cannot see.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_stats import DbStats, db_stats_scope
from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services.ctem.assets import (
    case_assets,
    case_check_evidence,
    case_signal_devices,
    identifier_index,
    object_references,
    version_match,
    version_missing,
)
from app.services.ctem.assets.asset_keys import asset_key
from app.services.ctem.assets.product_fixes import product_fixes
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_audit as audit
from app.services.ctem.cases import (
    case_due,
    case_facts,
    evidence_requests,
    person_fix,
    relevance_record,
    review_gate,
    scoping_verdicts,
    source_signals,
    view_generation,
)
from app.services.ctem.cases import case_owner as ctem_case_owner
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_source as ctem_cases_source
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import data_context_loop as data_loop
from app.services.ctem.cases.case_scoping_origin import current_scoping, merged_from
from app.services.ctem.cases.detection_platform import detection_platform
from app.services.ctem.cases.patch_case_title import title_version_gap
from app.services.ctem.core import access as ctem_access
from app.services.ctem.core import case_header_text, own_session
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.core.verticals import VERTICAL_CYBER, normalize_vertical
from app.services.ctem.decisions.remediation_decision import checks_versions
from app.services.ctem.reporting import validation_steps
from app.services.ctem.risks import accepted_presence
from app.services.ctem.scoping import case_relevance, exposure_read, trigger_rules
from app.services.ctem.signals import case_link
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.ticketing import ticketing
from app.services.ctem.validation import validation_scenario as case_scenario

logger = logging.getLogger(__name__)


def _recorded_cves(events: list[Any]) -> dict[str, list[str]]:
    """The CVEs the duplicate sweep recorded on a case it re-keyed (#5606)."""
    return case_relevance.recorded_cves(events)


#: How long one viewer's source read answers before it is read again.
VIEW_TTL_SECONDS = 300
#: How long the ids a viewer was shown decide visibility while a source is unreachable.
LAST_SEEN_TTL_SECONDS = 7 * 24 * 3600
#: The label of an issue the viewer cannot see, as OpenCTI shows it.
RESTRICTED = "Restricted"
#: How long a list read with no view to answer from waits for the background build (#2092):
#: short, a 503 held 10 s on ctem.one was no fail-fast answer (#2139).
LIST_BUILD_WAIT_SECONDS = 2.0
#: The retry delay a list read names when the view is still building after that wait.
LIST_RETRY_AFTER_SECONDS = 30
#: How often a list read waiting on a build another pod holds looks for its result (#2232).
LIST_POLL_SECONDS = 0.25
#: Decoded views kept per worker, by the digest of their stored JSON (#2232).
DECODED_VIEWS_MAX = 16
#: #6299: the decoded states of one viewer's view kept: the current one, and the one before for a read already
#: started on it. Every rebuild has another digest, so one viewer filled the whole memo with old states: on
#: ctem.one one worker process held 64,425 issues, about 15 times the 4,289 of one view.
DECODED_VIEW_STATES = 2
#: How long a viewer's previous view is KEPT (#2232): a build after a case-opening drain outlived
#: :data:`VIEW_TTL_SECONDS` on ctem.one, and an hour still left a 503 when rollouts killed the builds
#: in flight. Kept is not served: a list read serves it only up to :data:`STALE_VIEW_SERVE_SECONDS`.
STALE_VIEW_TTL_SECONDS = 7 * 24 * 3600
#: The oldest previous view a list read answers from, marked stale (#5984): a viewer whose build kept
#: failing was served a 58 h old view as current. Past it the read waits
#: :data:`LIST_BUILD_WAIT_SECONDS` for the build, then answers partial (every product member
#: unjudged), never the old figures.
STALE_VIEW_SERVE_SECONDS = 3600
#: How long the record of a viewer's failing background builds lives without a new failure (#5984).
BUILD_FAILURE_TTL_SECONDS = STALE_VIEW_TTL_SECONDS
#: What a reason of ``products_missing`` means for the viewer (#5984), so an answer explains it.
PRODUCT_MISSING_MEANINGS = {
    "rejected": "the product refused this viewer's identity (401 or 403): its members are refused to this viewer",
    "not_connected": "no account of this viewer is connected to the product: its members are refused to this viewer",
    "timeout": "the product did not answer in time: its members are unjudged, neither listed nor hidden",
    "too_large": "the product could not answer the query: its members are unjudged, neither listed nor hidden",
    "unavailable": "the product could not be read: its members are unjudged, neither listed nor hidden",
}
#: How long one pod's build lock lives without a refresh (#2232): short, so a pod a rollout stops while it
#: builds leaves the lock to the next pod within a minute instead of blocking every build for 15.
BUILD_LOCK_SECONDS = 60
#: How often the building pod extends its lock, well inside :data:`BUILD_LOCK_SECONDS`.
BUILD_LOCK_REFRESH_SECONDS = 20
#: The reasons a product gives about one identity (``cases_source.IDENTITY_REASONS``): the
#: viewer has no access there, so what it did not return is refused, not unjudged (#2113).
_IDENTITY_REASONS = frozenset({"rejected", "not_connected"})


class ViewRebuildingError(Exception):
    """The viewer's view is being rebuilt and no older one can answer (#2092): retry later.

    A list read never builds the whole view on the request: after a case-opening
    drain that build took 400 s on ctem.one.
    """

    def __init__(self, retry_after: int = LIST_RETRY_AFTER_SECONDS) -> None:
        self.retry_after = retry_after
        # #2287: whatever changed the cases (opened, deleted, reset, reconciled), never a guessed cause.
        super().__init__(f"The case list is being rebuilt after a change to the cases; retry in {retry_after} s.")


@dataclass
class ViewerView:
    """What one viewer's own source read returned.

    ``issues`` are the issues they can read (open or closed) with their
    details; ``open_ids`` the open ones among them; ``unavailable`` the
    member ids they were shown before from a product that did not answer now;
    ``missing`` those products; ``complete`` false when a read hit its cap
    (recompute then resolves nothing).
    """

    issues: dict[str, SourceIssue] = field(default_factory=dict)
    open_ids: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)
    missing: list[str] = field(default_factory=list)
    #: Why each product of ``missing`` did not answer this viewer's read (#1852,
    #: ``ctem_cases_source.REASON_*``); a view cached before the field reads ``unavailable``.
    reasons: dict[str, str] = field(default_factory=dict)
    complete: bool = True
    no_access: bool = False
    #: The signal members (``signal:<id>``) this viewer may read, read fresh on
    #: every call and never cached: the signals API judges them, not a product.
    signals: set[str] = field(default_factory=set)
    #: The platforms of the case's checks this viewer has an integration of (#7475), read per case and never cached.
    check_sources: frozenset[str] = frozenset()
    #: What each signal member of ``signals`` is (#1936): its name, path, lens and
    #: source, read fresh with ``signals`` so a row never shows a bare id.
    signal_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: True when this viewer's own OpenCRQ read is available (#936): only then
    #: are the OpenCRQ asset names and scenario ids of a case's exploitation shown.
    opencrq: bool = False
    #: True when this viewer's own OpenCTI read is available (CTEM-16-UI, #1115): only
    #: then are the name, ids and link of a case's threat package shown.
    opencti: bool = False
    #: True when this viewer's own OpenAEV read is available (#2468): only then are the
    #: name, id and link of a case's validation scenario shown.
    openaev: bool = False
    #: The member ids of the shared cases this view's read was given (#2113): a product member
    #: outside it belongs to a case opened after the view was built, never judged by it. ``None``
    #: for a view cached before the field (judged as before).
    judged: set[str] | None = None
    #: When the source read of this view ended (UTC, #2113).
    built_at: datetime | None = None
    #: True when a list read answered from an older generation's view (#2092, #2113).
    stale: bool = False
    #: Why a list read could not answer from a current view (#5984): ``expired`` (the previous view
    #: is past :data:`STALE_VIEW_SERVE_SECONDS` and the build did not land in the wait), else None.
    #: Never stored: a read annotates its own copy.
    partial_reason: str | None = None
    #: The age of the previous view a partial answer refused to serve (#5984).
    unserved_age_seconds: int | None = None
    #: The record of this viewer's failing background builds (#5984): ``{failures, cause, since}``.
    rebuild_failing: dict[str, Any] | None = None
    #: #6247: why this view's build could not read the primary asset index (its rows then name no primary
    #: asset the inventory reaches), else None. The next build reads it again.
    primary_assets_unread: str | None = None
    #: #7338: the products not connected on the platform: their members are neither read nor closed, and
    #: the view is complete without them.
    absent: list[str] = field(default_factory=list)

    def sees(self, member_id: str) -> bool:
        return member_id in self.issues or member_id in self.unavailable or member_id in self.signals

    def judges(self, member_id: str) -> bool:
        """Whether this view's read decided *member_id* (#2113): seen, or refused by a product that answered.

        A product member is NOT judged when its product did not answer for a reason of the
        product (timeout, too large, unavailable: never the identity reasons, which say the
        viewer has no access), when a read hit its cap, or when the member joined the cases
        after the view was built. Signal members are read fresh on every call: always judged.
        """
        if self.sees(member_id):
            return True
        source = member_id.split(":", 1)[0]
        if source == SIGNAL_SOURCE:
            return True
        if source in self.missing and self.reasons.get(source, "unavailable") not in _IDENTITY_REASONS:
            return False
        if not self.complete:
            return False
        if self.judged is None:  # a view cached before #2113: only an older view may predate a case
            return not self.stale
        return member_id in self.judged

    def condition(self) -> dict[str, Any]:
        """What this view could read (#2113), so a count it leaves out is never read as hidden."""
        age = int((datetime.now(UTC) - self.built_at).total_seconds()) if self.built_at else None
        missing = {p: self.reasons.get(p, "unavailable") for p in self.missing}
        out: dict[str, Any] = {
            "complete": self.complete and not self.missing and self.partial_reason is None,
            "capped": not self.complete and self.partial_reason is None,
            "stale": self.stale,
            "age_seconds": max(0, age) if age is not None else None,
            "products_missing": missing,
        }
        if missing:
            # #5984: "rejected" alone did not tell a briefing which access was missing.
            out["products_missing_meaning"] = {
                p: PRODUCT_MISSING_MEANINGS.get(r, PRODUCT_MISSING_MEANINGS["unavailable"]) for p, r in missing.items()
            }
        if self.absent:
            # #7338: no outage: the issues these products reported stay as they were.
            out["products_not_connected"] = list(self.absent)
        if self.partial_reason is not None:
            out["partial_reason"] = self.partial_reason
            out["unserved_age_seconds"] = self.unserved_age_seconds
        if self.rebuild_failing:
            out["reason"] = "rebuild_failing"
            out["rebuild_failing"] = dict(self.rebuild_failing)
        if self.primary_assets_unread:
            out["primary_assets_unread"] = self.primary_assets_unread
        return out

    def to_json(self) -> str:
        return json.dumps(
            {
                "issues": [case_facts.issue_json(i) for i in self.issues.values()],
                "open_ids": sorted(self.open_ids),
                "unavailable": sorted(self.unavailable),
                "missing": self.missing,
                "reasons": self.reasons,
                "absent": self.absent,
                "complete": self.complete,
                "no_access": self.no_access,
                "opencrq": self.opencrq,
                "opencti": self.opencti,
                "openaev": self.openaev,
                "judged": sorted(self.judged) if self.judged is not None else None,
                "built_at": self.built_at.isoformat() if self.built_at else None,
                "primary_assets_unread": self.primary_assets_unread,
            }
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> ViewerView:
        data = json.loads(raw)
        issues = [case_facts.issue_from_json(i) for i in data.get("issues") or []]
        missing = list(data.get("missing") or [])
        stored = data.get("reasons") if isinstance(data.get("reasons"), dict) else {}
        judged = data.get("judged")
        built = data.get("built_at")
        return cls(
            issues={i.member_id: i for i in issues},
            open_ids=set(data.get("open_ids") or []),
            unavailable=set(data.get("unavailable") or []),
            missing=missing,
            reasons={p: str(stored.get(p) or "unavailable") for p in missing},
            absent=[str(p) for p in data.get("absent") or []],
            complete=bool(data.get("complete", True)),
            no_access=bool(data.get("no_access", False)),
            opencrq=bool(data.get("opencrq", False)),
            opencti=bool(data.get("opencti", False)),
            openaev=bool(data.get("openaev", False)),
            judged=set(judged) if isinstance(judged, list) else None,
            built_at=datetime.fromisoformat(built) if isinstance(built, str) and built else None,
            primary_assets_unread=str(data["primary_assets_unread"]) if data.get("primary_assets_unread") else None,
        )


def _seen_key(user_id: str, vertical: str) -> str:
    return f"ctem:cases:seen:{user_id}:{vertical}"


def _latest_key(user_id: str, vertical: str) -> str:
    """The generation of the viewer's newest cached view (#1986): the stale copy a case read may serve."""
    return f"ctem:cases:view-latest:{user_id}:{vertical}"


def _previous_key(user_id: str, vertical: str) -> str:
    """The viewer's newest built view, whatever its generation (#2232), kept :data:`STALE_VIEW_TTL_SECONDS`."""
    return f"ctem:cases:view-previous:{user_id}:{vertical}"


def _build_failures_key(user_id: str, vertical: str) -> str:
    """The record of the viewer's failing background builds (#5984): ``{failures, cause, since}``."""
    return f"ctem:cases:view-build-failures:{user_id}:{vertical}"


def _build_lock_key(user_id: str, vertical: str, generation: str) -> str:
    """The cross-pod lock of one background build (#2232)."""
    return f"ctem:cases:view-build:{user_id}:{vertical}:{generation}"


SIGNAL_SOURCE = "signal"


async def signal_members(db: Any, user_id: str, *, only: list[uuid.UUID] | None = None) -> set[str]:
    """The ``signal:<id>`` members *user_id* may read: every case-bound signal for an
    administrator or a CTEM view or decide right (``services/ctem/core/access.py``), else none
    (#2441: no CTEM without a right, the rule of ``GET /ctem-signals``).

    A case opened from a signal with no product issue (a path without a CVE) is
    then visible to whoever sees the signal that opened it, never to nobody.

    With *only* (the signal ids of the one case a read renders, #3164), only those are read:
    the same rule, never every case-bound signal of the organization for one case.
    """
    try:
        user = await db.get(User, uuid.UUID(str(user_id)))
    except (ValueError, TypeError):
        user = None
    query = select(CtemSignal.id).where(CtemSignal.case_id.is_not(None))
    if only is not None:
        if not only:
            return set()
        query = query.where(CtemSignal.id.in_(only))
    whole = bool(getattr(user, "is_admin", False)) or (
        user is not None and await ctem_access.group_right(db, user_id) is not None
    )
    if not whole:
        return set()
    try:
        ids = (await db.execute(query)).scalars()
    except Exception:
        logger.info("CTEM cases: signal members unreadable for %s", user_id, exc_info=True)
        return set()
    return {f"{SIGNAL_SOURCE}:{i}" for i in ids}


#: The phases a request timed (#1986): name -> milliseconds, set by :func:`start_timing`.
_timings: ContextVar[Phases | None] = ContextVar("ctem_cases_timings", default=None)


class Phases(dict[str, float]):
    """The milliseconds of each phase and, in ``db``, what each sent to the database (#6303)."""

    def __init__(self) -> None:
        super().__init__()
        self.db: dict[str, DbStats] = {}


def start_timing() -> Phases:
    """Start timing the phases of this request; the dict fills as :func:`timed` phases end."""
    phases = Phases()
    _timings.set(phases)
    return phases


@asynccontextmanager
async def timed(phase: str) -> AsyncIterator[None]:
    """Add the duration of the block to *phase* of the request's timings, when they are started."""
    with timed_sync(phase):
        yield


@contextmanager
def timed_sync(phase: str) -> Iterator[None]:
    """:func:`timed` for a block with no await (a decode, a filter, a sort)."""
    phases = _timings.get()
    if phases is None:
        yield
        return
    start = time.perf_counter()
    with db_stats_scope() as sent:
        try:
            yield
        finally:
            phases[phase] = phases.get(phase, 0.0) + (time.perf_counter() - start) * 1000
            total = phases.db.setdefault(phase, DbStats())
            total.statements += sent.statements
            total.seconds += sent.seconds
            total.errors += sent.errors


def mark(phase: str, value: str) -> None:
    """Record a fact of the request (``cache=hit``) beside its timings, as a zero-length phase."""
    phases = _timings.get()
    if phases is not None:
        phases[f"{phase}-{value}"] = 0.0


def server_timing(phases: dict[str, float]) -> str:
    """The ``Server-Timing`` header of *phases* (``name;dur=12.3``), in the order they ended."""
    return ", ".join(f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)};dur={ms:.1f}" for name, ms in phases.items())


def database_text(phases: Phases) -> str:
    """The statements and the database time of each phase that sent any (#6303): ``name=12 stmts/240ms``.

    Phases nest and run at once: a phase counts what it holds, and the times of concurrent sessions add up.
    """
    return ", ".join(
        f"{name}={sent.statements} stmts/{sent.seconds * 1000:.0f}ms"
        for name, sent in phases.db.items()
        if sent.statements
    )


async def viewer_view(
    db: Any,
    user_id: str,
    vertical: str,
    *,
    fresh: bool = False,
    members: list[str] | None = None,
    stale_ok: bool = False,
) -> ViewerView:
    """The viewer's own view of the source, from the per-user cache unless *fresh*.

    The source read is ``cases_view.read_view``; it is given the member
    ids of the shared cases so the closed members the viewer can still read
    are found by id. The signal members are read fresh on every call.

    With *members* (the ``source:external_id`` of the one case a read renders,
    #1986), a view retired by a generation bump still answers while it is in its
    TTL when it already judged every product member of that case, and the view of
    the new generation is built in the background (:func:`_stale_view`).

    With *stale_ok* (a list read, #2092), the viewer's newest view of an older
    generation still in its TTL answers while the new one builds in the background;
    with none, the read waits :data:`LIST_BUILD_WAIT_SECONDS` for that build and
    raises :class:`ViewRebuildingError` when it is not done, never a whole build on the request.
    """
    async with timed("view"):
        view = await _product_view(db, user_id, vertical, fresh=fresh, members=members, stale_ok=stale_ok)
    # #6227: the ticketing pass's lap the case tickets are read against (one Redis read at most every 30 s).

    await ticketing.refresh_sync_lap()
    if members:
        view = await _with_signal_facts(db, user_id, view, members)
    seen = set(view.issues) | set(view.unavailable)
    # A one-case read (#3164) reads only that case's signal members: the rest are never rendered.
    only = _signal_ids(members) if members else None
    async with timed("signals"):
        signals = await signal_members(db, user_id, only=only)
        # A list read whose viewer holds every case-bound signal needs no source match (#3164):
        # a source signal member is a case-bound signal, already in the set (one to eight
        # chunked queries over the seen issues saved on every list read).
        # #6303: nor does a one-case read whose viewer already holds every signal of the case.
        if any(f"{SIGNAL_SOURCE}:{i}" not in signals for i in only) if only is not None else not signals:
            signals |= await source_signal_members(db, seen, only=only)
        details = await signal_details(db, signals)
    return replace(view, signals=signals, signal_details=details)


def _signal_ids(members: list[str]) -> list[uuid.UUID]:
    """The signal ids among *members* (``signal:<uuid>``), sorted; a malformed id is left out."""
    prefix = f"{SIGNAL_SOURCE}:"
    ids: set[uuid.UUID] = set()
    for member in members:
        if member.startswith(prefix):
            try:
                ids.add(uuid.UUID(member[len(prefix) :]))
            except ValueError:
                continue
    return sorted(ids)


async def _with_signal_facts(db: Any, user_id: str, view: ViewerView, members: list[str]) -> ViewerView:
    """*view* with the facts of the signal members of *members* it lacks, read now (#2839).

    A signal's facts (CVE, scores, assets, first seen) live in ``view.issues``, filled when the view
    was built: a signal that joined the case after that (a cached or an older generation's view)
    would render empty. The missing ones are read fresh into a copy; the cached view is never
    changed, and nothing is read when no signal member is missing.
    """
    prefix = f"{SIGNAL_SOURCE}:"
    missing = [m for m in members if m.startswith(prefix) and m not in view.issues]
    if not missing:
        return view

    async with timed("signal-facts"):
        fresh = await ctem_cases_source.signal_member_issues(db, user_id, [m[len(prefix) :] for m in missing])
    if not fresh:
        return view
    read = {issue.member_id: issue for issue in fresh}
    return replace(view, issues={**view.issues, **read}, open_ids=view.open_ids | set(read))


def _pivot_id(signal: Any, evidence: dict[str, Any]) -> str | None:
    """The module id a row pivots to when the signal carries no link, or None (never a guessed page).

    An OpenCTI signal names an OpenCTI object by its id; an OpenAEV one is a finding only when a
    source reader recorded it from an OpenAEV issue (``evidence.source_issue``): a listener delivery
    names a scenario or a run, which carries its own ``platform_url`` instead.
    """
    external_id = (signal.source_external_id or "").strip() or None
    provider = (signal.source_provider or "").lower()
    if provider == "opencti":
        # A composite dedupe key (path 11: <OpenCTI id>:<organization id>) pivots to the OpenCTI id alone.
        return ctem_signals.module_entity_id(provider, external_id, evidence)
    if provider == "openaev" and evidence.get("source_issue"):
        return external_id
    return None


def surface_change(trigger_path: str | None, evidence: dict[str, Any]) -> str | None:
    """What changed on the attack surface, as the signal records it (#6700); ``None`` when it does not say.

    One trigger path carries several facts, and the page says why the case is there: a new port is not a new
    asset, and an asset only one source knows may be internal.
    """
    if trigger_path != "surface_drift":
        return None
    if evidence.get("crypto_change"):
        return "tls_change"
    if evidence.get("new_port"):
        return "new_port"
    event = evidence.get("event")
    if exposure_read.is_unknown_asset(evidence):
        return "unknown_asset"
    if event == "asset_created" and "internet_facing" in evidence:
        facing = str(evidence["internet_facing"]).lower() == "true"
        return "internet_facing_asset" if facing else "public_address_asset"
    return "new_host" if evidence.get("baseline") == "absent" else None


def signal_detail(signal: Any) -> dict[str, Any]:
    """What a signal member is, as a case row names it (#1936): never its id as a label."""
    # What the row's "Open in <Module>" pivot needs (#1357): the source's own id of the object, and
    # the link to it the delivery carried (OpenCRQ, OpenCTI: link; OpenAEV: platform_url), http(s) only.
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    link = next(
        (
            value
            for value in (evidence.get("link"), evidence.get("platform_url"))
            if isinstance(value, str) and value.lower().startswith(("https://", "http://"))
        ),
        None,
    )
    return {
        "name": (signal.subject_label or signal.subject_ref or None),
        "trigger_path": signal.trigger_path,
        "trigger_path_label": ctem_signals.signal_path_label(signal.trigger_path, signal.lens) or None,
        "lens": signal.lens,
        "source_provider": signal.source_provider,
        "source_name": ctem_signals.provider_name(signal.source_provider),
        "source_external_id": _pivot_id(signal, evidence),
        "source_link": link,
        "surface_change": surface_change(signal.trigger_path, evidence),
        "subject_kind": signal.subject_kind,
        # #4418, #6699: an OpenAEV reference is never shown as an affected asset; the member's own facts
        # (``listed_names.listed_assets``) name the host it stands for.
        "assets": (
            [signal.subject_ref]
            if signal.subject_kind == "asset"
            and signal.subject_ref
            and not object_references.object_reference(signal.subject_ref)
            else []
        ),
        "first_seen_at": signal.first_seen_at.isoformat() if signal.first_seen_at else None,
    }


async def signal_details(db: Any, members: set[str]) -> dict[str, dict[str, Any]]:
    """The details of the ``signal:<id>`` *members* a viewer may read, by member id (#1936).

    Only the members already judged visible are read; an unreadable store answers
    nothing and the row falls back to its trigger path label, never the id.
    """
    ids: list[uuid.UUID] = []
    for member in members:
        try:
            ids.append(uuid.UUID(member.split(":", 1)[1]))
        except (IndexError, ValueError):
            continue
    if not ids:
        return {}
    try:
        # The columns a row names, never whole ORM objects (#2232): every case-bound signal is read
        # on each list read, and building thousands of tracked instances blocked the event loop.
        # The evidence keys a row reads, never the whole evidence JSON (#3164): every case-bound
        # signal is read on each list read, and the evidence of a signal runs to kilobytes.
        evidence = [CtemSignal.evidence[key].as_string().label(f"evidence_{key}") for key in _DETAIL_EVIDENCE_KEYS]
        query = select(*(getattr(CtemSignal, name) for name in _DETAIL_COLUMNS), *evidence).where(
            CtemSignal.id.in_(ids)
        )
        rows = (await db.execute(query)).all()
    except Exception:
        logger.info("CTEM cases: signal details unreadable", exc_info=True)
        return {}
    with timed_sync("signal-details"):
        return {f"{SIGNAL_SOURCE}:{s.id}": signal_detail(_with_read_evidence(s)) for s in rows}


def _with_read_evidence(row: Any) -> Any:
    """*row* with ``evidence`` rebuilt from the keys :func:`signal_details` selected (a whole row as it is)."""
    if getattr(row, "evidence", None) is not None or not hasattr(row, "_mapping"):
        return row
    read = {key: value for key in _DETAIL_EVIDENCE_KEYS if (value := getattr(row, f"evidence_{key}", None))}
    fields = {name: getattr(row, name) for name in _DETAIL_COLUMNS}
    return SimpleNamespace(**fields, evidence=read)


#: The ``CtemSignal`` columns :func:`signal_detail` reads.
_DETAIL_COLUMNS = (
    "id",
    "subject_label",
    "subject_ref",
    "subject_kind",
    "trigger_path",
    "lens",
    "source_provider",
    "source_external_id",
    "first_seen_at",
)

#: The ``CtemSignal.evidence`` keys :func:`signal_detail` reads (the pivot link, the module id and the surface change).
_DETAIL_EVIDENCE_KEYS = (
    "link",
    "platform_url",
    "source_issue",
    "opencti_id",
    "event",
    "internet_facing",
    "crypto_change",
    "new_port",
    "baseline",
)


#: Issue ids per ``IN`` list of the source signal read (#1986): far under every engine's parameter cap.
_SEEN_CHUNK = 900


async def source_signal_members(db: Any, seen: set[str], *, only: list[uuid.UUID] | None = None) -> set[str]:
    """The ``signal:<id>`` members a source reader recorded for issues this viewer sees (#1529).

    A signal of an OpenCTI or OpenAEV issue is recorded by the system; it is
    as visible as its issue (``evidence.source_issue``), never more. The issue
    ids are matched in SQL (#1986), not by loading every case-bound signal's evidence.
    With *only* (one case's signal ids, #3164), only those signals are matched.
    """
    if not seen or (only is not None and not only):
        return set()

    issue = CtemSignal.evidence["source_issue"].as_string()
    wanted = sorted(seen)
    out: set[str] = set()
    try:
        for start in range(0, len(wanted), _SEEN_CHUNK):
            query = select(CtemSignal.id).where(
                CtemSignal.case_id.is_not(None),
                CtemSignal.source_provider.in_(tuple(source_signals.SOURCE_PATHS)),
                issue.in_(wanted[start : start + _SEEN_CHUNK]),
            )
            if only is not None:
                query = query.where(CtemSignal.id.in_(only))
            out.update(f"{SIGNAL_SOURCE}:{signal_id}" for signal_id in (await db.execute(query)).scalars())
    except Exception:
        logger.info("CTEM cases: source signal members unreadable", exc_info=True)
        return set()
    return out


#: One build of a viewer's view at a time per (user, vertical, generation) on this worker (#1986):
#: the case page reads the case and the list together, both wait for the one source read.
_build_locks: dict[str, asyncio.Lock] = {}
_build_lock_refs: dict[str, int] = {}


@asynccontextmanager
async def _singleflight(key: str) -> AsyncIterator[None]:
    """Hold the build lock of *key*, dropped once no request waits on it (no growth on a long worker)."""
    lock = _build_locks.setdefault(key, asyncio.Lock())
    _build_lock_refs[key] = _build_lock_refs.get(key, 0) + 1
    try:
        async with lock:
            yield
    finally:
        remaining = _build_lock_refs.get(key, 1) - 1
        if remaining > 0:
            _build_lock_refs[key] = remaining
        else:
            _build_lock_refs.pop(key, None)
            _build_locks.pop(key, None)


#: Decoded views by the digest of their stored JSON (#2232): a view of ~2.5k issues is decoded once
#: per worker, not on every list read; a rebuilt view has another digest and is decoded again.
_decoded: dict[bytes, ViewerView] = {}
#: #6299: the viewer (:func:`_previous_key`) each decoded view belongs to, by the same digest.
_decoded_viewer: dict[bytes, str] = {}


def _copy_view(view: ViewerView) -> ViewerView:
    """A copy whose collections a caller may change without touching the memo (the issues are immutable)."""
    return replace(
        view,
        issues=dict(view.issues),
        open_ids=set(view.open_ids),
        unavailable=set(view.unavailable),
        missing=list(view.missing),
        reasons=dict(view.reasons),
        absent=list(view.absent),
        judged=set(view.judged) if view.judged is not None else None,
    )


def _decode_view(raw: str | bytes, viewer: str = "") -> ViewerView:
    """The view stored as *raw*, decoded once per worker (#2232); phase ``decode``, or ``decode-memo``."""
    data = raw.encode() if isinstance(raw, str) else raw
    digest = hashlib.blake2b(data, digest_size=16).digest()
    found = _decoded.get(digest)
    if found is None:
        with timed_sync("decode"):
            found = ViewerView.from_json(data)
        _remember_decoded(digest, found, viewer)
    else:
        mark("decode", "memo")
    with timed_sync("copy"):
        return _copy_view(found)


#: A stored view this size or larger is decoded in a worker thread (#2570): a storm's view held the web loop.
OFF_LOOP_DECODE_BYTES = 64 * 1024


async def _decode_view_off_loop(raw: str | bytes, viewer: str = "") -> ViewerView:
    """:func:`_decode_view`, with the JSON decode of a large view run off the web event loop (#2570).

    The memo is read on the loop (cheap); only a miss of a view past
    :data:`OFF_LOOP_DECODE_BYTES` is decoded in a thread, then memoised like any other.
    """
    data = raw.encode() if isinstance(raw, str) else raw
    if len(data) < OFF_LOOP_DECODE_BYTES or hashlib.blake2b(data, digest_size=16).digest() in _decoded:
        return _decode_view(data, viewer)
    with timed_sync("decode"):
        found = await asyncio.to_thread(ViewerView.from_json, data)
    _remember_decoded(hashlib.blake2b(data, digest_size=16).digest(), found, viewer)
    with timed_sync("copy"):
        return _copy_view(found)


def _remember_decoded(digest: bytes, view: ViewerView, viewer: str = "") -> None:
    """Keep *view* as the decoded form of the stored JSON of *digest*, at most :data:`DECODED_VIEWS_MAX`,
    and at most :data:`DECODED_VIEW_STATES` of one *viewer* (#6299)."""
    _forget_decoded(digest)
    if viewer:
        states = [held for held in _decoded if _decoded_viewer.get(held) == viewer]
        for old in states[: max(0, len(states) - DECODED_VIEW_STATES + 1)]:
            _forget_decoded(old)
    while len(_decoded) >= DECODED_VIEWS_MAX:
        _forget_decoded(next(iter(_decoded)))
    _decoded[digest] = view
    if viewer:
        _decoded_viewer[digest] = viewer


def _forget_decoded(digest: bytes) -> None:
    _decoded.pop(digest, None)
    _decoded_viewer.pop(digest, None)


def _encode_and_decode(view: ViewerView) -> tuple[str, ViewerView]:
    """The stored JSON of *view* and the view a read decodes from it, in one worker thread (#4152)."""
    raw = view.to_json()
    return raw, ViewerView.from_json(raw)


async def _cached_view(client: Any, user_id: str, vertical: str, generation: str) -> ViewerView | None:
    try:
        async with timed("redis"):
            cached = await client.get(view_generation.view_key(user_id, vertical, generation))
        if cached:
            return await _decode_view_off_loop(cached, _previous_key(user_id, vertical))
    except Exception:
        logger.info("CTEM cases: view cache unreadable for %s", user_id, exc_info=True)
    return None


#: The background builds of a view a stale read answered (#1986), one per view key on this worker.
_revalidations: dict[str, asyncio.Task[None]] = {}


async def _stale_view(
    client: Any, user_id: str, vertical: str, generation: str, members: list[str]
) -> ViewerView | None:
    """The viewer's newest view of an older generation, when it judged every product member of *members*.

    A generation bump says the cases changed (a case opened, a signal joined one),
    not that the viewer's access did: their own source read of the older generation,
    still in its TTL (the age a same-generation hit may have), answers for the
    members it judged: read, marked unavailable, or refused to this viewer by a
    product that answered (Restricted, #3164). A member it never judged (one of a
    case opened after it, a product that timed out, a capped read) makes the read
    wait for the new view, so nothing is shown that the view of today would not show.
    """
    view = await _older_view(client, user_id, vertical, generation)
    if view is None or _age_seconds(view) > VIEW_TTL_SECONDS:
        return None
    # A signal member is not judged by the older view (#2839): it may have joined the case after it,
    # so its facts are absent there; :func:`viewer_view` reads the missing ones fresh.
    product = [m for m in members if not m.startswith(f"{SIGNAL_SOURCE}:")]
    if not all(_stale_judged(view, m) for m in product):
        return None
    return view


def _stale_judged(view: ViewerView, member_id: str) -> bool:
    """Whether the older *view* decided *member_id* for its viewer (#3164).

    A member restricted to the viewer is in neither ``issues`` nor ``unavailable``: requiring
    one of them sent every read of a case with a Restricted member to a scoped source read
    while the generation moved (ctem.one, 675 ms per read). The view's ``judged`` set says it
    was decided; a view cached before #2113 has none and keeps the strict test.
    """
    if view.judged is None:
        return member_id in view.issues or member_id in view.unavailable
    return view.judges(member_id)


def _age_seconds(view: ViewerView) -> float:
    """How old *view* is; a view with no ``built_at`` (cached before #2113) counts as fresh."""
    if view.built_at is None:
        return 0.0
    return max(0.0, (datetime.now(UTC) - view.built_at).total_seconds())


async def _older_view(
    client: Any, user_id: str, vertical: str, generation: str, *, same_generation: bool = False
) -> ViewerView | None:
    """The viewer's own newest view of a generation older than *generation*.

    Kept :data:`STALE_VIEW_TTL_SECONDS` (#2232) under its own key, so a build longer than
    :data:`VIEW_TTL_SECONDS` still leaves the list a view to answer from; a case read takes it
    only within :data:`VIEW_TTL_SECONDS` of its build (:func:`_stale_view`).

    With *same_generation* (the list), the kept view of *generation* itself is taken too: with
    no case change, its own copy expires after :data:`VIEW_TTL_SECONDS` while the kept one stays,
    and refusing it made every list read a 503 for the whole rebuild, every five minutes.
    """
    try:
        latest = await client.get(_latest_key(user_id, vertical))
    except Exception:
        return None
    if isinstance(latest, bytes):
        latest = latest.decode()
    if not latest or (str(latest) == generation and not same_generation):
        return None
    try:
        async with timed("redis"):
            previous = await client.get(_previous_key(user_id, vertical))
    except Exception:
        logger.info("CTEM cases: previous view unreadable for %s", user_id, exc_info=True)
        previous = None
    if previous:
        try:
            return await _decode_view_off_loop(previous, _previous_key(user_id, vertical))
        except Exception:
            logger.info("CTEM cases: previous view unreadable for %s", user_id, exc_info=True)
    # A pointer written before #2232: its view sits under the generation's own key.
    return await _cached_view(client, user_id, vertical, str(latest))


async def _list_view(client: Any, user_id: str, vertical: str, generation: str) -> ViewerView:
    """A list read's view on a cache miss (#2092): the older view, else a bounded wait for the build.

    A generation bump says the cases changed, not that the viewer's access did: their
    own older view answers the list (the cases are read fresh from the store, only the
    issue details come from it) while the new one builds in the background. The kept
    view of the current generation past :data:`VIEW_TTL_SECONDS` answers the same way.
    With no kept view at all, the background build is awaited for
    :data:`LIST_BUILD_WAIT_SECONDS`.

    An older view past :data:`STALE_VIEW_SERVE_SECONDS` is never served (#5984): the read waits
    the same bounded time for the build, then answers partial (:func:`_partial_view`). Either
    answer carries the record of the viewer's failing builds, so its age never grows silently.
    """
    failing = await _build_failures(client, user_id, vertical)
    older = await _older_view(client, user_id, vertical, generation, same_generation=True)
    unserved: int | None = None
    if older is not None and _age_seconds(older) > STALE_VIEW_SERVE_SECONDS:
        unserved = int(_age_seconds(older))
        older = None
    if older is not None:
        mark("cache", "stale")
        _revalidate(user_id, vertical, generation)
        # The cases opened since it was built have members it never judged (#2113): unjudged, never hidden.
        older.stale = True
        older.rebuild_failing = failing
        return older
    try:
        built = await _await_build(client, user_id, vertical, generation)
    except ViewRebuildingError:
        if unserved is None:
            raise
        mark("cache", "partial")
        return _partial_view(unserved, await _build_failures(client, user_id, vertical))
    return built


def _partial_view(unserved_age: int, failing: dict[str, Any] | None) -> ViewerView:
    """The view a list read answers when its previous view is too old and no build landed (#5984).

    Capped with nothing judged: every product member is unjudged (``counts_partial``), never
    hidden and never shown from figures read ``unserved_age`` seconds ago. Signal members are
    still read fresh by :func:`viewer_view`.
    """
    return ViewerView(
        complete=False,
        judged=set(),
        partial_reason="expired",
        unserved_age_seconds=unserved_age,
        rebuild_failing=failing,
    )


async def _build_failures(client: Any, user_id: str, vertical: str) -> dict[str, Any] | None:
    """The record of the viewer's failing background builds (#5984), None when the last build landed."""
    if client is None:
        return None
    try:
        raw = await client.get(_build_failures_key(user_id, vertical))
        data = json.loads(raw) if raw else None
    except Exception:
        logger.info("CTEM cases: build failure record unreadable for %s", user_id, exc_info=True)
        return None
    return data if isinstance(data, dict) and data.get("failures") else None


async def _record_build_failure(client: Any, user_id: str, vertical: str, exc: BaseException) -> None:
    """Count one failed background build of the viewer's view and log it at WARNING (#5984).

    Logged at INFO before, so a viewer whose build kept failing (a product refusing the identity,
    a crash in the read) stayed on the same old view for days with no signal at all.
    """
    cause = f"{type(exc).__name__}: {exc}"[:300]
    previous = await _build_failures(client, user_id, vertical) or {}
    failures = int(previous.get("failures") or 0) + 1
    since = previous.get("since") or datetime.now(UTC).isoformat()
    logger.warning(
        "CTEM cases: background view build failed for viewer %s (vertical %s, failure %d since %s): %s",
        user_id,
        vertical,
        failures,
        since,
        cause,
    )
    if client is None:
        return
    try:
        record = json.dumps({"failures": failures, "cause": cause, "since": since})
        await client.set(_build_failures_key(user_id, vertical), record, ex=BUILD_FAILURE_TTL_SECONDS)
    except Exception:
        logger.info("CTEM cases: build failure record not written for %s", user_id, exc_info=True)


async def _clear_build_failures(client: Any, user_id: str, vertical: str) -> None:
    """Forget the viewer's failing builds once one landed (#5984)."""
    if client is None:
        return
    try:
        await client.delete(_build_failures_key(user_id, vertical))
    except Exception:
        logger.info("CTEM cases: build failure record not cleared for %s", user_id, exc_info=True)


async def _await_build(client: Any, user_id: str, vertical: str, generation: str) -> ViewerView:
    """The view of *generation* within :data:`LIST_BUILD_WAIT_SECONDS`, else :class:`ViewRebuildingError`."""
    deadline = time.perf_counter() + LIST_BUILD_WAIT_SECONDS
    task = _revalidate(user_id, vertical, generation)
    if task is not None:
        # Waited on, never cancelled nor raised: a failed or slow build leaves the answer to the cache.
        await asyncio.wait({task}, timeout=LIST_BUILD_WAIT_SECONDS)
    built = await _cached_view(client, user_id, vertical, generation)
    # Another pod holds the build (#2232): its task here ends at once, so the read looks for the
    # view that pod writes for the rest of the wait, instead of a 503 while it lands (ctem.one,
    # overview at 22:39:20Z on 25 Nov 2026, the view written one second later).
    while built is None and (left := deadline - time.perf_counter()) > 0:
        await asyncio.sleep(min(LIST_POLL_SECONDS, left))
        built = await _cached_view(client, user_id, vertical, generation)
    if built is not None:
        mark("cache", "built")
        return built
    mark("cache", "rebuilding")
    raise ViewRebuildingError()


#: How long the whole-view build a case read starts waits before it begins (#3164): the build of a
#: 7k-signal view held the web loop while the same read's detail phases ran (ctem.one 281ee49, cold
#: case read 10.9 s, each details phase 4 to 6 s); it now starts once that read has answered.
CASE_READ_BUILD_DELAY_SECONDS = 3.0
#: The wake-up of each build still in its case-read delay, by view key (a list read starts it at once).
_build_wakes: dict[str, asyncio.Event] = {}


def _revalidate(user_id: str, vertical: str, generation: str, *, delay: float = 0.0) -> asyncio.Task[None] | None:
    """Build the view of *generation* in the background, once per view key on this worker.

    *delay* (a case read, #3164) holds the start of the build so the read that started it
    answers first; a list read waiting on the build passes none, and a call with no delay
    wakes a build still in its delay, so the list's bounded wait never covers the sleep.
    """
    key = view_generation.view_key(user_id, vertical, generation)
    if key in _revalidations:
        if delay <= 0 and (wake := _build_wakes.get(key)) is not None:
            wake.set()
        return _revalidations[key]
    wake = asyncio.Event()
    if delay > 0:
        _build_wakes[key] = wake

    async def build() -> None:
        _timings.set(None)  # the request that started it has answered: its timings are closed
        if delay > 0:
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except TimeoutError:
                pass
            finally:
                _build_wakes.pop(key, None)
        client = await view_generation.redis()
        lock = _build_lock_key(user_id, vertical, generation)
        if not await _take_build_lock(client, lock):
            # Another pod builds this view (#2232): the list answers the previous one meanwhile.
            logger.info("CTEM cases: view of %s (generation %s) built by another pod", user_id, generation)
            return
        keep = asyncio.create_task(_keep_build_lock(client, lock))
        try:
            from app.core.database import async_session

            async with async_session() as db:
                await _product_view(db, user_id, vertical, fresh=False)
        except Exception as exc:
            await _record_build_failure(client, user_id, vertical, exc)
        else:
            await _clear_build_failures(client, user_id, vertical)
        finally:
            keep.cancel()
            await _release_build_lock(client, lock)

    task = asyncio.create_task(build())
    _revalidations[key] = task
    task.add_done_callback(lambda _t: _revalidations.pop(key, None))
    return task


async def _take_build_lock(client: Any, key: str) -> bool:
    """Whether this pod builds the view of *key* (#2232); no Redis, or Redis failing, builds here."""
    if client is None:
        return True
    try:
        return bool(await client.set(key, "1", ex=BUILD_LOCK_SECONDS, nx=True))
    except Exception:
        logger.info("CTEM cases: view build lock unreadable for %s", key, exc_info=True)
        return True


async def _keep_build_lock(client: Any, key: str) -> None:
    """Extend the build lock of *key* every :data:`BUILD_LOCK_REFRESH_SECONDS` while this pod builds (#2232)."""
    if client is None:
        return
    while True:
        await asyncio.sleep(BUILD_LOCK_REFRESH_SECONDS)
        try:
            await client.expire(key, BUILD_LOCK_SECONDS)
        except Exception:
            logger.info("CTEM cases: view build lock not extended for %s", key, exc_info=True)


async def _release_build_lock(client: Any, key: str) -> None:
    if client is None:
        return
    try:
        await client.delete(key)
    except Exception:
        logger.info("CTEM cases: view build lock not released for %s", key, exc_info=True)


async def _product_view(
    db: Any,
    user_id: str,
    vertical: str,
    *,
    fresh: bool,
    members: list[str] | None = None,
    stale_ok: bool = False,
) -> ViewerView:
    client = await view_generation.redis()
    generation = await view_generation.read_generation(client, vertical) if client is not None else "0"
    if client is not None and not fresh:
        cached = await _cached_view(client, user_id, vertical, generation)
        if cached is not None:
            mark("cache", "hit")
            return cached
        if members is not None:
            stale = await _stale_view(client, user_id, vertical, generation, members)
            if stale is not None:
                mark("cache", "stale")
                _revalidate(user_id, vertical, generation, delay=CASE_READ_BUILD_DELAY_SECONDS)
                return stale
            key = view_generation.view_key(user_id, vertical, generation)
            if _build_locks.get(key) is None or key in _revalidations:
                # No view to answer from and no request building one: read only this case's members and
                # build the whole view in the background (#1986), never the whole world on the request.
                case_key = _case_view_key(user_id, vertical, generation, members)
                kept = await _cached_case_view(client, case_key)
                if kept is not None:
                    mark("cache", "case-hit")
                    _revalidate(user_id, vertical, generation, delay=CASE_READ_BUILD_DELAY_SECONDS)
                    return kept
                # #6303: the case page and its chat ask the same view at the same moment: one of them reads it.
                async with _singleflight(case_key):
                    kept = await _cached_case_view(client, case_key)
                    if kept is not None:
                        mark("cache", "case-shared")
                        return kept
                    mark("cache", "scoped")
                    scoped = await _case_view(db, client, user_id, vertical, members)
                    await _keep_case_view(client, case_key, scoped)
                _revalidate(user_id, vertical, generation, delay=CASE_READ_BUILD_DELAY_SECONDS)
                return scoped
        elif stale_ok:
            return await _list_view(client, user_id, vertical, generation)
    if client is None:
        return await _build_view(db, client, user_id, vertical, generation)
    async with _singleflight(view_generation.view_key(user_id, vertical, generation)):
        # A request that waited on the lock finds the view the first one built.
        if not fresh:
            cached = await _cached_view(client, user_id, vertical, generation)
            if cached is not None:
                mark("cache", "shared")
                return cached
        mark("cache", "miss")
        return await _build_view(db, client, user_id, vertical, generation)


async def _build_view(db: Any, client: Any, user_id: str, vertical: str, generation: str) -> ViewerView:
    started = time.perf_counter()
    async with timed("source"):
        view: ViewerView = await read_view(db, user_id, vertical)
    logger.info(
        "CTEM cases: view of %s built in %.0f ms (vertical %s, generation %s, %d issues, missing %s)",
        user_id,
        (time.perf_counter() - started) * 1000,
        vertical,
        generation,
        len(view.issues),
        view.missing,
    )
    await _seen_while_missing(client, user_id, vertical, view)
    if client is not None:
        try:
            # #2570: the encode of a whole view runs off the web event loop. #4152: the building
            # worker decodes it there too and seeds the memo, so its next list read is a memo hit
            # (the first read of a new view was a decode of ~950 ms on ctem.one, 1,685 members).
            raw, decoded = await asyncio.to_thread(_encode_and_decode, view)
            digest = hashlib.blake2b(raw.encode(), digest_size=16).digest()
            _remember_decoded(digest, decoded, _previous_key(user_id, vertical))
            await client.set(view_generation.view_key(user_id, vertical, generation), raw, ex=VIEW_TTL_SECONDS)
            # The previous view the list answers from while the next generation builds (#2232).
            await client.set(_previous_key(user_id, vertical), raw, ex=STALE_VIEW_TTL_SECONDS)
            await client.set(_latest_key(user_id, vertical), generation, ex=STALE_VIEW_TTL_SECONDS)
            visible = sorted(set(view.issues) | view.unavailable)
            await client.set(_seen_key(user_id, vertical), json.dumps(visible), ex=LAST_SEEN_TTL_SECONDS)
        except Exception:
            logger.info("CTEM cases: view cache not written for %s", user_id, exc_info=True)
    return view


async def _seen_while_missing(client: Any, user_id: str, vertical: str, view: ViewerView) -> None:
    """Ids the viewer was shown from a product that does not answer now, or is no longer connected (#7338):
    still theirs to see, marked unavailable."""
    unread = {*view.missing, *view.absent}
    if not unread or client is None:
        return
    try:
        seen = await client.get(_seen_key(user_id, vertical))
        for member_id in json.loads(seen) if seen else []:
            if member_id.split(":", 1)[0] in unread and member_id not in view.issues:
                view.unavailable.add(member_id)
    except Exception:
        logger.info("CTEM cases: last-seen ids unreadable for %s", user_id, exc_info=True)


async def _case_view(db: Any, client: Any, user_id: str, vertical: str, members: list[str]) -> ViewerView:
    """The viewer's own view of one case's *members* (``cases_view.read_case_view``), never cached.

    Same rules as a whole view: what the viewer cannot read stays out (Restricted),
    an id seen before from a product that does not answer now is marked unavailable.
    """
    async with timed("source"):
        view: ViewerView = await read_case_view(db, user_id, vertical, members)
    await _seen_while_missing(client, user_id, vertical, view)
    view.unavailable &= set(members)
    return view


def _case_view_key(user_id: str, vertical: str, generation: str, members: list[str]) -> str:
    """The key of one viewer's scoped view of one case's *members* in *generation* (#3164)."""
    digest = hashlib.blake2b("\n".join(sorted(set(members))).encode(), digest_size=12).hexdigest()
    return f"ctem:cases:case-view:{user_id}:{vertical}:{generation}:{digest}"


async def _cached_case_view(client: Any, key: str) -> ViewerView | None:
    """The scoped view kept under *key*, or ``None``; a read error answers ``None``."""
    try:
        async with timed("redis"):
            raw = await client.get(key)
        return ViewerView.from_json(raw) if raw else None
    except Exception:
        logger.info("CTEM cases: case view unreadable for %s", key, exc_info=True)
        return None


async def _keep_case_view(client: Any, key: str, view: ViewerView) -> None:
    """Keep a scoped case view for the next read of the same case (#3164), :data:`VIEW_TTL_SECONDS`.

    Keyed by the viewer, the generation and the exact members it judged: a generation bump
    or a member that joins the case gives another key, so it never answers for anything else.
    It answers only the case read; the list and the visibility reads never take it.
    """
    try:
        await client.set(key, view.to_json(), ex=VIEW_TTL_SECONDS)
    except Exception:
        logger.info("CTEM cases: case view not kept for %s", key, exc_info=True)


def _member_id(row: CtemCaseIssue) -> str:
    return f"{row.source}:{row.external_id}"


def _aliases_json(issue: SourceIssue) -> dict[str, list[str]]:
    """``{asset name: [other names]}`` of an issue (#4295)."""
    return {name: list(aliases) for name, aliases in issue.asset_aliases}


def _cvss_origin(issue: SourceIssue) -> dict[str, str]:
    """#4442: the CVSS version and source of an issue row's score, only those it knows and only with a score."""
    if issue.cvss is None:
        return {}
    return {
        key: value for key, value in (("cvss_version", issue.cvss_version), ("cvss_source", issue.cvss_source)) if value
    }


def _epss_origin(issue: SourceIssue) -> dict[str, str]:
    """#5323: the source of an issue row's EPSS (opencti, advisory, opencrq), only when it knows one and has a score."""
    return {"epss_source": issue.epss_source} if issue.epss is not None and issue.epss_source else {}


def _closed_case_member(out: dict[str, Any], state: str | None) -> dict[str, Any]:
    """A member of a closed case reads ``open: false`` (#5169), its source's word kept as ``open_at_source``.

    The head counts such a member under ``open_at_source_count`` and never as open (#2675); the member row
    says the same, so ``open`` is never true beside ``open_issue_count: 0``.
    """
    if state not in CLOSED_STATES or "open" not in out:
        return out
    return {**out, "open": False, "open_at_source": bool(out["open"])}


def _visible_issue(
    row: CtemCaseIssue, issue: SourceIssue | None, signal: dict[str, Any] | None = None
) -> dict[str, Any]:
    if row.source == SIGNAL_SOURCE:  # the signal that opened or joined the case: what it is, by name (#1936)
        out = {"source": row.source, "external_id": row.external_id, "open": row.open, **(signal or {})}
        if issue is not None:  # #2396: the primary assets its gate decision reached, which the case counts
            out["primary_assets"] = list(issue.primary_assets)
            out["primary_asset_links"] = primary_asset_links(issue)
            # #2635: the inventory assets its gate decision matched, so the case lists and counts them.
            if issue.assets:
                out["assets"] = list(issue.assets)
            # #4295: the other names of each inventory asset, folded to its one row.
            if issue.asset_aliases:
                out["asset_aliases"] = _aliases_json(issue)
            if issue.asset_ids:
                out["asset_ids"] = dict(issue.asset_ids)
            # #2890: the hosts its evidence named that the inventory lacks, never counted as matched assets.
            if issue.assets_not_in_inventory:
                out["assets_not_in_inventory"] = list(issue.assets_not_in_inventory)
            if issue.assets_not_in_inventory_more:
                out["assets_not_in_inventory_more"] = issue.assets_not_in_inventory_more
            # #2755: the CVE facts its enrichment read, so the case's CVE rollups agree with its aggregates.
            if issue.cve:
                out.update(
                    {
                        "cve": issue.cve,
                        "kev": issue.kev,
                        "kev_cves": list(issue.kev_cves),
                        "cvss": issue.cvss,
                        **_cvss_origin(issue),
                        "epss": issue.epss,
                        **_epss_origin(issue),
                    }
                )
        return out
    if issue is None:  # seen before, its product does not answer now or is no longer connected
        return {"source": row.source, "external_id": row.external_id, "open": row.open, "details_unavailable": True}
    return {
        "source": row.source,
        "external_id": row.external_id,
        "name": issue.name,
        "cve": issue.cve,
        "cvss": issue.cvss,
        **_cvss_origin(issue),
        "epss": issue.epss,
        **_epss_origin(issue),
        "kev": issue.kev,
        "assets": list(issue.assets),
        # #4295: the other names of each inventory asset, folded to its one row.
        **({"asset_aliases": _aliases_json(issue)} if issue.asset_aliases else {}),
        **({"asset_ids": dict(issue.asset_ids)} if issue.asset_ids else {}),
        "primary_assets": list(issue.primary_assets),
        # #2396: each primary asset with its link basis, proven (manual or OpenCRQ link) or inferred.
        "primary_asset_links": primary_asset_links(issue),
        "first_seen_at": issue.first_seen_at.isoformat() if issue.first_seen_at else None,
        "open": row.open,
        # The version knowledge of this viewer's own OpenCTI read (CTEM-11, #946; shown by #928).
        "installed_version": issue.installed_version,
        "fixed_version": issue.fixed_version,
        "fixed_by": issue.fixed_by,
        "course_of_action_name": issue.course_of_action_name if issue.fixed_version and not issue.fixed_by else None,
        "not_affected": bool(issue.not_affected),
        "declared_version_known": issue.declared_version_known,
        # Each installed version and what OpenCTI says of it (#1783): affected, not_affected or unknown,
        # with where the version was read, its asset count and its fix (#2038).
        "version_outcomes": [fact.as_dict() for fact in issue.version_outcomes],
        # The OpenAEV finding lifecycle (CTEM-14-UI): absent when the source carries none.
        **(
            {
                "retest_status": issue.retest_status,
                "last_tested_at": issue.last_tested_at,
                "retest_pending": issue.retest_pending,
            }
            if issue.retest_status or issue.retest_pending
            else {}
        ),
    }


def primary_asset_links(issue: SourceIssue) -> list[dict[str, str]]:
    """``[{name, basis}]`` of the primary assets *issue* reaches, ``proven`` or ``inferred`` (#2396)."""
    inferred = set(issue.inferred_primary_assets)
    return [{"name": j, "basis": "inferred" if j in inferred else "proven"} for j in issue.primary_assets]


#: How a case counts its primary assets (#2396): the reader repeats it beside the counts.
PRIMARY_ASSET_BASIS = (
    "primary_asset_count counts the primary assets a manual or OpenCRQ link proves; "
    "inferred_primary_asset_count those reached only through an inventory rule, a name match "
    "or the evidence; each issue row lists its primary assets with their basis"
)


def _member_label(member: str, view: ViewerView) -> str | None:
    signal = view.signal_details.get(member)
    if signal is not None:
        return signal.get("name") or None
    issue = view.issues.get(member)
    return (issue.cve or issue.name or None) if issue is not None else None


def visible_members(rows: list[CtemCaseIssue], view: ViewerView) -> list[CtemCaseIssue]:
    return [r for r in rows if view.sees(_member_id(r))]


#: The ``signal_type`` filter value of a case no signal member of which the viewer sees (split, legacy).
NO_SIGNAL_TYPE = "none"


def signal_types(case: CtemCase, rows: list[CtemCaseIssue], view: ViewerView) -> list[str]:
    """The trigger paths of the signals behind *case* this viewer sees, sorted (#2556).

    Read from ``view.signal_details``, already read for the row: no query. A visible
    signal member whose details were unreadable falls back to the case's own trigger
    path; a case with no visible signal member answers ``[]`` (the "No signal" value).
    """
    members = [_member_id(r) for r in rows if r.source == SIGNAL_SOURCE and view.sees(_member_id(r))]
    if not members:
        return []
    paths = {str(path) for m in members if (path := (view.signal_details.get(m) or {}).get("trigger_path"))}
    if not paths and case.trigger_path:
        paths.add(case.trigger_path)
    return sorted(paths)


def matches_signal_types(row: dict[str, Any], wanted: Iterable[str]) -> bool:
    """Whether a list row carries one of *wanted* (a trigger path, or ``none`` for no signal; OR inside the filter)."""
    wanted = set(wanted)
    if not wanted:
        return True
    types = row.get("signal_types") or []
    if not types:
        return NO_SIGNAL_TYPE in wanted
    return any(t in wanted for t in types)


SEVERITY_PRIORITY: dict[str, str] = {"P1": "critical", "P2": "high", "P3": "medium"}

#: The aggregates computed from member details: null for a viewer missing the details of an open member.
DETAIL_AGGREGATES: tuple[str, ...] = (
    "asset_count",
    "primary_asset_count",
    "inferred_primary_asset_count",
    "kev_count",
    "max_cvss",
    "max_epss",
)
#: Why they are null: the reader repeats it instead of reading "none".
AGGREGATES_RESTRICTED_REASON = (
    "unknown for this reader: some open issues of the case are not readable with their details "
    "(outside your scope, or their product did not answer); this is not a zero"
)
#: #7338: the same nulls when every such issue comes from a product no longer connected.
AGGREGATES_DISCONNECTED_REASON = (
    "unknown: the open issues without details come from a module that is no longer connected; this is not a zero"
)
#: The aggregates an open signal member leaves unknown when its CVEs' facts were not read (#2225).
FACT_AGGREGATES: tuple[str, ...] = ("kev_count", "max_cvss", "max_epss")
#: Why they are null: OpenCTI was not read for this reader (no access, or it failed), or it does not know the CVE.
FACTS_UNREAD_REASON = (
    "unknown for this reader: OpenCTI facts (KEV, CVSS, EPSS) were not read for some CVEs the case's "
    "signals name (no OpenCTI access for this reader, OpenCTI did not answer, or it does not know "
    "the CVE); this is not a zero"
)


def facts_unread(details: list[Any]) -> int:
    """The open signal members naming a CVE whose facts were not read (#2225): their KEV and scores are unknown."""
    return sum(1 for d in details if d.source == SIGNAL_SOURCE and tuple(getattr(d, "unknown_cves", ()) or ()))


def unread_fact_aggregates(details: list[Any]) -> tuple[str, ...]:
    """The fact aggregates the unread signal members leave unknown (#2225, #4362).

    KEV always; ``max_cvss`` / ``max_epss`` only when an unread member carries no score of its
    own (a Dependabot advisory's CVSS is the member's score, so the maximum is complete).
    """
    unread = [d for d in details if d.source == SIGNAL_SOURCE and tuple(getattr(d, "unknown_cves", ()) or ())]
    scored = {
        "max_cvss": all(getattr(d, "cvss", None) is not None for d in unread),
        "max_epss": all(getattr(d, "epss", None) is not None for d in unread),
    }
    return tuple(key for key in FACT_AGGREGATES if not scored.get(key, False))


def kev_count(details: list[Any]) -> int:
    """The KEV count of a case: each KEV CVE once (#2041).

    A product member counts when it is KEV. A signal member counts each KEV CVE
    it names (every one, not only its first) that no product member of the case
    carries and no other signal already counted: a signal enriched from OpenCTI
    and the OpenCTI issue of the same CVE are one vulnerability.
    """
    products = [d for d in details if d.source != SIGNAL_SOURCE]
    counted = {str(d.cve).upper() for d in products if d.cve}
    total = sum(1 for d in products if d.kev)
    for d in details:
        if d.source != SIGNAL_SOURCE:
            continue
        named = tuple(getattr(d, "kev_cves", ()) or ())
        if not named and d.kev and d.cve:  # a member cached before kev_cves
            named = (str(d.cve).upper(),)
        for cve in named:
            if cve not in counted:
                counted.add(cve)
                total += 1
    return total


def case_priority(severity: str | None, details: list[Any]) -> str:
    """The priority a case shows: its loop severity when set, else the default policy."""
    if severity in SEVERITY_PRIORITY:
        return SEVERITY_PRIORITY[severity]
    return rules.default_priority(details) if details else "low"


def counts_for_facts(state: str | None, row: CtemCaseIssue) -> bool:
    """Whether *row* is a member the case's CVE, KEV, CVSS and EPSS facts are computed on (#6304).

    An open case counts its open members (a member closed at source no longer weighs on it). A
    closed case counts every member: its rows read closed once the decision lands, and its facts
    say what the case was about (audit, reopen), never a "0 KEV" with no score.
    """
    return state in CLOSED_STATES or bool(row.open)


def summary(case: CtemCase, rows: list[CtemCaseIssue], view: ViewerView) -> dict[str, Any] | None:
    """The list row of *case* for this viewer, ``None`` when they see none of its issues."""
    visible = visible_members(rows, view)
    if not visible:
        return None
    # The members the case's facts are computed on (#6304): the open ones of an open case; every member
    # of a closed case, whose rows the decision or the source closed, so its CVE facts still read.
    counted = [r for r in rows if counts_for_facts(case.state, r)]
    details = [
        view.issues[_member_id(r)] for r in visible if counts_for_facts(case.state, r) and _member_id(r) in view.issues
    ]
    agg = rules.aggregates(details)
    # One device count (#6596): a member closed at source is still a device of the case, as its title, its owner
    # ratio and its asset table count it. The devices of the open members alone are ``open_asset_count``.
    members = [view.issues[_member_id(r)] for r in visible if _member_id(r) in view.issues]
    # #7484: with the devices its checks proved exposed that no issue names, as its asset table counts them.
    proven = case_check_evidence.added_devices(
        case.validations, case.remediation_kind, case_check_evidence.devices_named(members)
    )
    named_open: Any = agg["asset_count"]
    named: Any = rules.aggregates(members)["asset_count"]
    open_assets = 0 if case.state in CLOSED_STATES else named_open + sum(1 for _device, exposed in proven if exposed)
    agg["asset_count"] = named + len(proven)
    if agg["asset_count"]:
        agg["opened_on"] = []
    # One KEV CVE is counted once, from its product member, when a signal names it too (#2041).
    agg["kev_count"] = kev_count(details)
    # Open product members this viewer has no details of (hidden by scope, or seen before from a
    # product that does not answer now): the detail aggregates would count only part of the case,
    # so they are null with a reason, never a silent 0 a reader takes for "none". Signal members
    # carry no issue details for anyone and never restrict them.
    undetailed = [r.source for r in counted if r.source != SIGNAL_SOURCE and _member_id(r) not in view.issues]
    without_details = len(undetailed)
    # #7338: the products of the case no longer connected: their issues stay as they were, never unread.
    disconnected = sorted(set(undetailed) & set(view.absent))
    if without_details:
        agg = {**agg, **{key: None for key in DETAIL_AGGREGATES}}
    # A signal member whose CVE facts were not read: KEV and scores unknown, never "0 KEV" (#2225).
    unread = facts_unread(details)
    if unread:
        agg = {**agg, **{key: None for key in unread_fact_aggregates(details)}}
    unavailable = sorted(
        {r.source for r in visible if r.source != SIGNAL_SOURCE and _member_id(r) not in view.issues} - set(view.absent)
    )
    # #6694: a map stored under two names of macOS is served as the one product it is.
    fixes_of = product_fixes(getattr(case, "fixed_versions", None))
    # Kept and marked, never discarded (#2004): the running version is to validate first. Per device (#6705): a
    # version another member or a conclusive check (#2980) gives clears its own device; the reads of the case and
    # of the list add the inventory and the findings (``version_match.reconcile_rows_unverified``).
    marks = (
        version_missing.marks_of(
            details,
            members,
            case.validations,
            products=[str(p) for p in (*fixes_of, case.product_label) if p],
            several_products=len(fixes_of) > 1,
            restricted=sum(1 for r in rows if r.open and not view.sees(_member_id(r))),
        )
        if checks_versions(case.remediation_kind)
        else None
    )
    unverified = version_match.verdict(marks)
    return {
        "id": str(case.id),
        "title": case.title,
        "remediation_kind": case.remediation_kind,
        "product_label": case.product_label,
        "fixed_version": case.fixed_version,
        # The fix of each platform when the remediation names it (#1572), else {}; a product fixed on
        # several release lines is one text of its fixes, and fixed_lines lists them (#3954).
        "fixed_versions": {p: ", ".join(v) for p, v in fixes_of.items()},
        "fixed_lines": {p: v for p, v in fixes_of.items() if len(v) > 1},
        # {product, named, fixes} when the title names another version than the recorded fix (#6694), else null.
        "title_version_gap": title_version_gap(case),
        "state": case.state,
        "state_since": case.state_since.isoformat() if case.state_since else None,
        "owner_user_id": str(case.owner_user_id) if case.owner_user_id else None,
        # The platform group owning the case as a team (#2577); ``owner_user_id`` is then None (#5271).
        "owner_group_id": str(gid) if (gid := getattr(case, "owner_group_id", None)) else None,
        # One date for every reader (#6869): the one a person or an agent chose (``due_source`` ``chosen``),
        # else the SLA (``sla``, the same date as ``sla_due_at``).
        "due_at": due.isoformat() if (due := case_due.due_of(case)) else None,
        "due_source": case_due.due_source_of(case),
        "accepted_reason": case.accepted_reason,
        "accepted_until": case.accepted_until.isoformat() if case.accepted_until else None,
        # One case, one urgency (UX round 1 on #897, B3): a loop severity sets the
        # priority; otherwise computed on what this viewer sees.
        "priority": case_priority(case.severity, details),
        "priority_basis": (
            "loop severity" if case.severity in SEVERITY_PRIORITY else "default policy, on the issues you can see"
        ),
        "issue_count": len(rows),
        # A closed case works none of its members (#2675): those the source still reports open are
        # counted apart, open at source under a case closed by decision, never as open issues.
        "open_issue_count": 0 if case.state in CLOSED_STATES else sum(1 for r in rows if r.open),
        "open_at_source_count": sum(1 for r in rows if r.open) if case.state in CLOSED_STATES else 0,
        "restricted_count": len(rows) - len(visible),
        # The open members read without their details, and whether the detail aggregates are
        # therefore unknown for this viewer (null, never 0).
        "members_without_details": without_details,
        "aggregates_restricted": bool(without_details),
        "aggregates_reason": (
            None
            if not without_details
            else AGGREGATES_DISCONNECTED_REASON
            if set(undetailed) <= set(view.absent)
            else AGGREGATES_RESTRICTED_REASON
        ),
        # The open signal members whose CVE facts were not read (#2225), and why kev_count, max_cvss
        # and max_epss are then null.
        "members_facts_unread": unread,
        "facts_reason": FACTS_UNREAD_REASON if unread else None,
        "asset_count": agg["asset_count"],
        # The devices an open member still names (#6596), 0 on a closed case, null when the details are restricted.
        "open_asset_count": None if without_details else open_assets,
        "primary_asset_count": agg["primary_asset_count"],
        "inferred_primary_asset_count": agg["inferred_primary_asset_count"],
        "primary_asset_basis": PRIMARY_ASSET_BASIS,
        # #2635: no asset and no primary asset matched: what put the case in scope (scope source kinds).
        "opened_on": agg["opened_on"],
        "kev_count": agg["kev_count"],
        "max_cvss": agg["max_cvss"],
        # #4442: the CVSS version ("3", "4") and source (opencti, advisory) of max_cvss, null with it.
        "max_cvss_version": agg["max_cvss_version"] if agg["max_cvss"] is not None else None,
        "max_cvss_source": agg["max_cvss_source"] if agg["max_cvss"] is not None else None,
        "max_epss": agg["max_epss"],
        # #5323: where max_epss was read (opencti, advisory, opencrq), null with it.
        "max_epss_source": agg["max_epss_source"] if agg["max_epss"] is not None else None,
        # #4362: the highest advisory severity of the members (low ... critical), shown when no CVSS is
        # known, and whether every member is a development dependency; null with restricted details.
        "max_severity": None if without_details else agg["max_severity"],
        "development_only": False if without_details else bool(agg["development_only"]),
        "first_seen_at": agg["first_seen_at"].isoformat() if agg["first_seen_at"] else None,
        # When the case was opened and last changed (#1176): the list's Created, Age and Last change columns.
        "created_at": case.created_at.isoformat() if case.created_at else None,
        "updated_at": case.updated_at.isoformat() if case.updated_at else None,
        # The signals that opened or joined the case, counted on every member, seen or not.
        "signal_count": sum(1 for r in rows if r.source == SIGNAL_SOURCE),
        # The trigger paths of the signals this viewer sees (#2556): the list's Signal type filter.
        "signal_types": signal_types(case, rows, view),
        "details_unavailable": unavailable,
        # #7338: the products no longer connected that reported an issue of the case.
        "sources_disconnected": disconnected,
        # The loop (#857): ids, enums, dates and references only, the same for every viewer.
        "trigger_path": case.trigger_path,
        # A demo copy (#3475): listed only under the "Show demo cases" filter, outside the loop.
        "demo": bool(getattr(case, "demo", False)),
        "severity": case.severity,
        "sla_due_at": case.sla_due_at.isoformat() if case.sla_due_at else None,
        "sla_breached_at": case.sla_breached_at.isoformat() if case.sla_breached_at else None,
        # #4312: the newest scoping verdict is unproven, so the SLA date is indicative only.
        "sla_provisional": bool(getattr(case, "sla_provisional", False)),
        "risk_scenario_ids": list(case.risk_scenario_ids or []),
        # The OpenCRQ expected loss of a priced post-quantum case (#3879): orders the list.
        "risk_expected_loss": case.risk_expected_loss if view.opencrq else None,
        "risk_currency": case.risk_currency if view.opencrq else None,
        # #5415, #6227: a ticket the pass has not read in a full lap reads out of date with read_overdue.
        "tickets": _tickets_as_read(case),
        # #7475: without the record of a platform this viewer cannot read.
        "validations": [validation_steps.shown(v, view) for v in case.validations or [] if isinstance(v, Mapping)],
        "validation_plan": bool(case.validation_plan),
        "resolution_kind": case.resolution_kind,
        # A running version not read, or that OpenCTI cannot place (#2004): priority and SLA unchanged. What is
        # missing is said by device (#6705): ``version_unverified_code`` and ``version_missing``.
        **unverified,
        # Taken off by the reads that serve the row (``reconcile_rows_unverified``), never served.
        **(
            {version_missing.MARKS: marks}
            if unverified["version_unverified_code"] == version_missing.NOT_REPORTED
            else {}
        ),
    }


def _tickets_as_read(case: CtemCase) -> list[Any]:
    """#5415, #6227: the case's tickets, a managed one not read in a full lap of the pass marked read overdue."""
    return ticketing.with_read_age(case)


#: The running-versions record of a case (``case_version_history.KIND``, #1694).
VERSIONS_KIND = "versions"


#: An issue number of this platform's repository at the end of a sentence it wrote.
_ISSUE_NUMBER = re.compile(r" \(#\d{4,5}\)")
#: The platform's own sentences once stored with one under a person's or an agent's name.
_NUMBERED_SENTENCES = (
    "taken from the merged cases (#5690)",
    "learned after opening (#6263)",
    "advisory id maps to (#6263)",
)


def plain_reason(actor: str | None, reason: str | None) -> str | None:
    """*reason* without the issue numbers the platform wrote in it (#7345); a person's or an agent's words stay (pure)."""
    if not reason:
        return reason
    if actor == SYSTEM_ACTOR:
        return _ISSUE_NUMBER.sub("", reason)
    for sentence in _NUMBERED_SENTENCES:
        reason = reason.replace(sentence, _ISSUE_NUMBER.sub("", sentence))
    return reason


def _event(row: CtemCaseEvent, view: ViewerView) -> dict[str, Any]:
    # A review gate keeps the package it is bound to in ``issue`` (#4177): never a member.
    package = row.issue if row.kind == "gate" else None
    issue = None if row.kind == "gate" else row.issue
    if issue is not None and not view.sees(issue):
        issue = RESTRICTED
    # A member the viewer sees is named, never shown by its id (#1936): a signal by its subject,
    # a product issue by its CVE or name.
    label = _member_label(issue, view) if issue and issue != RESTRICTED else None
    # A signal with no name falls back to its trigger path label, as its Issues row does
    # (UX round 1 B2 on #1945).
    signal = view.signal_details.get(issue) if issue and issue != RESTRICTED else None
    path_label = signal.get("trigger_path_label") if signal is not None else None
    # A treatment plan's name and OpenCRQ link go to a viewer who reads OpenCRQ only (#1068).
    # A threat package's Grouping and coverage go to a viewer who reads OpenCTI only (#1115).
    # A validation scenario's name and OpenAEV link go to a viewer who reads OpenAEV only (#2468).
    hidden = (
        (row.kind in ("treatment_plan", "risk") and not view.opencrq)
        or (row.kind == "threat_package" and not view.opencti)
        or (row.kind == "scenario" and not view.openaev)
    )
    named: dict[str, Any] = {}
    if package:
        # The threat package a review gate was filed, passed or answered for, to an OpenCTI reader (#4177).
        named = {"package": package if view.opencti else None}
    if row.kind == "gate" and getattr(row, "work_item_id", None):
        # The decision item a gate waited or was answered on (#6055): several gates of one key told apart.
        named["work_item_id"] = row.work_item_id
    if row.kind == "threat_package":
        # ``from`` holds the coverage id, never a previous value (#2429): named alongside.
        named = {
            "grouping_id": None if hidden else row.to_value,
            "coverage_id": None if hidden else row.from_value,
        }
    reason = plain_reason(row.actor, row.reason)
    origin = merged_from(row)
    if origin is not None:
        # #6450: a verdict a merge brought in names the case it was written on, so no reader takes it as this one's.
        named["merged_from"] = origin
        reason = f"From a case merged into this one: {reason}" if reason else reason
    return {
        # The entry's own id (#6473): what a decision item names and get_ctem_case reads back.
        "id": str(row.id) if getattr(row, "id", None) else None,
        **named,
        "at": row.at.isoformat() if row.at else None,
        "actor": row.actor,
        "kind": row.kind,
        "issue": issue,
        "issue_label": label,
        "issue_path_label": path_label,
        "from": None if hidden or origin is not None else row.from_value,
        "to": None if hidden else row.to_value,
        "reason": None if hidden else reason,
        "evidence": None if hidden else row.evidence,
    }


def _clean_read(read: dict[str, Any] | None) -> dict[str, Any] | None:
    """An agent read as the header draws it (#5284): what and agent with no id or internal step."""
    if read is None:
        return None

    return {
        **read,
        "what": case_header_text.header_text(read.get("what")),
        "agent": case_header_text.clean_header_text(read.get("agent")) or None,
    }


def case_position(
    events: Iterable[Any], view: ViewerView, owner: object = None, *, state: str | None = None
) -> dict[str, Any]:
    """Where one case stands, from the history this viewer is served (#1503).

    ``phase``: its CTEM phase (the list's grouping and the Kanban by phase);
    ``waiting_on``: the gate it waits on, who and since when (``None`` when none); who is a person's
    id: the one the gate names, else the case *owner* (#2452, ``case_audit.open_wait``);
    ``stalled_since``: when the sweep found it waiting on nobody, while that is still its newest
    event (``None`` once anything happened to the case after it, #1736);
    ``evidence_read``: the agent read the case waits on when every open evidence request is one
    (#4849, ``evidence_requests.agent_evidence_wait``: what, agent, next try, count), else ``None``:
    no decision is owed for it, the page says the read instead of a person.

    A case in a closed *state* waits on nobody (#4677): ``waiting_on`` and ``evidence_read`` are
    ``None``, whatever its history holds; its ``phase`` stays the last one it worked in.

    Read from the events' columns in one pass (``case_audit.position``, #4152): *events* are
    event rows or the columns ``cases_store.position_events_of`` reads. The fields *view* may
    be refused (:func:`_event` hides them on a treatment plan, a risk, a threat package and a
    scenario) never decide a position: those kinds take their phase from their kind alone, so the
    answer is the one the served events gave, for every viewer.
    """
    del view  # the position of a case is the same for every viewer who sees the case
    rows = [row for row in events if row.kind != VERSIONS_KIND]
    position = audit.position(rows, owner)
    position["evidence_read"] = _clean_read(evidence_requests.agent_evidence_wait(rows))
    if state in CLOSED_STATES:
        position["waiting_on"] = None
        position["evidence_read"] = None
    elif state and state != "waiting_decision" and not (position["waiting_on"] or {}).get("gate"):
        # A park with no gate is over once the case is in another state: a merged case's own move there (#7441).
        position["waiting_on"] = None
    return position


#: A detection gap the detection desk proposed on the case (#2393): from the gap key
#: ``<asset>:<technique>:<root cause>`` (#4380; ``<inject>:<asset>`` before it), to the root cause
#: (or ``answered:<outcome>``), reason the remediation, evidence ``{technique, simulation_id,
#: inject_id, evidence, rule_draft, rule_language, item_id}`` as JSON.
DETECTION_GAP_KIND = "detection_gap"

#: The sightings one gap keeps on the case, newest last (#4380).
MAX_GAP_SIGHTINGS = 50


def rule_draft_digest(draft: object) -> str:
    """A short digest of a drafted rule, white space aside; empty for no draft (#7546). Pure."""
    words = " ".join(str(draft or "").split())
    return hashlib.sha256(words.encode()).hexdigest()[:16] if words else ""


def _answer_rule_id(evidence: str | None) -> str:
    """The rule an answer of a gap read back, empty when it names none. Pure."""
    try:
        read = json.loads(evidence or "{}")
    except ValueError:
        return ""
    return str(read.get("rule_id") or "") if isinstance(read, dict) else ""


def detection_gaps_of(events: list[CtemCaseEvent]) -> list[dict[str, Any]]:
    """The detection gaps proposed on the case, one per gap key, oldest first (#2393).

    Each carries its proposal (root cause, remediation, drafted rule, decision item)
    and its answer once given; a gap proposed again keeps its first decision item when
    the newer proposal names none, takes the newer drafted rule when one is given, and
    adds the simulation, inject and evidence to ``sightings`` (#4380). #7546: the rule an answer read
    back stays on the gap (``deployed_rule``) when it is proposed again, and ``deploy_passed`` says
    its gate let the deploy run with no card, until an answer is recorded.
    """
    from app.services.work_item_case_decision_fold import APPLIED_GAP_OUTCOMES

    gaps: dict[str, dict[str, Any]] = {}
    rows = [e for e in events if e.kind == DETECTION_GAP_KIND and e.from_value]
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        key = str(row.from_value)
        at = row.at.isoformat() if row.at else None
        to = row.to_value or ""
        if to.startswith("answered:"):
            if key in gaps:
                outcome = to.split(":", 1)[1]
                gaps[key]["answer"] = {"outcome": outcome, "by": row.reason, "at": at}
                gaps[key].pop("deploy_passed", None)
                rule_id = _answer_rule_id(row.evidence)
                if rule_id and outcome.strip().lower() in APPLIED_GAP_OUTCOMES:
                    gaps[key]["deployed_rule"] = {
                        "rule_id": rule_id,
                        "draft": rule_draft_digest(gaps[key].get("rule_draft")),
                        "at": at,
                    }
            continue
        try:
            detail = json.loads(row.evidence or "{}")
        except ValueError:
            detail = {}
        before = gaps.get(key) or {}
        sighting = {
            "simulation_id": detail.get("simulation_id"),
            "inject_id": detail.get("inject_id"),
            "evidence": detail.get("evidence"),
            "at": at,
        }
        sightings = [*(before.get("sightings") or []), sighting][-MAX_GAP_SIGHTINGS:]
        gaps[key] = {
            "key": key,
            "root_cause": to,
            "remediation": row.reason or before.get("remediation"),
            "technique": detail.get("technique") or before.get("technique"),
            "simulation_id": detail.get("simulation_id"),
            "evidence": detail.get("evidence"),
            "rule_draft": detail.get("rule_draft") or before.get("rule_draft"),
            "rule_language": detail.get("rule_language") or before.get("rule_language"),
            # #6052: the endpoint prevention control a no_response gap is fixed by, its Done read back.
            "prevention_change": detail.get("prevention_change") or before.get("prevention_change"),
            "decision_item_id": detail.get("item_id") or before.get("decision_item_id"),
            "proposed_at": before.get("proposed_at") or at,
            "sightings": sightings,
            "answer": None,
        }
        if before.get("deployed_rule"):
            gaps[key]["deployed_rule"] = before["deployed_rule"]
        # A pass is for the rule it was given on: a changed draft needs its own decision.
        same_draft = rule_draft_digest(gaps[key]["rule_draft"]) == rule_draft_digest(before.get("rule_draft"))
        if detail.get("deploy_passed") or (before.get("deploy_passed") and same_draft):
            gaps[key]["deploy_passed"] = True
    return list(gaps.values())


#: #6043: the answer of a detection gap the case already covers by a deployed or approved change
#: (``to`` ``answered:covered``): no card, the gap re-tested against that change.
COVERED_OUTCOME = "covered"
#: #6043: the applied change kinds that cover a detection gap of their technique.
DETECTION_CHANGE_KINDS: frozenset[str] = frozenset({"detection_rule", "configuration", "control_restored"})


def applied_detection_changes_of(events: list[CtemCaseEvent]) -> list[dict[str, Any]]:
    """The detection changes the case deployed (#6043), oldest first, each with its techniques and asset scope.

    An ``applied_change`` of a kind in :data:`DETECTION_CHANGE_KINDS`: its techniques are those its
    evidence names (written since #6043), else the ids its ``pushed`` text carries; its asset the
    scope it was recorded with, ``None`` when it named none (tenant-wide). A change naming no
    technique covers nothing. Pure.
    """
    out: list[dict[str, Any]] = []
    rows = [e for e in events if e.kind == "applied_change" and (e.to_value or "") in DETECTION_CHANGE_KINDS]
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        try:
            detail = json.loads(row.evidence or "{}")
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        techniques = case_facts.techniques_in(detail.get("techniques")) or case_facts.techniques_in(row.reason)
        if not techniques:
            continue
        out.append(
            {
                "event_id": str(row.id) if getattr(row, "id", None) else None,
                "kind": row.to_value,
                "integration": row.from_value,
                # #6381: the provider key, stored since then, else read in the text as written.
                "platform": str(detail.get("platform") or "") or detection_platform(str(row.from_value or "").strip()),
                "ids": [str(i) for i in detail.get("ids") or []][:20],
                # #6381: the ids of earlier changes this one replaced (removed on the platform).
                "replaces": [str(i) for i in detail.get("replaces") or [] if str(i).strip()][:20],
                "techniques": techniques,
                "asset": str(detail.get("asset") or "").strip() or None,
                "pushed": str(row.reason or "")[:1000],
                "rollback": str(detail.get("rollback") or "").strip()[:500] or None,
                "at": row.at.isoformat() if row.at else None,
            }
        )
    return out


def _rule_ids(change: Mapping[str, Any]) -> frozenset[str]:
    """The rule ids a deployed change carries, stripped (#6381). Pure."""
    return frozenset(str(i).strip() for i in change.get("ids") or [] if str(i).strip())


def _platform_of(change: Mapping[str, Any]) -> str:
    """The provider key of the integration that carries a change, its text lower-cased when unknown (#6381). Pure."""
    text = str(change.get("integration") or "").strip()
    return str(change.get("platform") or "") or detection_platform(text) or text.lower()


def retired_rule_ids(changes: list[dict[str, Any]]) -> dict[str, frozenset[str]]:
    """The ids of each change a later change of the same integration replaced, by change identity (#6381). Pure.

    A change lists in ``replaces`` the ids it replaced on its security platform (the rule deleted there):
    from then on those ids are no longer deployed. Only a later change retires an id. A change with no
    retired id is absent.
    """
    out: dict[str, frozenset[str]] = {}
    for n, change in enumerate(changes):
        ids = _rule_ids(change)
        if not ids:
            continue
        gone = {
            str(i).strip()
            for later in changes[n + 1 :]
            if _platform_of(later) == _platform_of(change)
            for i in later.get("replaces") or []
        } & ids
        if gone:
            out[_change_identity(change)] = frozenset(gone)
    return out


def covering_changes(changes: list[dict[str, Any]], technique: object, asset: object = "") -> list[dict[str, Any]]:
    """The deployed changes of *changes* on *technique* whose scope takes in *asset* (#6043). Pure.

    Same technique (normalised; a sub-technique change covers that sub-technique only, a parent
    change covers its sub-techniques) and an asset scope that is tenant-wide or the asset itself.
    #6381: a change a rule of which a later change replaced covers nothing: which of its techniques the
    replaced rule detected is not recorded, so none is claimed as still detected.
    """
    wanted = case_facts.normalised_technique(str(technique or ""))
    if not case_facts.TECHNIQUE_ID.fullmatch(wanted):
        return []
    retired = retired_rule_ids(changes)
    return [c for c in changes if not retired.get(_change_identity(c)) and _on_technique(c, wanted, asset)]


def _on_technique(change: Mapping[str, Any], technique: str, asset: object) -> bool:
    """Whether *change* names *technique* or its parent, on a scope that takes in *asset* (#6043). Pure."""
    scope, host = (str(a or "").strip().lower() for a in (change.get("asset"), asset))
    named = any(t == technique or technique.startswith(f"{t}.") for t in change.get("techniques") or [])
    return named and (not scope or not host or scope == host)


def _change_identity(change: Mapping[str, Any]) -> str:
    """The identity of a deployed change: its event id, else the object itself (#6111)."""
    return str(change.get("event_id") or id(change))


def same_technique_changes(changes: list[dict[str, Any]], event_id: str) -> list[dict[str, Any]]:
    """The other live detection changes on a technique and scope of the change *event_id* (#6381). Pure.

    Facts for the agent that recorded it, never a verdict: a shared technique does not say that two rules
    detect the same thing. An id a later change replaced is left out, and so is a change with no id left.
    ``ids_in_other_changes`` are the ids another live change records too, so a rollback may revert both.
    """
    retired = retired_rule_ids(changes)
    live: list[dict[str, Any]] = []
    for change in changes:
        gone = retired.get(_change_identity(change), frozenset())
        ids = [i for i in dict.fromkeys(change["ids"]) if i not in gone]
        if ids or not gone:
            live.append({**change, "ids": ids})
    recorded = next((c for c in live if c["event_id"] == event_id), None)
    if recorded is None:
        return []
    held = Counter((_platform_of(c), i) for c in live for i in c["ids"])
    return [
        {
            "ids": c["ids"],
            "ids_in_other_changes": [i for i in c["ids"] if held[_platform_of(c), i] > 1],
            "platform": c["platform"] or c["integration"],
            **{k: c[k] for k in ("kind", "techniques", "asset", "pushed", "rollback", "at")},
        }
        for c in live
        if c is not recorded
        and (
            any(_on_technique(c, t, recorded["asset"]) for t in recorded["techniques"])
            or any(_on_technique(recorded, t, c["asset"]) for t in c["techniques"])
        )
    ]


#: The file extension of a drafted rule's language (#5194): the case page opens each rule as a chat
#: artifact by this name, so the panel highlights it as the chat does. Unknown languages are text.
_RULE_EXTENSIONS: dict[str, str] = {
    "sigma": "sigma",
    "kql": "kql",
    "kusto": "kql",
    "spl": "spl",
    "splunk": "spl",
    "yara": "yar",
    "suricata": "rules",
    "snort": "rules",
    "eql": "eql",
}


def open_detection_gap_count(gaps: list[dict[str, Any]]) -> int:
    """The detection gaps of the case with no answer yet (#5284): techniques a simulated attack ran undetected.

    The case header says it as a why-now reason ("N attack techniques not detected"). Pure.
    """
    return sum(1 for gap in gaps if not gap.get("answer") and gap.get("root_cause") not in PRODUCT_DEFECT_CAUSES)


#: #5659: the root causes that say the detection fired and the collector did not attribute it to the
#: inject: a product defect of the collector, never a missing control and never a person's fix.
PRODUCT_DEFECT_CAUSES: tuple[str, ...] = ("matching_defect", "broken_collector")
#: #5659: a detection the desk read from the security platform directly (the alert carrying the inject's
#: run key, on the device, in the inject's time window), the source named in its evidence.
DIRECT_DETECTION_KIND = "direct_detection"
#: #5659: the collector's miss on one simulation, one event per root cause and simulation listing the
#: techniques it missed; an event, never a decision.
PRODUCT_DEFECT_KIND = "product_defect"


def _evidence(row: Any) -> dict[str, Any]:
    try:
        found = json.loads(row.evidence or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


_COLLECTOR_SCORE = re.compile(r"[\s,;(]*\bcollector\s+(\d+)\s*/\s*(\d+)\)?", re.IGNORECASE)


def parse_collector_score(text: object) -> tuple[tuple[int, int] | None, str]:
    """The collector's ``(detected, total)`` a direct-read evidence names, and the source left (#5659). Pure.

    The desk writes the alert it read (``edr alert 42``) and the collector's score of the simulation as
    ``collector N/M``; the score is ``None`` when absent or impossible (N > M, M = 0).
    """
    raw = str(text or "")
    found = _COLLECTOR_SCORE.search(raw)
    source = (_COLLECTOR_SCORE.sub("", raw) if found else raw).strip(" ,;")
    if not found:
        return None, source
    detected, total = int(found.group(1)), int(found.group(2))
    return ((detected, total) if 0 <= detected <= total and total > 0 else None), source


def product_defect_key(root_cause: str, simulation_id: str | None) -> str:
    """The ``from_value`` of a case's product defect event (#5659): the cause, then the simulation. Pure."""
    return f"{str(root_cause).strip()}:{str(simulation_id or '').strip() or 'unknown'}"[:200]


def product_defects_of(events: Iterable[Any]) -> list[dict[str, Any]]:
    """The collector misses recorded on the case (#5659), one per root cause and simulation, oldest first. Pure.

    Each names the root cause, the simulation, the techniques, injects and assets the collector missed,
    and the sources that proved the detection fired.
    """
    out: dict[str, dict[str, Any]] = {}
    rows = [e for e in events if e.kind == PRODUCT_DEFECT_KIND and e.from_value]
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        detail = _evidence(row)
        key = str(row.from_value)
        entry = out.setdefault(
            key,
            {
                "key": key,
                "root_cause": detail.get("root_cause") or row.to_value,
                "simulation_id": detail.get("simulation_id"),
                "techniques": [],
                "injects": [],
                "assets": [],
                "sources": [],
                "remediation": None,
                "at": row.at.isoformat() if row.at else None,
            },
        )
        # One miss per cause and simulation: each inject the desk recorded adds to it, never a second entry.
        for listed, single in (
            ("techniques", "technique"),
            ("injects", "inject_id"),
            ("assets", "asset_id"),
            ("sources", "detected_by"),
        ):
            found = str(detail.get(single) or "").strip()
            if found and found not in entry[listed]:
                entry[listed].append(found)
        entry["remediation"] = row.reason or entry["remediation"]
    return list(out.values())


def detection_coverage_of(events: Iterable[Any]) -> dict[str, Any] | None:
    """The case's detection figure of its newest measured simulation (#5659), ``None`` when none. Pure.

    The collector's score counts the detections it attributed; a detection the desk read from the
    security platform directly (:data:`DIRECT_DETECTION_KIND`) on an inject the collector scored as
    missed adds to it, its source named, so a collector miss never understates the coverage.
    """
    rows = list(events)
    measured: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        if row.kind != PRODUCT_DEFECT_KIND:
            continue
        detail = _evidence(row)
        total, collector = detail.get("injects_total"), detail.get("collector_detected")
        if not isinstance(total, int) or total <= 0 or not isinstance(collector, int):
            continue
        simulation = str(detail.get("simulation_id") or "")
        measured[simulation] = {"total": total, "collector": max(0, min(collector, total))}
        if simulation in order:
            order.remove(simulation)
        order.append(simulation)
    if not order:
        return None
    simulation = order[-1]
    direct: dict[str, str] = {}
    for row in rows:
        if row.kind != DIRECT_DETECTION_KIND:
            continue
        detail = _evidence(row)
        if str(detail.get("simulation_id") or "") != simulation:
            continue
        inject = str(detail.get("inject_id") or row.from_value or "")
        direct.setdefault(inject, str(detail.get("detected_by") or ""))
    figure = measured[simulation]
    detected = min(figure["total"], figure["collector"] + len(direct))
    return {
        "simulation_id": simulation or None,
        "detected": detected,
        "total": figure["total"],
        "collector_detected": figure["collector"],
        "direct_detected": len(direct),
        "direct_sources": sorted({s for s in direct.values() if s}),
        "source": "collector and direct security-platform read" if direct else "collector",
    }


#: A top-level ``title:`` / ``level:`` line of a rule's text (Sigma YAML), quotes stripped (#5363).
_RULE_TITLE = re.compile(r"^title:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_RULE_LEVEL = re.compile(r"^level:[ \t]*['\"]?(critical|high|medium|low)['\"]?[ \t]*$", re.MULTILINE | re.IGNORECASE)


def rule_title_of(text: str) -> str | None:
    """What a drafted rule detects, its own ``title:`` (#5363); ``None`` when its text names none. Pure."""
    found = _RULE_TITLE.search(text or "")
    title = found.group(1).strip().strip("'\"").strip() if found else ""
    return title[:120] or None


def rule_level_of(text: str) -> str | None:
    """The severity a drafted rule declares (a Sigma ``level:``, critical to low), else ``None``. Pure."""
    found = _RULE_LEVEL.search(text or "")
    return found.group(1).lower() if found else None


def detection_rules_of(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The detection rules the detection desk drafted on the case, one per gap that carries one (#5194).

    Each names the rule by what it detects (#5363: ``filename`` is the rule's own title then its
    technique in brackets, "Ransomware encryption burst (T1486).sigma", the bare technique only when
    the rule has no title; unique on the case), with its ``title`` and declared ``level``, language,
    text, gap key and root cause, when it was proposed and the answer's outcome (``None`` while open).
    Read from :func:`detection_gaps_of`, so a reader sees exactly the rules the case read gives them,
    with no chat round trip. Pure.
    """
    rules: list[dict[str, Any]] = []
    taken: set[str] = set()
    for gap in gaps:
        text = gap.get("rule_draft")
        if not text:
            continue
        language = str(gap.get("rule_language") or "").strip().lower()
        extension = _RULE_EXTENSIONS.get(language, "txt")
        technique = case_facts.normalised_technique(gap.get("technique")) or "rule"
        title = rule_title_of(text)
        if title:
            # A file name a reader understands: no path separator, the technique kept in brackets.
            readable = re.sub(r"[\\/:*?\"<>|\s]+", " ", title).strip(" .") or "rule"
            stem = f"{readable} ({technique})" if technique != "rule" else readable
        else:
            stem = re.sub(r"[^A-Za-z0-9.-]+", "-", technique).strip("-") or "rule"
        name = f"{stem}.{extension}"
        n = 2
        while name in taken:
            name = f"{stem} {n}.{extension}" if title else f"{stem}-{n}.{extension}"
            n += 1
        taken.add(name)
        answer = gap.get("answer") or {}
        rules.append(
            {
                "key": gap.get("key"),
                "filename": name,
                "title": title,
                "level": rule_level_of(text),
                "language": language or None,
                "text": text,
                "technique": gap.get("technique"),
                "root_cause": gap.get("root_cause"),
                "proposed_at": gap.get("proposed_at"),
                "outcome": answer.get("outcome"),
            }
        )
    return rules


#: A control a person accepted as unmet on one asset for one technique (#4384): a residual risk
#: of a remediation decision (a detection-only fix leaving prevention unmet). From the key
#: ``<asset>|<technique>|<control>``, to the end of the acceptance (ISO, empty: no end),
#: reason why, evidence ``{asset_id, technique, control, by}`` as JSON.
ACCEPTED_CONTROL_KIND = "accepted_control"
#: A gap a simulation saw again on a control the case accepted as unmet (#4384): no decision item.
#: From the gap key, to the root cause, evidence the gap and the acceptances it matched as JSON.
ACCEPTED_RESIDUAL_KIND = "accepted_residual"
#: The controls an expectation measures, the detection desk's ``missing`` values.
GAP_CONTROLS: tuple[str, ...] = ("prevention", "detection", "logging")


def accepted_control_key(asset_id: str, technique: str, control: str) -> str:
    """The key of an accepted control (#4384): one asset, one technique, one control."""
    return f"{str(asset_id).strip()}|{str(technique).strip().upper()}|{str(control).strip().lower()}"[:300]


def accepted_controls_of(events: Iterable[Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """The controls accepted as unmet on the case, one per key, the newest acceptance kept (#4384).

    ``active`` is false once ``until`` has passed: an expired acceptance no longer silences a gap.
    """
    now = now or datetime.now(UTC)
    accepted: dict[str, dict[str, Any]] = {}
    rows = [e for e in events if getattr(e, "kind", None) == ACCEPTED_CONTROL_KIND and getattr(e, "from_value", None)]
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        try:
            detail = json.loads(row.evidence or "{}")
        except ValueError:
            detail = {}
        until: datetime | None = None
        if row.to_value:
            try:
                until = datetime.fromisoformat(str(row.to_value))
            except ValueError:
                until = None
            if until is not None and until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
        accepted[str(row.from_value)] = {
            "key": str(row.from_value),
            "asset_id": detail.get("asset_id"),
            "technique": detail.get("technique"),
            "control": detail.get("control"),
            "reason": row.reason,
            "by": detail.get("by"),
            "at": row.at.isoformat() if row.at else None,
            "until": until.isoformat() if until else None,
            "active": until is None or until > now,
        }
    return list(accepted.values())


def accepted_residual(
    events: Iterable[Any], asset_id: str, technique: str, missing: Iterable[str], now: datetime | None = None
) -> list[dict[str, Any]]:
    """The active acceptances covering EVERY missing control of a gap, empty when one is not covered (#4384).

    A gap whose detection was never accepted still goes to a person, even when its prevention was.
    """
    wanted = [accepted_control_key(asset_id, technique, c) for c in missing]
    if not wanted or not str(asset_id).strip() or not str(technique).strip():
        return []
    active = {a["key"]: a for a in accepted_controls_of(events, now) if a["active"]}
    if not all(key in active for key in wanted):
        return []
    return [active[key] for key in dict.fromkeys(wanted)]


def treatment_plan_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """The treatment plan attached to the case: its newest ``treatment_plan`` event (#1068), whatever the order."""
    plans = [row for row in events if row.kind == "treatment_plan" and row.at is not None]
    newest = max(plans, key=lambda row: row.at) if plans else None
    if newest is None or not newest.to_value:
        return None
    return {
        "id": newest.to_value,
        "name": newest.reason,
        "url": newest.evidence,
        "at": newest.at.isoformat() if newest.at else None,
    }


def treatment_plan_for(events: list[CtemCaseEvent], view: ViewerView) -> dict[str, Any] | None:
    """The case's treatment plan as this viewer may read it (#1068).

    Whether a plan is attached, and when, goes to every viewer of the case; the
    plan's id, name and OpenCRQ link only to a viewer whose own OpenCRQ read is
    available (as the exploitation reading, #936), else ``restricted``.
    """
    plan = treatment_plan_of(events)
    if plan is None:
        return None
    if not view.opencrq:
        return {"restricted": True, "at": plan["at"]}
    return {**plan, "restricted": False}


def risk_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """The case's expected loss as risk quantification read it (#3068), from its ``risk`` events.

    The header figures belong to ONE scenario, the newest record's (#5436): ``before`` is the first
    figure recorded on it before any treatment (its oldest ``priced`` or ``planned`` record),
    ``planned`` its newest plan's simulated after, ``after`` its newest re-priced figure once the
    re-test passed; ``avoided`` is ``before - after`` when both are known, never across scenarios.
    A case re-priced on another scenario names the earlier ones in ``superseded_scenarios``; their
    records stay in ``history``. A record in another currency than the first is left out, never
    added across currencies.
    """
    rows = sorted(
        (e for e in events if e.kind == "risk" and e.at is not None and e.evidence),
        key=lambda e: e.at,
    )
    records: list[dict[str, Any]] = []
    for row in rows:
        try:
            record = json.loads(row.evidence or "{}")
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append({**record, "at": row.at.isoformat()})
    if not records:
        return None
    currency = records[0].get("currency")
    same = [r for r in records if r.get("currency") == currency]
    newest = same[-1]
    scenario_id = newest.get("scenario_id")
    current = [r for r in same if r.get("scenario_id") == scenario_id]
    superseded: dict[Any, str] = {}
    for r in same:
        if r.get("scenario_id") != scenario_id:
            superseded[r.get("scenario_id")] = r["at"]
    before = next((r["expected_loss_before"] for r in current if r.get("expected_loss_before") is not None), None)
    planned = next(
        (r for r in reversed(current) if r.get("stage") == "planned" and r.get("expected_loss_after") is not None),
        None,
    )
    repriced = next(
        (r for r in reversed(current) if r.get("stage") == "repriced" and r.get("expected_loss_after") is not None),
        None,
    )
    after = repriced["expected_loss_after"] if repriced else None
    return {
        "currency": currency,
        "scenario_id": scenario_id,
        "scenario_url": next((r["scenario_url"] for r in reversed(current) if r.get("scenario_url")), None),
        "plan_id": next((r["plan_id"] for r in reversed(current) if r.get("plan_id")), None),
        "expected_loss_before": before,
        "expected_loss_planned": planned["expected_loss_after"] if planned else None,
        "expected_loss_after": after,
        "loss_avoided": before - after if before is not None and after is not None else None,
        "repriced_at": repriced["at"] if repriced else None,
        "superseded_scenarios": [{"scenario_id": sid, "at": at} for sid, at in superseded.items()],
        "history": same,
    }


def scoping_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """What the case header shows of scoping (#5128): ``{verdict, score, bar, at, relevance}`` or ``None``.

    The verdict from the case's current ``Verdict scoping:`` note (its own newest, never a folded case's
    over it: ``case_scoping_origin.current_scoping``, #6450); the score and bar from the ``relevance``
    event written with it, at the same instant (#5329): the analyst's structured figures, never the
    note's wording. A verdict with no relevance record serves no figure. ``relevance`` is what the
    relevance panel shows of that record (#5355, ``relevance_record.relevance_explained``): the factors,
    the qualifying rule, the decisive factor and the scorer; ``None`` without a record, its
    ``factors`` ``None`` on a record written before they were. ``below_bar_settled`` is served when the
    record carries it (#6415). A read path: nothing is written.
    """
    current = current_scoping(row for row in events if row.at is not None)
    if current is None:
        return None
    newest, written = current
    at = review_gate.aware(newest.at)
    records = [
        row
        for row in written
        if row.kind == case_relevance.RELEVANCE_KIND and row.at is not None and review_gate.aware(row.at) == at
    ]
    relevance = case_relevance.relevance_of(records[-1].evidence) if records else None
    headline = scoping_verdicts.scoping_headline(newest.reason, relevance)
    if not headline:
        return None
    served = {**headline, "at": at.isoformat(), "relevance": relevance_record.relevance_explained(relevance)}
    if relevance is not None and isinstance(relevance.get("below_bar_settled"), bool):
        # #6415: the scorer's flag, when recorded: false says a fact no source read could lift the score.
        served["below_bar_settled"] = relevance["below_bar_settled"]
    return served


def pir_quality(pir: Any) -> dict[str, Any]:
    """The decisive PIR as the relevance panel names it (#5355): its name and the policy fields left empty.

    ``missing`` lists ``question``, ``owner`` and ``review_cadence`` when the organization left them
    empty: an input-quality flag the panel shows, never a change to the PIR. Pure.
    """
    missing = [
        name for name in ("question", "owner", "review_cadence") if not str(getattr(pir, name, "") or "").strip()
    ]
    return {
        "id": str(getattr(pir, "pir_id", "") or ""),
        "name": str(getattr(pir, "name", "") or ""),
        "missing": missing,
    }


async def with_scoping_pir(db: Any, body: dict[str, Any]) -> None:
    """Name the decisive PIR of a case read's relevance and flag its empty policy fields (#5355).

    Reads the stored PIR the relevance record names (``pir_id``) and writes ``pir_quality`` of it on
    ``body.scoping.relevance.pir``; nothing when the record names no PIR or the PIR is not stored.
    A read path: nothing is written to the database.
    """
    scoping = body.get("scoping")
    relevance = scoping.get("relevance") if isinstance(scoping, dict) else None
    pir_id = relevance.get("pir_id") if isinstance(relevance, dict) else None
    if not pir_id or not isinstance(relevance, dict):
        return
    row = await _stored_pir(db, str(pir_id))
    if row is not None:
        relevance["pir"] = pir_quality(row)
        return
    # #6024: no stored row names it: the name the opening signal's PIR read carries, never null silently.
    opening = body.get("opening_pir")
    if isinstance(opening, dict) and opening.get("name") and _pir_key(opening.get("id")) == _pir_key(pir_id):
        relevance["pir"] = {"id": str(pir_id), "name": str(opening["name"]), "missing": []}


def _pir_key(value: object) -> str:
    """#6024: a PIR id in one form: the OpenCTI internal id, ``pir--<uuid>`` read as ``<uuid>``. Pure."""
    text_value = str(value or "").strip().lower()
    return text_value.removeprefix("pir--")


async def _stored_pir(db: Any, pir_id: str) -> Any:
    """#6024: the stored PIR *pir_id* names, matched on the OpenCTI id in either form; ``None`` when none."""
    from app.models.organization_pir import OrganizationPir

    key = _pir_key(pir_id)
    if not key:
        return None
    forms = list(dict.fromkeys([pir_id, key, f"pir--{key}"]))
    query = select(OrganizationPir).where(OrganizationPir.pir_id.in_(forms)).limit(1)
    try:
        return (await db.execute(query)).scalars().first()
    except Exception:
        logger.info("CTEM cases: the stored PIR was not read", exc_info=True)
        return None


#: The trigger paths whose signal evidence carries a PIR read (``ctem_signal_listeners``, CTEM-05).
_PIR_PATHS = ("relevant_threat", "new_vulnerability")


def opening_pir_of(signals: Iterable[Any], bars: Mapping[str, int], default_bar: int) -> dict[str, Any] | None:
    """#6024: the PIR match a case was opened on, from its signals' evidence. Pure.

    ``{id, score, bar, entity}`` of the highest PIR score at delivery among *signals* (each a row with
    ``evidence``, ``subject_label``, ``subject_ref``), its bar the PIR's own minimum in *bars* (the
    Intelligence policy), else *default_bar*; ``None`` when no signal carries a PIR read.
    """
    best: dict[str, Any] | None = None
    for signal in signals:
        evidence = getattr(signal, "evidence", None)
        pirs = evidence.get("pir") if isinstance(evidence, dict) else None
        for pir in pirs if isinstance(pirs, list) else []:
            if not isinstance(pir, Mapping):
                continue
            pir_id, score = str(pir.get("pir_id") or "").strip(), pir.get("score_at_delivery")
            if not pir_id or not isinstance(score, int | float) or isinstance(score, bool):
                continue
            if best is not None and score <= best["score"]:
                continue
            entity = str(getattr(signal, "subject_label", "") or getattr(signal, "subject_ref", "") or "").strip()
            best = {
                "id": pir_id,
                "score": score,
                "bar": int(bars.get(pir_id, default_bar)),
                "entity": entity[:300] or None,
            }
    return best


async def with_opening_pir(db: Any, body: dict[str, Any], case: Any) -> None:
    """#6024: serve ``opening_pir`` on a case read: the PIR match its signals were opened on, named.

    ``{id, name, score, bar, entity}`` (:func:`opening_pir_of`, the name from the stored PIR, ``None``
    when not stored), else ``None``. The case header names the PIR and its score against the bar before
    any scoping verdict. A read path: nothing is written; an unreadable store serves ``None``.
    """
    body["opening_pir"] = None
    case_id = getattr(case, "id", None)
    if case_id is None:
        return

    try:
        query = select(
            CtemSignal.evidence["pir"].label("pir"),
            CtemSignal.subject_label,
            CtemSignal.subject_ref,
            CtemSignal.trigger_path,
        ).where(CtemSignal.case_id == case_id, CtemSignal.trigger_path.in_(_PIR_PATHS))
        rows = list((await db.execute(query)).all())
        signals = [
            SimpleNamespace(evidence={"pir": r.pir}, subject_label=r.subject_label, subject_ref=r.subject_ref)
            for r in rows
            if isinstance(r.pir, list) and r.pir
        ]
    except Exception:
        logger.info("CTEM cases: the opening PIR was not read", exc_info=True)
        return
    if not signals:
        return
    profile = None
    try:
        from app.services.organization import profile as org_context
        from app.services.organization.pirs import overlay_profile

        # #6303: the two fields read here, never the whole profile with its assets.
        fields = ("prioritization_policy", "pir_min_scores")
        profile = await org_context.fields_profile(db, getattr(case, "organization_id", None), fields)
        profile = await overlay_profile(db, profile or org_context.parse_profile({}))
    except Exception:
        logger.info("CTEM cases: the organization profile was not read for the opening PIR", exc_info=True)
    kind = "threat" if any(r.trigger_path == "relevant_threat" for r in rows) else "vulnerability"
    bars = getattr(profile, "pir_min_scores", None) or {}
    found = opening_pir_of(
        signals, bars, trigger_rules.threshold_for(getattr(profile, "prioritization_policy", None), kind)
    )
    if found is None:
        return
    stored = await _stored_pir(db, found["id"])
    body["opening_pir"] = {
        **found,
        "name": (str(getattr(stored, "name", "") or "").strip() or None) if stored else None,
    }


async def with_case_pir(db: Any, body: dict[str, Any], case: Any) -> None:
    """#6024: the PIR facts of every case read path (the API and ``get_ctem_case``): opening, then decisive."""
    await with_opening_pir(db, body, case)
    await with_scoping_pir(db, body)


def _data_context_for(events: Any) -> dict[str, Any] | None:
    """The data context of a post-quantum case (#3879): the newest suggestion and confirmation."""
    return data_loop.view_for(events)


def risk_for(events: list[CtemCaseEvent], view: ViewerView) -> dict[str, Any] | None:
    """The case's risk figures as this viewer may read them (#3068): to a viewer who reads OpenCRQ only."""
    risk = risk_of(events)
    if risk is None:
        return None
    if not view.opencrq:
        return {"restricted": True}
    return {**risk, "restricted": False}


#: An OpenCTI draft page: the package still sits in a draft (#1453, #1480); the same
#: pattern ``threat_package.record_threat_package`` accepts.
_DRAFT_PAGE = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/data/import/draft/[0-9a-fA-F-]{36}(?:/[A-Za-z0-9._-]*)?$"
)


def approved_package(events: list[CtemCaseEvent]) -> str | None:
    """The package reference the case's approved review is bound to (#4177), ``None`` when unbound.

    Read from the newest ``ctem.analyst_review`` gate when :func:`~app.services.ctem.cases.review_gate.review_outcome`
    reads it approved: the package its decision was filed for (an answer) or the
    package it passed for (a pass by the level). A gate written before #4177
    carries none, and ``verify_package`` then keeps its former rule.
    """
    if review_gate.review_outcome(events) != review_gate.REVIEW_APPROVED:
        return None
    newest = review_gate.newest_review_gate(events)
    return (newest.issue or None) if newest is not None else None


def package_review(events: list[CtemCaseEvent]) -> str | None:
    """The review outcome that applies to the case's newest threat package (#1677).

    :func:`~app.services.ctem.cases.review_gate.review_outcome`, except that a refusal or a re-plan answer stops only
    the package recorded before or at that answer: a package with no page or the
    draft page recorded AFTER it is the new package the loop drafted under the
    answer, which waits for its own review, so ``None`` is answered and the page
    rule reads it ``drafted``. A Grouping page recorded after such an answer
    keeps the stopped state: no approval ever covered it (``verify_package``
    refuses it at record time).
    """
    review = review_gate.review_outcome(events)
    if review not in (review_gate.REVIEW_REJECTED, review_gate.REVIEW_REPLAN):
        return review
    gate = review_gate.newest_review_gate(events)
    packages = [row for row in events if row.kind == "threat_package" and row.at is not None]
    newest = max(packages, key=lambda row: row.at) if packages else None
    if gate is None or gate.at is None or newest is None or newest.at is None:
        return review
    if review_gate.aware(newest.at) <= review_gate.aware(gate.at):
        return review
    url = str(newest.evidence or "").strip()
    return None if not url or _DRAFT_PAGE.match(url) else review


#: The package state of a review that stops it, whatever its page says (#1573).
#: A refusal or a re-plan stops only the package recorded before its answer (#1677, :func:`package_review`).
_STOPPED_BY_REVIEW = {
    review_gate.REVIEW_WAITING: "awaiting_review",
    review_gate.REVIEW_REJECTED: "rejected",
    review_gate.REVIEW_REPLAN: "replan",
}


def threat_package_state(package: dict[str, Any], review: str | None = None) -> str:
    """The package's state from its page and the case's review gate (#1480, #1547, #1573).

    ``validated`` only when the page is the live Grouping page AND the review
    approved it (or no review gate was ever written on the case, the cases of
    before the gate). A review that waits reads ``awaiting_review``, a refusal
    ``rejected``, an answer with free text or another option ``replan``: the
    draft was not applied, so the package is not published whatever page was
    recorded. Else a package with no page, or the draft page, reads ``drafted``.
    *review* is :func:`package_review` of the case's events.
    """
    stopped = _STOPPED_BY_REVIEW.get(review or "")
    if stopped:
        return stopped
    url = str(package.get("url") or "").strip()
    return "validated" if url and not _DRAFT_PAGE.match(url) else "drafted"


def threat_package_for(
    events: list[CtemCaseEvent], view: ViewerView, *, sla_due_at: datetime | None = None, now: datetime | None = None
) -> dict[str, Any] | None:
    """The case's threat package as this viewer may read it (CTEM-16-UI, #1115).

    Whether a package was drafted or validated, whether its coverage was
    requested, and when, go to every viewer of the case; the Grouping's name,
    ids and OpenCTI link only to a viewer whose own OpenCTI read is available,
    else ``restricted``. ``coverage_requested`` is true only once the draft is
    validated (#1480): a coverage written in a draft never reached OpenAEV, and
    reads ``coverage_drafted``. ``draft_overdue``: still drafted (or waiting for
    its review) past the case SLA. A refused or re-planned review (#1573) reads
    neither: the package and its coverage stop there, unless a new drafted
    package was recorded after the answer (#1677, :func:`package_review`).
    """
    package = case_facts.threat_package_of(events)
    if package is None:
        return None
    state = threat_package_state(package, package_review(events))
    has_coverage = bool(package["coverage_id"])
    pending = state in ("drafted", "awaiting_review")
    at = now or datetime.now(UTC)
    status = {
        "state": state,
        "coverage_requested": has_coverage and state == "validated",
        "coverage_drafted": has_coverage and pending,
        "draft_overdue": pending and sla_due_at is not None and review_gate.aware(sla_due_at) < at,
    }
    if not view.opencti:
        return {"restricted": True, **status, "at": package["at"]}
    return {**package, **status, "restricted": False}


def _served_history(events: list[CtemCaseEvent], page: int | None = None) -> list[CtemCaseEvent]:
    """The history rows a case read serves: the records only rules read left out, then the newest *page* (#2429)."""
    rows = [e for e in events if e.kind not in (VERSIONS_KIND, case_link.COVERED_KIND, accepted_presence.KIND)]
    return rows if page is None else rows[:page]


def _rank(row: CtemCaseIssue, view: ViewerView) -> tuple:
    issue = view.issues.get(_member_id(row))
    if issue is None:
        return (1, not row.open, 0.0, 0.0)
    return (0, not row.open, -(issue.cvss or 0.0), -(issue.epss or 0.0))


def hydrate(
    case: CtemCase,
    rows: list[CtemCaseIssue],
    events: list[CtemCaseEvent],
    view: ViewerView,
    *,
    history_page: int | None = None,
) -> dict[str, Any] | None:
    """One case for this viewer, ``None`` when they see none of its issues.

    A member they cannot see is ``{"restricted": true}`` and nothing else: no
    id, source, name, score, asset or link. *events* is the case's whole history,
    newest first: the treatment plan, the threat package and its review state are
    derived from all of it, and only the served ``history`` is cut to the newest
    *history_page* entries (#2429), so a package older than the page still reads.
    """
    head = summary(case, rows, view)
    if head is None:
        return None
    # #6705: the machine an open evidence request asks the version of, from the whole history.
    version_missing.with_requests([head], {case.id: events})
    visible = [r for r in sorted(rows, key=lambda r: _rank(r, view)) if view.sees(_member_id(r))]
    restricted = len(rows) - len(visible)
    issues = [
        _closed_case_member(
            _visible_issue(r, view.issues.get(_member_id(r)), view.signal_details.get(_member_id(r))), case.state
        )
        for r in visible
    ] + [{"restricted": True} for _ in range(restricted)]
    return {
        **head,
        # Where it stands, as the list rows read it (#4362): the case page's why line names the gate it waits on.
        **case_position(events, view, case.owner_user_id, state=case.state),
        # Why the case has its owner and the other asset group owners who contribute (#2560).
        **ctem_case_owner.owner_details(events),
        "keys": list(case.keys or []),
        # #5606: the CVEs the duplicate sweep re-keyed the case on, which its rows may not carry.
        "recorded_cves": _recorded_cves(events),
        # #7345: the fixed version a person recorded, the ones the sources name beside it, and whether one can be recorded.
        "fixed_version_entry": person_fix.view(case, events, [i for i in issues if i.get("open")]),
        "issues": issues,
        # The issues' assets, then the hosts a validation ran on, each with its provenance (#2395),
        # then the hosts the case's pending evidence requests ask about (#6306), and how many more past the cap (#7276).
        "assets": case_assets.merged_assets(
            issues,
            [
                *case_assets.proven_assets(case.validations, case.remediation_kind),
                *case_assets.attached_assets(case.validations),
            ],
            case_assets.decision_hosts(events),
        ),
        **({"more_assets_asked": more} if (more := case_assets.more_decision_hosts(events)) else {}),
        # #2890: the hosts its visible signals' evidence named that the inventory lacks, each once.
        "assets_not_in_inventory": case_assets.not_in_inventory(issues),
        # ...and how many more past the caps, so the list's total stays true (#2890).
        "more_assets_not_in_inventory": case_assets.more_not_in_inventory(issues),
        # #6430: the parts of the open evidence requests' assets not read as hosts, until rewritten.
        **({"evidence_assets_not_read": not_read} if (not_read := case_assets.decision_parts_not_read(events)) else {}),
        # The running-versions record (#1694) is served by the case read's ``running_versions.history``.
        "history": validation_steps.shown_events(
            [_event(e, view) for e in _served_history(events, history_page)], case.validations, events, view
        ),
        # #7475: each check with its step, and the decision a newer check contradicts.
        "validations": validation_steps.served_checks(case.validations, events, view),
        "validation_contradiction": validation_steps.contradiction(case.validations, events),
        "exploitation": exploitation_for(case, view),
        "attack_path": attack_path_for(case, view),
        "treatment_plan": treatment_plan_for(events, view),
        # Expected loss before, planned, after and avoided, in the currency read (#3068).
        "risk": risk_for(events, view),
        # The data behind the case's asset groups and the owner's confirmation (#3879).
        "data_context": _data_context_for(events),
        "threat_package": threat_package_for(events, view, sla_due_at=case.sla_due_at),
        # The header's scoping verdict and relevance, read from the newest scoping note (#5128).
        "scoping": scoping_of(events),
        # What the agent read for that verdict, the Exposure tile's panel (#5355).
        "exposure_read": case_facts.exposure_read_of(events),
        "scenario": case_scenario.scenario_for(events, view, case.validations),
        # #6303: why the inventory's primary asset links could not be read for this view (None: read), so
        # the case page says its primary assets are unknown instead of showing none.
        "primary_assets_unread": view.primary_assets_unread,
    }


def exploitation_for(case: CtemCase, view: ViewerView) -> list[dict[str, Any]]:
    """The case's exploitation reading as this viewer may read it (#936).

    Techniques, exposure class and reading are served to every viewer of the
    case; the OpenCRQ asset name and scenario id only to a viewer whose own
    OpenCRQ read is available, else the asset is ``Restricted`` and the
    scenario absent.
    """
    out: list[dict[str, Any]] = []
    for entry in getattr(case, "exploitation", None) or []:
        if not isinstance(entry, dict):
            continue
        out.append(
            {
                "asset": entry.get("asset") if view.opencrq else RESTRICTED,
                "risk_scenario_id": entry.get("risk_scenario_id") if view.opencrq else None,
                "exposure": entry.get("exposure") or "unknown",
                "techniques": list(entry.get("techniques") or []),
                "reading": entry.get("reading") or "",
                "at": entry.get("at"),
            }
        )
    return out


def attack_path_for(case: CtemCase, view: ViewerView) -> dict[str, Any] | None:
    """The case's attack-path reach as this viewer may read it (#1289); ``None`` before the first read.

    The shape (hops nearest first with proven or inferred, depths, criticality,
    exposure, counts) is served to every viewer of the case; the OpenCRQ asset
    names and the simulation (name, page, date) only to a viewer whose own
    OpenCRQ read is available, else each name is ``Restricted``. The raw
    simulation id is never served: it is kept for the trace (#1296, B2).
    """
    stored = getattr(case, "attack_path", None) or {}
    if not isinstance(stored, dict) or not isinstance(stored.get("origin"), dict):
        return None

    def name(value: object) -> str:
        return str(value or "") if view.opencrq else RESTRICTED

    origin = stored["origin"]
    return {
        "origin": {"asset": name(origin.get("asset")), "exposure": origin.get("exposure") or "unknown"},
        "hops": [
            {
                "from": name(h.get("from")),
                "to": name(h.get("to")),
                "nature": "proven" if h.get("nature") == "proven" else "inferred",
                "simulation_name": h.get("simulation_name") if view.opencrq else None,
                "simulation_url": h.get("simulation_url") if view.opencrq else None,
                "seen_at": h.get("seen_at"),
            }
            for h in stored.get("hops") or []
            if isinstance(h, dict)
        ],
        "reached": [
            {"asset": name(a.get("asset")), "depth": a.get("depth"), "criticality": a.get("criticality")}
            for a in stored.get("reached") or []
            if isinstance(a, dict)
        ],
        "primary": [name(p) for p in stored.get("primary") or []],
        "at": stored.get("at"),
    }


_PRIORITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def list_sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """The case list order: priority, then, within a priority, a priced post-quantum case by its
    OpenCRQ expected loss, highest first (#3879; unpriced cases after), then open issues, then id."""
    loss = row.get("risk_expected_loss") if row.get("remediation_kind") == "migrate_cryptography" else None
    return (
        _PRIORITY_RANK.get(row["priority"], 9),
        0 if loss is not None else 1,
        -(loss or 0.0),
        -row["open_issue_count"],
        row["id"],
    )


def _state_since(row: dict[str, Any]) -> datetime | None:
    """When the case of a list row entered its state, ``None`` when the case has no date."""
    value = row["state_since"]
    return review_gate.aware(datetime.fromisoformat(value)) if value else None


def list_for_viewer(
    cases: list[tuple[CtemCase, list[CtemCaseIssue]]],
    view: ViewerView,
    *,
    state: str | None = None,
    owner_user_id: str | None = None,
    priority: str | None = None,
    asset: str | None = None,
    primary_asset: str | None = None,
    signal_type: Iterable[str] | None = None,
    limit: int = 50,
    offset: int = 0,
    owner_group_ids: Iterable[str] = (),
    assets: Iterable[tuple[str, str]] | None = None,
    open_only: bool = False,
    owner_group_id: str | None = None,
    resolution_kind: str | None = None,
    remediation_kind: str | None = None,
    state_since_from: datetime | None = None,
    undated: list[str] | None = None,
    latest_state_first: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One page of the cases this viewer sees and their counts by state.

    A case with no issue visible to the viewer is in neither: a count is data.
    *asset* keeps the cases one of whose issues the viewer sees names that asset
    (case-insensitive), the counts included: the cases on every asset of that name.
    *primary_asset* keeps the cases one of whose visible issues reaches that
    primary asset (#1980 S2): the primary asset page's cases.
    *signal_type* keeps the cases one of whose visible signals has one of those
    trigger paths, ``none`` the cases with no visible signal (#2556); like *state*,
    it narrows the page, not the counts by state. *owner_user_id* also keeps the
    cases a team owns when *owner_group_ids* (that person's groups) holds the team (#2577).
    *owner_group_id* keeps the cases that team owns (#5271).
    A demo case (#3475) is on the page when the caller listed it, never in the counts.
    *assets*, the ``(id, name)`` of inventory assets, keeps the cases one of whose visible issues is about one of
    them (:func:`about_assets`): the cases of one asset (#6688) or of an asset group (#5204), each case once, the
    counts included. Both also keep a case the viewer sees when one of its checks names the asset (#7472,
    :func:`check_on_assets`): its row carries ``listed_by_check``, which says so with the result of that check, and
    no device count moves. *open_only* keeps every case not resolved; like
    *state* it narrows the page, not the counts.
    *resolution_kind*, *remediation_kind* and *state_since_from* (the cases in their state since that time or
    later, #6996) narrow the page, not the counts, too. A case with no state date cannot be placed in time: the
    date filter leaves it out and adds its id to *undated*, when given, once every other filter kept it.
    *latest_state_first* sorts by the most recent state change, the undated cases last.
    """
    teams = {str(g) for g in owner_group_ids}
    by_check: dict[str, dict[str, Any]] = {}

    def on_asset(case: CtemCase, members: list[CtemCaseIssue], *, by_issue: bool, **wanted: Any) -> bool:
        if by_issue:
            return True
        check = check_on_assets(case, members, view, **wanted)
        if check is not None:
            by_check[str(case.id)] = check
        return check is not None

    if asset and asset.strip():
        name = {asset_key(asset)}
        cases = [
            (c, members)
            for c, members in cases
            if on_asset(c, members, by_issue=names_asset(members, view, asset), names=name)
        ]
    if assets is not None:
        wanted = dict(assets)
        named = {asset_key(n) for n in wanted.values()} - {""}
        # A check asked with an id the inventory did not hold keeps that id as a name.
        checked = named | {asset_key(i) for i in wanted}
        cases = [
            (c, members)
            for c, members in cases
            if on_asset(
                c, members, by_issue=about_assets(members, view, wanted.keys(), named), names=checked, ids=wanted.keys()
            )
        ]
    if primary_asset and primary_asset.strip():
        cases = [(c, members) for c, members in cases if reaches_primary_asset(members, view, primary_asset)]
    rows = [s for s in (summary(c, members, view) for c, members in cases) if s is not None]
    for row in rows:
        if row["id"] in by_check:
            row["listed_by_check"] = by_check[row["id"]]
    counts: dict[str, int] = {}
    for row in rows:
        # A demo copy (#3475) is listed under the filter but stays in no count.
        if row.get("demo"):
            continue
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    if state:
        rows = [r for r in rows if r["state"] == state]
    if open_only:
        # The asset page's "Open cases" set: every case not resolved (a mitigated or accepted one stays watched).
        rows = [r for r in rows if r["state"] != "resolved"]
    if owner_user_id:
        rows = [r for r in rows if r["owner_user_id"] == owner_user_id or r.get("owner_group_id") in teams]
    if owner_group_id:
        rows = [r for r in rows if r.get("owner_group_id") == owner_group_id]
    if priority:
        rows = [r for r in rows if r["priority"] == priority]
    if signal_type:
        rows = [r for r in rows if matches_signal_types(r, signal_type)]
    if resolution_kind:
        rows = [r for r in rows if r["resolution_kind"] == resolution_kind]
    if remediation_kind:
        rows = [r for r in rows if r["remediation_kind"] == remediation_kind]
    if state_since_from is not None:
        if undated is not None:
            undated.extend(r["id"] for r in rows if _state_since(r) is None)
        rows = [r for r in rows if (since := _state_since(r)) is not None and since >= state_since_from]
    rows.sort(key=list_sort_key)
    if latest_state_first:
        # Stable: the cases of one time keep the default order.
        rows.sort(key=lambda r: _state_since(r) or datetime.min.replace(tzinfo=UTC), reverse=True)
    start = max(0, offset)
    return rows[start : start + max(1, limit)], counts


def unseen_cases(cases: list[tuple[CtemCase, list[CtemCaseIssue]]], view: ViewerView) -> dict[str, dict[str, int]]:
    """The cases this viewer sees none of, by state, split into ``hidden`` and ``unjudged`` (#2113).

    ``hidden``: every member was judged by the view and none is the viewer's to see (refused).
    ``unjudged``: a member the view did not judge (its product did not answer, a read hit its cap,
    or the case opened after the view was built): not counted as hidden, never silently dropped.
    For each state, the cases of the store = the list's count + hidden + unjudged.
    """
    out: dict[str, dict[str, int]] = {"hidden": {}, "unjudged": {}}
    for case, members in cases:
        if visible_members(members, view):
            continue
        kind = "unjudged" if any(not view.judges(_member_id(r)) for r in members) else "hidden"
        out[kind][case.state] = out[kind].get(case.state, 0) + 1
    return out


def _open_total(by_state: dict[str, int]) -> int:
    from app.models.ctem_case import OPEN_STATES

    return sum(n for state, n in by_state.items() if state in OPEN_STATES)


async def drop_gone(
    db: Any, cases: list[tuple[CtemCase, list[CtemCaseIssue]]], view: ViewerView
) -> list[tuple[CtemCase, list[CtemCaseIssue]]]:
    """*cases* without the ones deleted after they were read (#2113), read again by id.

    A list reads the cases, then the viewer's view (its signal members in later statements).
    A delete committed in between (a bulk delete releases the case's signals in its own
    transaction) leaves a case read first with no visible member: it would count as hidden.
    Only those candidates are re-read; an unreadable store keeps the list as read.
    """
    candidates = [case.id for case, members in cases if not visible_members(members, view)]
    if not candidates:
        return cases
    try:
        rows = await db.execute(select(CtemCase.id).where(CtemCase.id.in_(candidates)))
        present = set(rows.scalars())
    except Exception:
        logger.info("CTEM cases: deleted-case re-check unreadable", exc_info=True)
        return cases
    gone = set(candidates) - present
    return [(case, members) for case, members in cases if case.id not in gone] if gone else cases


def list_visibility(cases: list[tuple[CtemCase, list[CtemCaseIssue]]], view: ViewerView) -> dict[str, Any]:
    """What a list answer says beside its counts (#2113), so its length is never read as the org total.

    ``hidden_cases``: the open cases this viewer is refused (a count only, never named);
    ``unjudged_cases``: the open cases the view could not judge now (neither listed nor hidden);
    both by state, ``counts_partial`` when some are unjudged, and the view's condition.
    """
    unseen = unseen_cases(cases, view)
    return {
        "hidden_cases": _open_total(unseen["hidden"]),
        "unjudged_cases": _open_total(unseen["unjudged"]),
        "hidden_by_state": unseen["hidden"],
        "unjudged_by_state": unseen["unjudged"],
        "counts_partial": bool(unseen["unjudged"]),
        "view": view.condition(),
    }


def names_asset(rows: list[CtemCaseIssue], view: ViewerView, asset: str) -> bool:
    """Whether an issue of the case this viewer sees names *asset* (case-insensitive, spaces folded).

    A name says no more than itself: it answers for every device that has it, whatever the case adds to tell
    two of them apart (#6688).
    """
    wanted = asset_key(asset)
    for row in visible_members(rows, view):
        issue = view.issues.get(_member_id(row))
        if issue is None:
            continue
        held = dict(issue.asset_ids)
        if any(
            wanted in (asset_key(n), asset_key(case_signal_devices.plain_name(n, held.get(n, ""))))
            for n in issue.assets
        ):
            return True
    return False


def about_assets(rows: list[CtemCaseIssue], view: ViewerView, ids: Collection[str], names: Collection[str]) -> bool:
    """Whether an issue of the case this viewer sees is about one of the inventory assets *ids* (#5204, #6688).

    An asset the issue holds by id is compared by id alone, so a device never lists the case of another one of its
    name. One it only names is compared with *names*, the folded names of those assets.
    """
    for row in visible_members(rows, view):
        issue = view.issues.get(_member_id(row))
        if issue is None:
            continue
        held = dict(issue.asset_ids)
        if any(held[n] in ids if n in held else asset_key(n) in names for n in issue.assets):
            return True
    return False


def check_on_assets(
    case: CtemCase,
    rows: list[CtemCaseIssue],
    view: ViewerView,
    *,
    names: Collection[str],
    ids: Collection[str] | None = None,
) -> dict[str, Any] | None:
    """What the checks of a case the viewer sees say of the assets asked for, ``None`` when none names one (#7472).

    ``case_check_evidence.reading_on`` reads them. A case the viewer sees no issue of answers nothing.
    """
    if not case.validations or not visible_members(rows, view):
        return None
    return case_check_evidence.reading_on(case.validations, kind=case.remediation_kind, names=names, ids=ids)


def reaches_primary_asset(rows: list[CtemCaseIssue], view: ViewerView, primary_asset: str) -> bool:
    """Whether an issue of the case this viewer sees reaches *primary_asset* (case-insensitive, spaces folded)."""
    wanted = " ".join(primary_asset.split()).casefold()
    for row in visible_members(rows, view):
        issue = view.issues.get(_member_id(row))
        if issue is not None and any(" ".join(p.split()).casefold() == wanted for p in issue.primary_assets):
            return True
    return False


async def acts_on_case(db: Any, user: Any, rows: list[CtemCaseIssue], vertical: str) -> bool:
    """Whether *user_id* may change a case they see (#1748, #2441).

    An administrator or a CTEM decide right only: a view right is strictly
    read only (Sam, 24 Nov 2026) and no right is no CTEM at all (#2441).
    *rows* and *vertical* are kept for the callers' symmetry with the read.
    """
    return await ctem_access.may_decide(db, user)


def owner_sees(rows: list[CtemCaseIssue], owner_view: ViewerView) -> bool:
    """Whether the would-be owner sees at least one issue of the case in the source products."""
    return bool(visible_members(rows, owner_view))


async def user_sees_case(
    db: Any, user_id: Any, case_id: Any, vertical: Any = None, *, for_update: bool = False
) -> bool:
    """Whether *user_id* may open case *case_id*: the API's rule (a 404 otherwise), from their own view.

    The platform events of a case reach only such users (#933). *vertical* is
    ignored: the case's own vertical decides the view read. Any unknown or
    unreadable input answers ``False``. *for_update* locks the case row until the
    caller's transaction ends (``cases_store.get_case``), for a write that follows the answer.
    """
    import uuid

    from app.services.organizations import get_primary

    try:
        case_uuid = uuid.UUID(str(case_id))
        uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return False

    # No CTEM without a right (#2441), re-read at delivery time.
    if await ctem_access.level(db, str(user_id)) is None:
        return False
    primary = await get_primary(db)
    if primary is None:
        return False
    found = await store.get_case(db, case_uuid, organization_id=primary.id, for_update=for_update)
    if found is None:
        return False
    case, rows, _events = found
    if getattr(case, "demo", False):
        # A demo copy (#3475), live (#3528) or not, is read by administrators alone: its events too.
        role = (await db.execute(select(User.role).where(User.id == uuid.UUID(str(user_id))))).scalar_one_or_none()
        if role != "admin":
            return False
    # One case's members (#2092): an older view or that case's own read, never a whole
    # view build per event while a drain bumps the generation.
    members = [_member_id(r) for r in rows]
    return bool(visible_members(rows, await viewer_view(db, str(user_id), case.vertical, members=members)))


async def read_view(db: AsyncSession, user_id: str, vertical: str) -> Any:
    """One viewer's view of the shared cases (``cases_view.ViewerView``) from their own read."""
    from app.services.organizations import get_primary

    vertical = normalize_vertical(vertical)
    phases: dict[str, float] = {}
    started = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal started
        now = time.perf_counter()
        phases[name] = (now - started) * 1000
        started = now

    primary = await get_primary(db)
    members = await store.member_ids(db, organization_id=primary.id, vertical=vertical) if primary else []
    lap("members")
    # The primary asset index needs no product answer (#4152): read in a session of its own while the
    # products answer, it was 1.0 to 2.7 s after them on ctem.one (1,673 members).
    reach = (
        asyncio.create_task(ctem_cases_source._primary_asset_reach_apart(primary.id)) if primary is not None else None
    )
    # The signal members need no product answer either (#4152): read beside them in a session of their
    # own, they were 0.6 to 2.9 s after them on ctem.one (1,934 members), their OpenCTI lookup included.
    signals = (
        asyncio.create_task(ctem_cases_source._signal_members_apart(primary.id, user_id))
        if primary is not None
        else None
    )
    # The inventory's identifier index needs no product answer either (#4152): the asset identity fold
    # read it after the signals, 1.9 to 3.0 s on ctem.one (1,935 members). Only a case whose members
    # pass the lookup cap reads it: the fold of a smaller one looks its names up as asked (it reads the
    # index itself in the rare case its names still pass the cap).
    identities = (
        asyncio.create_task(identifier_index.identifier_index_apart(primary.id))
        if primary is not None and len(members) > ctem_cases_source._asset_lookup_cap()
        else None
    )
    try:
        read = await ctem_cases_source.read_open_issues(db, user_id, vertical, members=members)
    except BaseException:
        await ctem_cases_source._cancel_side_reads(reach, signals, identities)
        raise
    lap("products")
    view = ViewerView(
        missing=list(read.missing), reasons=dict(read.reasons), absent=list(read.absent), complete=read.complete
    )
    # The members this read judged (#2113): a case opened after it is unjudged, never hidden.
    view.judged, view.built_at = set(members), datetime.now(UTC)
    view.opencrq = await ctem_cases_source._reads_opencrq(db, user_id)
    view.opencti = await ctem_cases_source._reads_opencti(db, user_id)
    view.openaev = await ctem_cases_source._reads_openaev(db, user_id)
    lap("access")
    closed, opened = [*read.closed, *read.looked_up], list(read.issues)
    if primary is not None:
        # #2563: a product member reaches the primary assets its software or its assets reach.
        try:
            reached = await ctem_cases_source._reach_primary_assets(db, primary.id, [*closed, *opened], reach=reach)
        except BaseException:
            await ctem_cases_source._cancel_side_reads(signals, identities)
            raise
        closed, opened = reached[: len(closed)], reached[len(closed) :]
        view.primary_assets_unread = ctem_cases_source._reach_unread(reach)
    lap("primary assets")
    for issue in closed:
        view.issues[issue.member_id] = issue
    for issue in opened:
        view.issues[issue.member_id] = issue
        view.open_ids.add(issue.member_id)
    if signals is not None:
        try:
            found = await signals
        except BaseException:
            await ctem_cases_source._cancel_side_reads(identities)
            raise
        for issue in found:
            view.issues[issue.member_id] = issue
            view.open_ids.add(issue.member_id)
    lap("signals")
    if primary is not None:
        # #4295: one row per inventory asset, the record name and the hostname of one host folded together.
        index = await identities if identities is not None else None
        await ctem_cases_source.fold_asset_identities(db, primary.id, view.issues, index=index, vertical=vertical)
    lap("asset identities")
    # Where a slow view build spends its time (#2232): the product reads alone were 5-7 s of 60-616 s.
    logger.info(
        "CTEM cases: view read of %s: %s (%d members)",
        user_id,
        ", ".join(f"{name} {ms:.0f} ms" for name, ms in phases.items()),
        len(members),
    )
    return view


async def read_case_view(db: AsyncSession, user_id: str, vertical: str, members: list[str]) -> Any:
    """One viewer's view of ONE case's *members* (``source:external_id``), from their own read (#1986).

    The case read's path when no view of the viewer is cached: the same
    credentials and the same rules as :func:`read_view`, scoped to the case.
    OpenCTI reads the stack's ``has`` relations to the case's vulnerabilities
    only; what is not open is looked up by id (closed); OpenAEV findings are
    looked up by id, bounded. A member the viewer cannot read stays out of the
    view (Restricted), a product that fails is ``missing``. The view is never
    cached: it judges only these members.

    #6303: the signal members are read beside the products and the access checks, in a session of
    their own as :func:`read_view` reads them, and each step is a phase of the request's timings.
    """
    vertical = normalize_vertical(vertical)
    out = ctem_cases_source.SourceRead()
    wanted: dict[str, list[str]] = {}
    for member_id in members:
        member_source, _, external_id = member_id.partition(":")
        if external_id:
            wanted.setdefault(member_source, []).append(external_id)
    view = ViewerView()
    signals = (
        asyncio.create_task(_case_signals_apart(user_id, wanted["signal"]), name="ctem-case-signals")
        if wanted.get("signal")
        else None
    )
    access = asyncio.create_task(_access_apart(user_id), name="ctem-case-access")
    try:
        if vertical == VERTICAL_CYBER and (wanted.get("opencti") or wanted.get("openaev")):
            async with timed("source-products"):
                await ctem_cases_source._read_case_members(db, user_id, out, wanted)
        view.missing, view.reasons, view.complete = list(out.missing), dict(out.reasons), out.complete
        view.absent = list(out.absent)
        view.judged, view.built_at = set(members), datetime.now(UTC)
        closed, opened = [*out.closed, *out.looked_up], list(out.issues)
        # #2563: the same primary assets as the list row the viewer's view gives this case.
        # #6303: from the worker's shared index (the list's, kept warm), never a read of every link on the
        # request; an index that could not be read is named on the view, so the case page says so.
        reach = asyncio.create_task(ctem_cases_source._case_primary_asset_reach(db))
        reached = await ctem_cases_source._reach_primary_assets(db, None, [*closed, *opened], reach=reach)
        closed, opened = reached[: len(closed)], reached[len(closed) :]
        view.primary_assets_unread = ctem_cases_source._reach_unread(reach)
        found = await signals if signals is not None else []
        for issue in closed:
            view.issues[issue.member_id] = issue
        for issue in [*opened, *found]:
            view.issues[issue.member_id] = issue
            view.open_ids.add(issue.member_id)
        # #4295: one row per inventory asset, as the whole view folds them (the organization read inside the fold).
        async with timed("source-fold"):
            await ctem_cases_source.fold_asset_identities(db, None, view.issues, held=True)
        view.opencrq, view.opencti, view.openaev = await access
    except BaseException:
        await ctem_cases_source._cancel_side_reads(signals, access)
        raise
    return view


async def _access_apart(user_id: str) -> tuple[bool, bool, bool]:
    """Whether the viewer reads OpenCRQ, OpenCTI and OpenAEV, in a session of its own (#6303): nothing else of
    the case view needs the answer, so its nine statements no longer run before or after the other reads."""
    async with timed("source-access"), own_session.open_session() as own:
        # One session: the credential checks run one after the other, never concurrently.
        return (
            await ctem_cases_source._reads_opencrq(own, user_id),
            await ctem_cases_source._reads_opencti(own, user_id),
            await ctem_cases_source._reads_openaev(own, user_id),
        )


async def _case_signals_apart(user_id: str, ids: list[str]) -> list[SourceIssue]:
    """The signal members *ids* of one case *user_id* may read, in a session of its own (#6303), not folded:
    the case view folds its members together. An error fails the view, as the read on the request did."""
    from app.services.organizations import get_primary

    async with timed("source-signals"), own_session.open_session() as own:
        primary = await get_primary(own)
        if primary is None:
            return []
        return await ctem_cases_source._signal_members(own, organization_id=primary.id, user_id=user_id, ids=ids)
