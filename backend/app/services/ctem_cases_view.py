# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases as one viewer sees them: the source products are the only judge (#11613).

Cases are shared by the organization and store no source content
(``models/ctem_case.py``). What a viewer sees is decided here, at read time,
from the viewer's OWN read of OpenCTI and OpenAEV (their own JWT, the same
reads recompute makes, ``ctem_cases_source.read_view``). XTM One mirrors no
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
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from app.models.ctem_case import CLOSED_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.user import User
from app.services import ctem_case_audit as audit
from app.services import ctem_cases as rules
from app.services import ctem_version_match as version_match
from app.services.ctem_detection_platform import detection_platform, platform_name

logger = logging.getLogger(__name__)


def _recorded_cves(events: list[Any]) -> dict[str, list[str]]:
    """The CVEs the duplicate sweep recorded on a case it re-keyed (#5606)."""
    from app.services import ctem_case_loop as loop

    return loop.recorded_cves(events)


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
#: At most one generation bump per vertical in this window, across pods (#2555): a burst of case
#: events (93 cases opened in 14 minutes on ctem.one) bumped once per case and made every viewer
#: rebuild a full view (8 to 56 s) per event until the database pool ran out. A change inside the
#: window marks the vertical pending and a trailing bump retires the views at the window's end.
VIEW_BUMP_INTERVAL_SECONDS = 30.0
#: The reasons a product gives about one identity (``ctem_cases_source.IDENTITY_REASONS``): the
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

    issues: dict[str, rules.SourceIssue] = field(default_factory=dict)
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
                "issues": [_issue_json(i) for i in self.issues.values()],
                "open_ids": sorted(self.open_ids),
                "unavailable": sorted(self.unavailable),
                "missing": self.missing,
                "reasons": self.reasons,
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
        issues = [_issue_from_json(i) for i in data.get("issues") or []]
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
            complete=bool(data.get("complete", True)),
            no_access=bool(data.get("no_access", False)),
            opencrq=bool(data.get("opencrq", False)),
            opencti=bool(data.get("opencti", False)),
            openaev=bool(data.get("openaev", False)),
            judged=set(judged) if isinstance(judged, list) else None,
            built_at=datetime.fromisoformat(built) if isinstance(built, str) and built else None,
            primary_assets_unread=str(data["primary_assets_unread"]) if data.get("primary_assets_unread") else None,
        )


def _issue_json(issue: rules.SourceIssue) -> dict[str, Any]:
    out = asdict(issue)
    out["assets"] = list(issue.assets)
    out["primary_assets"] = list(issue.primary_assets)
    out["inferred_primary_assets"] = list(issue.inferred_primary_assets)
    out["scope_kinds"] = list(issue.scope_kinds)
    out["assets_not_in_inventory"] = list(issue.assets_not_in_inventory)
    out["asset_aliases"] = [[name, list(aliases)] for name, aliases in issue.asset_aliases]
    out["first_seen_at"] = issue.first_seen_at.isoformat() if issue.first_seen_at else None
    return out


def _issue_from_json(data: dict[str, Any]) -> rules.SourceIssue:
    data = dict(data)
    data["assets"] = tuple(data.get("assets") or ())
    data["primary_assets"] = tuple(data.get("primary_assets") or ())
    data["inferred_primary_assets"] = tuple(data.get("inferred_primary_assets") or ())
    data["scope_kinds"] = tuple(data.get("scope_kinds") or ())
    data["assets_not_in_inventory"] = tuple(data.get("assets_not_in_inventory") or ())
    data["assets_not_in_inventory_more"] = int(data.get("assets_not_in_inventory_more") or 0)
    # #4295: a view cached before it carries no aliases.
    data["asset_aliases"] = tuple(
        (str(pair[0]), tuple(str(a) for a in pair[1] or ()))
        for pair in data.get("asset_aliases") or ()
        if isinstance(pair, list | tuple) and len(pair) == 2
    )
    seen = data.get("first_seen_at")
    data["first_seen_at"] = datetime.fromisoformat(seen) if seen else None
    # Typed facts (#2038); a view cached before it holds (version, outcome) pairs, read the same way.
    data["version_outcomes"] = rules.version_facts(data.get("version_outcomes"))
    data["kev_cves"] = tuple(data.get("kev_cves") or ())
    data["unknown_cves"] = tuple(data.get("unknown_cves") or ())
    # #4152: the ``(platform, version)`` pairs come back as JSON lists: typed as read.
    data["fixed_versions"] = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in data.get("fixed_versions") or ()
        if isinstance(pair, list | tuple) and len(pair) == 2
    )
    return rules.SourceIssue(**data)


def _view_key(user_id: str, vertical: str, generation: str = "0") -> str:
    return f"ctem:cases:view:{user_id}:{vertical}:{generation}"


def _generation_key(vertical: str) -> str:
    return f"ctem:cases:view-generation:{vertical}"


async def _generation(client: Any, vertical: str) -> str:
    """The current generation of every cached view of *vertical* (``0`` before the first bump)."""
    try:
        raw = await client.get(_generation_key(vertical))
    except Exception:
        logger.info("CTEM cases: view generation unreadable for %s", vertical, exc_info=True)
        return "0"
    if isinstance(raw, bytes):
        raw = raw.decode()
    return str(raw) if raw else "0"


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


async def _redis() -> Any | None:
    try:
        from app.core.redis import redis_client

        return await redis_client()
    except Exception:  # no Redis: every read goes to the source
        return None


SIGNAL_SOURCE = "signal"


async def signal_members(db: Any, user_id: str, *, only: list[uuid.UUID] | None = None) -> set[str]:
    """The ``signal:<id>`` members *user_id* may read: every case-bound signal for an
    administrator or a CTEM view or decide right (``services/ctem_access.py``), else none
    (#2441: no CTEM without a right, the rule of ``GET /ctem-signals``).

    A case opened from a signal with no product issue (a path without a CVE) is
    then visible to whoever sees the signal that opened it, never to nobody.

    With *only* (the signal ids of the one case a read renders, #3164), only those are read:
    the same rule, never every case-bound signal of the organization for one case.
    """
    from app.services import ctem_access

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
_timings: ContextVar[dict[str, float] | None] = ContextVar("ctem_cases_timings", default=None)


def start_timing() -> dict[str, float]:
    """Start timing the phases of this request; the dict fills as :func:`timed` phases end."""
    phases: dict[str, float] = {}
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
    start = time.perf_counter()
    try:
        yield
    finally:
        phases = _timings.get()
        if phases is not None:
            phases[phase] = phases.get(phase, 0.0) + (time.perf_counter() - start) * 1000


def mark(phase: str, value: str) -> None:
    """Record a fact of the request (``cache=hit``) beside its timings, as a zero-length phase."""
    phases = _timings.get()
    if phases is not None:
        phases[f"{phase}-{value}"] = 0.0


def server_timing(phases: dict[str, float]) -> str:
    """The ``Server-Timing`` header of *phases* (``name;dur=12.3``), in the order they ended."""
    return ", ".join(f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)};dur={ms:.1f}" for name, ms in phases.items())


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

    The source read is ``ctem_cases_source.read_view``; it is given the member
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
    from app.services.ctem_ticketing import refresh_sync_lap

    await refresh_sync_lap()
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
        if only is not None or not signals:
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
    from app.services import ctem_cases_source as source

    async with timed("signal-facts"):
        fresh = await source.signal_member_issues(db, user_id, [m[len(prefix) :] for m in missing])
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
    from app.services.ctem_signals import module_entity_id

    external_id = (signal.source_external_id or "").strip() or None
    provider = (signal.source_provider or "").lower()
    if provider == "opencti":
        # A composite dedupe key (path 11: <OpenCTI id>:<organization id>) pivots to the OpenCTI id alone.
        return module_entity_id(provider, external_id, evidence)
    if provider == "openaev" and evidence.get("source_issue"):
        return external_id
    return None


def signal_detail(signal: Any) -> dict[str, Any]:
    """What a signal member is, as a case row names it (#1936): never its id as a label."""
    from app.services.ctem_signals import finding_ref_id, provider_name, signal_path_label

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
        "trigger_path_label": signal_path_label(signal.trigger_path, signal.lens) or None,
        "lens": signal.lens,
        "source_provider": signal.source_provider,
        "source_name": provider_name(signal.source_provider),
        "source_external_id": _pivot_id(signal, evidence),
        "source_link": link,
        "subject_kind": signal.subject_kind,
        # #4418: an OpenAEV finding id is never shown as an affected asset.
        "assets": (
            [signal.subject_ref]
            if signal.subject_kind == "asset" and signal.subject_ref and not finding_ref_id(signal.subject_ref)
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

#: The ``CtemSignal.evidence`` keys :func:`signal_detail` reads (the pivot link and the module id).
_DETAIL_EVIDENCE_KEYS = ("link", "platform_url", "source_issue", "opencti_id")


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
    from app.services.ctem_source_signals import SOURCE_PATHS

    issue = CtemSignal.evidence["source_issue"].as_string()
    wanted = sorted(seen)
    out: set[str] = set()
    try:
        for start in range(0, len(wanted), _SEEN_CHUNK):
            query = select(CtemSignal.id).where(
                CtemSignal.case_id.is_not(None),
                CtemSignal.source_provider.in_(tuple(SOURCE_PATHS)),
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


def _copy_view(view: ViewerView) -> ViewerView:
    """A copy whose collections a caller may change without touching the memo (the issues are immutable)."""
    return replace(
        view,
        issues=dict(view.issues),
        open_ids=set(view.open_ids),
        unavailable=set(view.unavailable),
        missing=list(view.missing),
        reasons=dict(view.reasons),
        judged=set(view.judged) if view.judged is not None else None,
    )


def _decode_view(raw: str | bytes) -> ViewerView:
    """The view stored as *raw*, decoded once per worker (#2232); phase ``decode``, or ``decode-memo``."""
    data = raw.encode() if isinstance(raw, str) else raw
    digest = hashlib.blake2b(data, digest_size=16).digest()
    found = _decoded.get(digest)
    if found is None:
        with timed_sync("decode"):
            found = ViewerView.from_json(data)
        _remember_decoded(digest, found)
    else:
        mark("decode", "memo")
    with timed_sync("copy"):
        return _copy_view(found)


#: A stored view this size or larger is decoded in a worker thread (#2570): a storm's view held the web loop.
OFF_LOOP_DECODE_BYTES = 64 * 1024


async def _decode_view_off_loop(raw: str | bytes) -> ViewerView:
    """:func:`_decode_view`, with the JSON decode of a large view run off the web event loop (#2570).

    The memo is read on the loop (cheap); only a miss of a view past
    :data:`OFF_LOOP_DECODE_BYTES` is decoded in a thread, then memoised like any other.
    """
    data = raw.encode() if isinstance(raw, str) else raw
    if len(data) < OFF_LOOP_DECODE_BYTES or hashlib.blake2b(data, digest_size=16).digest() in _decoded:
        return _decode_view(data)
    with timed_sync("decode"):
        found = await asyncio.to_thread(ViewerView.from_json, data)
    _remember_decoded(hashlib.blake2b(data, digest_size=16).digest(), found)
    with timed_sync("copy"):
        return _copy_view(found)


def _remember_decoded(digest: bytes, view: ViewerView) -> None:
    """Keep *view* as the decoded form of the stored JSON of *digest*, at most :data:`DECODED_VIEWS_MAX`."""
    while len(_decoded) >= DECODED_VIEWS_MAX:
        _decoded.pop(next(iter(_decoded)))
    _decoded[digest] = view


def _encode_and_decode(view: ViewerView) -> tuple[str, ViewerView]:
    """The stored JSON of *view* and the view a read decodes from it, in one worker thread (#4152)."""
    raw = view.to_json()
    return raw, ViewerView.from_json(raw)


async def _cached_view(client: Any, user_id: str, vertical: str, generation: str) -> ViewerView | None:
    try:
        async with timed("redis"):
            cached = await client.get(_view_key(user_id, vertical, generation))
        if cached:
            return await _decode_view_off_loop(cached)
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
            return await _decode_view_off_loop(previous)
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
    key = _view_key(user_id, vertical, generation)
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
        client = await _redis()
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
    client = await _redis()
    generation = await _generation(client, vertical) if client is not None else "0"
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
            key = _view_key(user_id, vertical, generation)
            if _build_locks.get(key) is None or key in _revalidations:
                # No view to answer from and no request building one: read only this case's members and
                # build the whole view in the background (#1986), never the whole world on the request.
                case_key = _case_view_key(user_id, vertical, generation, members)
                kept = await _cached_case_view(client, case_key)
                if kept is not None:
                    mark("cache", "case-hit")
                    _revalidate(user_id, vertical, generation, delay=CASE_READ_BUILD_DELAY_SECONDS)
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
    async with _singleflight(_view_key(user_id, vertical, generation)):
        # A request that waited on the lock finds the view the first one built.
        if not fresh:
            cached = await _cached_view(client, user_id, vertical, generation)
            if cached is not None:
                mark("cache", "shared")
                return cached
        mark("cache", "miss")
        return await _build_view(db, client, user_id, vertical, generation)


async def _build_view(db: Any, client: Any, user_id: str, vertical: str, generation: str) -> ViewerView:
    from app.services import ctem_cases_source as source

    started = time.perf_counter()
    async with timed("source"):
        view: ViewerView = await source.read_view(db, user_id, vertical)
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
            _remember_decoded(hashlib.blake2b(raw.encode(), digest_size=16).digest(), decoded)
            await client.set(_view_key(user_id, vertical, generation), raw, ex=VIEW_TTL_SECONDS)
            # The previous view the list answers from while the next generation builds (#2232).
            await client.set(_previous_key(user_id, vertical), raw, ex=STALE_VIEW_TTL_SECONDS)
            await client.set(_latest_key(user_id, vertical), generation, ex=STALE_VIEW_TTL_SECONDS)
            visible = sorted(set(view.issues) | view.unavailable)
            await client.set(_seen_key(user_id, vertical), json.dumps(visible), ex=LAST_SEEN_TTL_SECONDS)
        except Exception:
            logger.info("CTEM cases: view cache not written for %s", user_id, exc_info=True)
    return view


async def _seen_while_missing(client: Any, user_id: str, vertical: str, view: ViewerView) -> None:
    """Ids the viewer was shown from a product that does not answer now: still theirs to see, marked unavailable."""
    if not view.missing or client is None:
        return
    try:
        seen = await client.get(_seen_key(user_id, vertical))
        for member_id in json.loads(seen) if seen else []:
            if member_id.split(":", 1)[0] in view.missing and member_id not in view.issues:
                view.unavailable.add(member_id)
    except Exception:
        logger.info("CTEM cases: last-seen ids unreadable for %s", user_id, exc_info=True)


async def _case_view(db: Any, client: Any, user_id: str, vertical: str, members: list[str]) -> ViewerView:
    """The viewer's own view of one case's *members* (``ctem_cases_source.read_case_view``), never cached.

    Same rules as a whole view: what the viewer cannot read stays out (Restricted),
    an id seen before from a product that does not answer now is marked unavailable.
    """
    from app.services import ctem_cases_source as source

    async with timed("source"):
        view: ViewerView = await source.read_case_view(db, user_id, vertical, members)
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


async def forget_view(user_id: str, vertical: str) -> None:
    """Drop the cached view (after a recompute, so the next read is the new one)."""
    client = await _redis()
    if client is None:
        return
    try:
        await client.delete(_view_key(user_id, vertical, await _generation(client, vertical)))
    except Exception:
        logger.info("CTEM cases: view cache not dropped for %s", user_id, exc_info=True)


def _bump_window_key(vertical: str) -> str:
    return f"ctem:cases:view-bump-window:{vertical}"


def _bump_pending_key(vertical: str) -> str:
    return f"ctem:cases:view-bump-pending:{vertical}"


#: The trailing bump of each vertical this worker waits to run (#2555), one per vertical.
_TRAILING_BUMPS: dict[str, asyncio.Task[None]] = {}


async def forget_all_views(vertical: str) -> None:
    """Drop every viewer's cached view of *vertical* (a case opened, a signal joined one).

    The cases changed for everyone, not only for the caller, so the views are
    retired by bumping their generation: the next read of each viewer misses
    and reads its own source again; the old entries expire with their TTL.

    Bumps are coalesced (#2555): the first change of a window bumps at once; a
    change inside :data:`VIEW_BUMP_INTERVAL_SECONDS` of a bump marks the
    vertical pending and one trailing bump runs at the end of the window, so a
    burst of N events retires the views about once per window, never N times,
    and the last change is never lost.
    """
    client = await _redis()
    if client is None:
        return
    try:
        if await client.set(_bump_window_key(vertical), "1", nx=True, ex=_bump_window_seconds()):
            await client.incr(_generation_key(vertical))
            return
        await client.set(_bump_pending_key(vertical), "1", ex=_bump_window_seconds() * 4)
    except Exception:
        logger.info("CTEM cases: view generation not bumped for %s", vertical, exc_info=True)
        return
    _schedule_trailing_bump(vertical)


def _bump_window_seconds() -> int:
    return max(1, int(VIEW_BUMP_INTERVAL_SECONDS))


def _schedule_trailing_bump(vertical: str) -> None:
    """Start this worker's trailing bump of *vertical* unless one already waits."""
    running = _TRAILING_BUMPS.get(vertical)
    if running is not None and not running.done():
        return
    task = asyncio.create_task(_trailing_bump(vertical), name=f"ctem-view-trailing-bump:{vertical}")
    _TRAILING_BUMPS[vertical] = task


async def _trailing_bump(vertical: str) -> None:
    """Bump *vertical* once its window ends, while a change is pending; never raises.

    Any pod may run it: the pending mark is shared, so the first trailing bump that takes the
    next window retires the views and clears the mark; the others find nothing pending.
    """
    try:
        while True:
            await asyncio.sleep(VIEW_BUMP_INTERVAL_SECONDS)
            client = await _redis()
            if client is None or not await client.get(_bump_pending_key(vertical)):
                return
            if await client.set(_bump_window_key(vertical), "1", nx=True, ex=_bump_window_seconds()):
                await client.delete(_bump_pending_key(vertical))
                await client.incr(_generation_key(vertical))
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.info("CTEM cases: trailing view generation bump failed for %s", vertical, exc_info=True)


def _member_id(row: CtemCaseIssue) -> str:
    return f"{row.source}:{row.external_id}"


def _aliases_json(issue: rules.SourceIssue) -> dict[str, list[str]]:
    """``{asset name: [other names]}`` of an issue (#4295)."""
    return {name: list(aliases) for name, aliases in issue.asset_aliases}


def _cvss_origin(issue: rules.SourceIssue) -> dict[str, str]:
    """#4442: the CVSS version and source of an issue row's score, only those it knows and only with a score."""
    if issue.cvss is None:
        return {}
    return {
        key: value for key, value in (("cvss_version", issue.cvss_version), ("cvss_source", issue.cvss_source)) if value
    }


def _epss_origin(issue: rules.SourceIssue) -> dict[str, str]:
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
    row: CtemCaseIssue, issue: rules.SourceIssue | None, signal: dict[str, Any] | None = None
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
    if issue is None:  # seen before, its product does not answer now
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


def primary_asset_links(issue: rules.SourceIssue) -> list[dict[str, str]]:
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
    # One KEV CVE is counted once, from its product member, when a signal names it too (#2041).
    agg["kev_count"] = kev_count(details)
    # Open product members this viewer has no details of (hidden by scope, or seen before from a
    # product that does not answer now): the detail aggregates would count only part of the case,
    # so they are null with a reason, never a silent 0 a reader takes for "none". Signal members
    # carry no issue details for anyone and never restrict them.
    without_details = sum(1 for r in counted if r.source != SIGNAL_SOURCE and _member_id(r) not in view.issues)
    if without_details:
        agg = {**agg, **{key: None for key in DETAIL_AGGREGATES}}
    # A signal member whose CVE facts were not read: KEV and scores unknown, never "0 KEV" (#2225).
    unread = facts_unread(details)
    if unread:
        agg = {**agg, **{key: None for key in unread_fact_aggregates(details)}}
    unavailable = sorted({r.source for r in visible if r.source != SIGNAL_SOURCE and _member_id(r) not in view.issues})
    # Kept and marked, never discarded (#2004): the running version is to validate first.
    # A conclusive exposure or remediation check that recorded the running version clears it (#2980).
    unverified = version_match.unverified_reason(details, case.validations)
    return {
        "id": str(case.id),
        "title": case.title,
        "remediation_kind": case.remediation_kind,
        "product_label": case.product_label,
        "fixed_version": case.fixed_version,
        # The fix of each platform when the remediation names it (#1572), else {}; a product fixed on
        # several release lines is one text of its fixes, and fixed_lines lists them (#3954).
        "fixed_versions": {
            str(p): ", ".join(v) if isinstance(v, list) else v
            for p, v in dict(getattr(case, "fixed_versions", None) or {}).items()
        },
        "fixed_lines": {
            str(p): list(v) for p, v in dict(getattr(case, "fixed_versions", None) or {}).items() if isinstance(v, list)
        },
        "state": case.state,
        "state_since": case.state_since.isoformat() if case.state_since else None,
        "owner_user_id": str(case.owner_user_id) if case.owner_user_id else None,
        # The platform group owning the case as a team (#2577); ``owner_user_id`` is then None (#5271).
        "owner_group_id": str(gid) if (gid := getattr(case, "owner_group_id", None)) else None,
        "due_at": case.due_at.isoformat() if case.due_at else None,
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
        "aggregates_reason": AGGREGATES_RESTRICTED_REASON if without_details else None,
        # The open signal members whose CVE facts were not read (#2225), and why kev_count, max_cvss
        # and max_epss are then null.
        "members_facts_unread": unread,
        "facts_reason": FACTS_UNREAD_REASON if unread else None,
        "asset_count": agg["asset_count"],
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
        "validations": list(case.validations or []),
        "validation_plan": bool(case.validation_plan),
        "resolution_kind": case.resolution_kind,
        # A running version OpenCTI cannot place (#2004): to validate; priority and SLA unchanged.
        "version_unverified": unverified is not None,
        "version_unverified_reason": unverified,
    }


def _tickets_as_read(case: CtemCase) -> list[Any]:
    """#5415, #6227: the case's tickets, a managed one not read in a full lap of the pass marked read overdue."""
    from app.services.ctem_ticketing import with_read_age

    return with_read_age(case)


#: The running-versions record of a case (``ctem_case_version_history.KIND``, #1694).
VERSIONS_KIND = "versions"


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
    return {
        **named,
        "at": row.at.isoformat() if row.at else None,
        "actor": row.actor,
        "kind": row.kind,
        "issue": issue,
        "issue_label": label,
        "issue_path_label": path_label,
        "from": None if hidden else row.from_value,
        "to": None if hidden else row.to_value,
        "reason": None if hidden else row.reason,
        "evidence": None if hidden else row.evidence,
    }


def _clean_read(read: dict[str, Any] | None) -> dict[str, Any] | None:
    """An agent read as the header draws it (#5284): what and agent with no id or internal step."""
    if read is None:
        return None
    from app.services.ctem_case_header_text import clean_header_text, header_text

    return {**read, "what": header_text(read.get("what")), "agent": clean_header_text(read.get("agent")) or None}


def case_position(
    events: Iterable[Any], view: ViewerView, owner: object = None, *, state: str | None = None
) -> dict[str, Any]:
    """Where one case stands, from the history this viewer is served (#1503).

    ``phase``: its CTEM phase (the list's grouping and the Kanban by phase);
    ``waiting_on``: the gate it waits on, who and since when (``None`` when none); who is a person's
    id: the one the gate names, else the case *owner* (#2452, ``ctem_case_audit.open_wait``);
    ``stalled_since``: when the sweep found it waiting on nobody, while that is still its newest
    event (``None`` once anything happened to the case after it, #1736);
    ``evidence_read``: the agent read the case waits on when every open evidence request is one
    (#4849, ``ctem_gate_order.agent_evidence_wait``: what, agent, next try, count), else ``None``:
    no decision is owed for it, the page says the read instead of a person.

    A case in a closed *state* waits on nobody (#4677): ``waiting_on`` and ``evidence_read`` are
    ``None``, whatever its history holds; its ``phase`` stays the last one it worked in.

    Read from the events' columns in one pass (``ctem_case_audit.position``, #4152): *events* are
    event rows or the columns ``ctem_cases_store.position_events_of`` reads. The fields *view* may
    be refused (:func:`_event` hides them on a treatment plan, a risk, a threat package and a
    scenario) never decide a position: those kinds take their phase from their kind alone, so the
    answer is the one the served events gave, for every viewer.
    """
    from app.services.ctem_gate_order import agent_evidence_wait

    del view  # the position of a case is the same for every viewer who sees the case
    rows = [row for row in events if row.kind != VERSIONS_KIND]
    position = audit.position(rows, owner)
    position["evidence_read"] = _clean_read(agent_evidence_wait(rows))
    if state in CLOSED_STATES:
        position["waiting_on"] = None
        position["evidence_read"] = None
    return position


#: A detection gap the detection desk proposed on the case (#2393): from the gap key
#: ``<asset>:<technique>:<root cause>`` (#4380; ``<inject>:<asset>`` before it), to the root cause
#: (or ``answered:<outcome>``), reason the remediation, evidence ``{technique, simulation_id,
#: inject_id, evidence, rule_draft, rule_language, item_id}`` as JSON.
DETECTION_GAP_KIND = "detection_gap"

#: An ATT&CK technique id (``T1059`` or ``T1059.001``) inside whatever the analyst wrote (#4380).
_TECHNIQUE_ID = re.compile(r"\bT\d{4}(?:\.\d{3})?\b", re.IGNORECASE)
#: The sightings one gap keeps on the case, newest last (#4380).
MAX_GAP_SIGHTINGS = 50


def normalised_technique(technique: str | None) -> str:
    """The technique a gap is keyed by (#4380): its first ATT&CK id upper-cased, else its words lower-cased.

    ``"t1059.001 PowerShell"`` and ``"T1059.001"`` give ``T1059.001``; no id gives the text with its
    spaces and colons collapsed to ``-`` (``""`` when empty). Pure.
    """
    text = str(technique or "").strip()
    found = _TECHNIQUE_ID.search(text)
    if found:
        return found.group(0).upper()
    return re.sub(r"[\s:]+", "-", text.lower()).strip("-")[:80]


def detection_gap_key(asset: str, technique: str | None, root_cause: str) -> str:
    """The identity of a detection gap (#4380): what a person fixes, one detection on one host.

    ``<asset>:<technique>:<root cause>``, the technique normalised; the inject and the simulation
    that showed it are evidence, never part of the key, so every simulation of the same technique
    on the same host with the same cause lands on the same gap. Pure.
    """
    return f"{str(asset).strip()}:{normalised_technique(technique)}:{str(root_cause).strip()}"


def detection_gaps_of(events: list[CtemCaseEvent]) -> list[dict[str, Any]]:
    """The detection gaps proposed on the case, one per gap key, oldest first (#2393).

    Each carries its proposal (root cause, remediation, drafted rule, decision item)
    and its answer once given; a gap proposed again keeps its first decision item when
    the newer proposal names none, takes the newer drafted rule when one is given, and
    adds the simulation, inject and evidence to ``sightings`` (#4380).
    """
    gaps: dict[str, dict[str, Any]] = {}
    rows = [e for e in events if e.kind == DETECTION_GAP_KIND and e.from_value]
    for row in sorted(rows, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        key = str(row.from_value)
        at = row.at.isoformat() if row.at else None
        to = row.to_value or ""
        if to.startswith("answered:"):
            if key in gaps:
                gaps[key]["answer"] = {"outcome": to.split(":", 1)[1], "by": row.reason, "at": at}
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
    return list(gaps.values())


#: #6043: the answer of a detection gap the case already covers by a deployed or approved change
#: (``to`` ``answered:covered``): no card, the gap re-tested against that change.
COVERED_OUTCOME = "covered"
#: #6043: the applied change kinds that cover a detection gap of their technique.
DETECTION_CHANGE_KINDS: frozenset[str] = frozenset({"detection_rule", "configuration", "control_restored"})


def techniques_in(text: object) -> list[str]:
    """The ATT&CK technique ids written in *text* (a list or a string), upper-cased, in order, once each (#6043). Pure."""
    values = text if isinstance(text, list | tuple) else [text]
    found: list[str] = []
    for value in values:
        for match in _TECHNIQUE_ID.finditer(str(value or "")):
            tid = match.group(0).upper()
            if tid not in found:
                found.append(tid)
    return found[:50]


def applied_detection_changes_of(events: list[CtemCaseEvent]) -> list[dict[str, Any]]:
    """The detection changes the case deployed (#6043), oldest first, each with its techniques and asset scope.

    An ``applied_change`` of a kind in :data:`DETECTION_CHANGE_KINDS`: its techniques are those its
    evidence names (written since #6043), else the ids its ``pushed`` text carries; its asset the
    scope it was recorded with, ``None`` when it named none (tenant-wide). A change naming no
    technique covers nothing. #6381: an event that says what each of its rules is gives one change per
    rule (``rule`` its id, its own techniques, rollback, title and ``change``); an older event stays one
    change with all its ids. Pure.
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
        techniques = techniques_in(detail.get("techniques")) or techniques_in(row.reason)
        whole = {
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
        rules_of = [r for r in detail.get("rules") or [] if isinstance(r, dict) and str(r.get("id") or "").strip()]
        for rule in rules_of:
            own = techniques_in(rule.get("techniques")) or (techniques if len(rules_of) == 1 else [])
            if own:
                out.append(
                    {
                        **whole,
                        "rule": str(rule["id"]).strip(),
                        "ids": [str(rule["id"]).strip()],
                        "techniques": own,
                        "rollback": str(rule.get("rollback") or "").strip()[:500]
                        or (whole["rollback"] if len(rules_of) == 1 else None),
                        "change": str(rule.get("change") or "") or None,
                        "title": str(rule.get("title") or "").strip() or None,
                    }
                )
        if techniques and not rules_of:
            out.append(whole)
    return out


def _rule_ids(change: Mapping[str, Any]) -> frozenset[str]:
    """The rule ids a deployed change carries, stripped (#6381). Pure."""
    return frozenset(str(i).strip() for i in change.get("ids") or [] if str(i).strip())


def _platform_of(change: Mapping[str, Any]) -> str:
    """The provider key of the integration that carries a change, its text lower-cased when unknown (#6381). Pure."""
    text = str(change.get("integration") or "").strip()
    return str(change.get("platform") or "") or detection_platform(text) or text.lower()


def _maybe_same_platform(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two changes may sit on one platform (#6381): the same key, or a text that names no provider. Pure."""
    if _platform_of(a) == _platform_of(b):
        return True
    known = [c.get("platform") or detection_platform(str(c.get("integration") or "").strip()) for c in (a, b)]
    return not all(known)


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
            out[change_identity(change)] = frozenset(gone)
    return out


def deployed_rules(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One change per distinct deployment of *changes*, live only, oldest first (#6381). Pure.

    A change whose ids are all carried by another change on the same platform is the same deployment
    recorded twice, whatever the kind each was recorded under, never a duplicate of it: the same ids
    recorded again keep the oldest record, a text that names no known platform included; a combined
    record (ids A, B, C) whose ids are all recorded again one by one gives way to the per-rule records,
    which say which technique each rule detects; a per-rule record of a combined record not itemised
    that way gives way to the combined one. Then a change with a rule a later change replaced
    (:func:`retired_rule_ids`) is left out: that rule is gone from the platform, and which technique it
    detected is not recorded apart, so the change is neither cover nor a duplicate to remove. The
    structure is read on every change, replaced ones included. The record kept of one deployment names
    the techniques of every record of the same ids, so a removal never forgets one a later record added.
    """
    kept: list[dict[str, Any]] = []
    for n, change in enumerate(changes):
        ids = _rule_ids(change)
        if not ids:
            kept.append(change)
            continue
        if any(_rule_ids(c) == ids and _maybe_same_platform(c, change) for c in changes[:n]):
            continue
        peers = [c for c in changes if c is not change and _platform_of(c) == _platform_of(change) and _rule_ids(c)]
        narrower = [c for c in peers if _rule_ids(c) < ids]
        if narrower and frozenset().union(*(_rule_ids(c) for c in narrower)) >= ids:
            continue
        wider = [c for c in peers if ids < _rule_ids(c)]
        itemised = [
            w
            for w in wider
            if frozenset().union(*(_rule_ids(c) for c in [*peers, change] if _rule_ids(c) < _rule_ids(w)))
            >= _rule_ids(w)
        ]
        if len(itemised) < len(wider):
            continue
        kept.append(change)
    retired = retired_rule_ids(changes)
    live = [c for c in kept if not retired.get(change_identity(c))]
    return [_with_techniques_of_records(c, changes) for c in live]


def _with_techniques_of_records(change: dict[str, Any], changes: list[dict[str, Any]]) -> dict[str, Any]:
    """*change* with the techniques every record of the same ids names (#6381), itself when it names them all. Pure."""
    ids = _rule_ids(change)
    named = list(change.get("techniques") or [])
    if ids:
        for other in changes:
            if other is not change and _rule_ids(other) == ids and _maybe_same_platform(other, change):
                named += [t for t in other.get("techniques") or [] if t not in named]
    return {**change, "techniques": named} if len(named) > len(change.get("techniques") or []) else change


def covering_changes(changes: list[dict[str, Any]], technique: object, asset: object = "") -> list[dict[str, Any]]:
    """The deployed changes of *changes* on *technique* whose scope takes in *asset* (#6043). Pure.

    Same technique (normalised; a sub-technique change covers that sub-technique only, a parent
    change covers its sub-techniques) and an asset scope that is tenant-wide or the asset itself.
    #6381: a change a rule of which a later change replaced covers nothing: which of its techniques the
    replaced rule detected is not recorded, so none is claimed as still detected.
    """
    wanted = normalised_technique(str(technique or ""))
    if not _TECHNIQUE_ID.fullmatch(wanted):
        return []
    host = str(asset or "").strip().lower()
    found: list[dict[str, Any]] = []
    retired = retired_rule_ids(changes)
    for change in changes:
        if retired.get(change_identity(change)):
            continue
        same = any(t == wanted or wanted.startswith(f"{t}.") for t in change.get("techniques") or [])
        scope = str(change.get("asset") or "").strip().lower()
        if same and (not scope or not host or scope == host):
            found.append(change)
    return found


def change_identity(change: Mapping[str, Any]) -> str:
    """The identity of a deployed change in an overlap group (#6111): its event id, with the rule's when the event
    records each rule apart (#6381), else the object itself."""
    if not change.get("event_id"):
        return str(id(change))
    return f"{change['event_id']}#{change['rule']}" if change.get("rule") else str(change["event_id"])


def overlap_groups(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The overlap groups of the deployed changes, one per set of members and scope (#6043, #6111). Pure.

    ``{changes, techniques, scope}``: two or more changes (oldest first, as *changes* lists them) on the
    same techniques and asset scope (``None``: tenant-wide). A pair sharing four techniques is one group
    on the four, never four groups; a third change sharing two of them is a second group on those two.
    #6381: the members are the distinct live deployments (:func:`deployed_rules`), never two records of
    one rule and never a rule replaced since.
    """
    by_technique: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for change in deployed_rules(changes):
        scope = str(change.get("asset") or "").strip().lower()
        for technique in change.get("techniques") or []:
            members = by_technique.setdefault((technique, scope), [])
            if change not in members:
                members.append(change)
    merged: dict[tuple[str, frozenset[str]], dict[str, Any]] = {}
    for (technique, scope), members in by_technique.items():
        if len(members) < 2:
            continue
        group = merged.setdefault(
            (scope, frozenset(change_identity(c) for c in members)),
            {"changes": members, "techniques": [], "scope": members[0].get("asset") or None},
        )
        if technique not in group["techniques"]:
            group["techniques"].append(technique)
    return list(merged.values())


def overlapping_changes(changes: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The groups of two or more deployed changes on one technique and asset scope (#6043), oldest first. Pure.

    Deduplicated by membership (#6111, :func:`overlap_groups`): the newer changes of a group duplicate
    its first, each removed under its own ``ctem.production_change``, never new coverage to validate.
    """
    return [group["changes"] for group in overlap_groups(changes)]


def _uncovered_by_older(
    change: Mapping[str, Any],
    changes: list[dict[str, Any]],
    retired: Mapping[str, frozenset[str]] | None = None,
) -> list[str]:
    """The techniques of *change* no older change of *changes* covers on its scope (#6111). Pure.

    An older change covers a technique when it names it or its parent, on the same asset scope or
    tenant-wide. Removing *change* drops the detection of what this returns. #6381: only an older
    change whose every rule is still deployed covers: one with a rule replaced since (*retired*, by
    change identity) no longer says which of its techniques stay detected.
    """
    identity = change_identity(change)
    older: list[dict[str, Any]] = []
    for candidate in changes:
        if change_identity(candidate) == identity:
            break
        if (retired or {}).get(change_identity(candidate)):
            continue
        older.append(candidate)
    scope = str(change.get("asset") or "").strip().lower()
    out: list[str] = []
    for technique in change.get("techniques") or []:
        covered = any(
            str(o.get("asset") or "").strip().lower() in ("", scope)
            and any(t == technique or technique.startswith(f"{t}.") for t in o.get("techniques") or [])
            for o in older
        )
        if not covered:
            out.append(technique)
    return out


def _held_elsewhere(change: Mapping[str, Any], deployed: list[dict[str, Any]]) -> frozenset[str]:
    """The rule ids of *change* another change of *deployed* holds, on what may be the same platform (#6381). Pure."""
    held: set[str] = set()
    for other in deployed:
        if change_identity(other) != change_identity(change) and _maybe_same_platform(other, change):
            held |= _rule_ids(other)
    return frozenset(held) & _rule_ids(change)


def overlap_duplicates(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The deployed changes that duplicate an older one, once each (#6111). Pure.

    ``{newer, first, techniques, scope, uncovered, remove_ids, shared_ids}``: *newer* a later member of an
    overlap group, *first* that group's oldest change, the techniques and scope of the first group naming
    it, and the techniques of *newer* no older change names (``[]`` when they name them all): removing a
    partial duplicate drops their detection. The same technique id is never the same coverage: the two
    queries are not compared here. #6381: ``shared_ids`` are the ids of *newer* another deployed change
    holds too, on what may be the same platform; they stay deployed, so ``remove_ids`` leaves them out and
    a change made of nothing else is no duplicate to remove.
    """
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    # #6381: coverage is read on the distinct live deployments, never on every record of the case.
    deployed = deployed_rules(changes)
    retired = retired_rule_ids(changes)
    for group in overlap_groups(changes):
        first = group["changes"][0]
        for newer in group["changes"][1:]:
            identity = change_identity(newer)
            if identity in seen or identity == change_identity(first):
                continue
            seen.add(identity)
            shared = _held_elsewhere(newer, deployed)
            ids = [i for i in dict.fromkeys(str(i).strip() for i in newer.get("ids") or []) if i]
            remove_ids = [i for i in ids if i not in shared]
            if ids and not remove_ids:
                continue
            out.append(
                {
                    "newer": newer,
                    "first": first,
                    "techniques": group["techniques"],
                    "scope": group["scope"],
                    "uncovered": _uncovered_by_older(newer, deployed, retired),
                    "remove_ids": remove_ids,
                    "shared_ids": [i for i in ids if i in shared],
                }
            )
    return out


def _readable_rule_id(rule_id: str) -> str:
    """A rule id as a card may show it: whole, else by its last characters (a UUID, a long number). Pure."""
    from app.services.decision_ask import unreadable_reasons

    return rule_id if not unreadable_reasons(rule_id) else f"ending in {rule_id[-6:]}"


def _change_day(change: Mapping[str, Any]) -> str:
    """The day a change was recorded, in words, ``""`` when unknown. Pure."""
    try:
        at = datetime.fromisoformat(str(change.get("at") or ""))
    except ValueError:
        return ""
    return f"{at.day} {at:%B %Y}"


#: Rule ids one name lists before it counts the rest.
_LABEL_IDS_SHOWN = 5


def change_label(change: Mapping[str, Any], changes: list[dict[str, Any]] | None = None) -> str:
    """How a card names a deployed detection change (#6111). Pure.

    #6381: always by the ids its integration returned (``rule 784``, ``rules 744, 745``; an id a person
    cannot read by its last characters), with the day it was recorded when another deployment of
    *changes* has the same ids. A change with no id is named by its platform and day. Never by its rank
    alone: "change 1" does not say which rule stays. The rule's title follows its id when it was recorded.
    """
    from app.services.decision_ask import unreadable_reasons

    ids = [i for i in dict.fromkeys(str(i).strip() for i in change.get("ids") or []) if i]
    day = _change_day(change)
    noun = "rule" if change.get("kind") == "detection_rule" else str(change.get("kind") or "change").replace("_", " ")
    if ids:
        shown = ", ".join(_readable_rule_id(i) for i in ids[:_LABEL_IDS_SHOWN])
        more = f" and {len(ids) - _LABEL_IDS_SHOWN} more" if len(ids) > _LABEL_IDS_SHOWN else ""
        title = str(change.get("title") or "")[:80].strip()
        named = f' "{title}"' if title and len(ids) == 1 and not unreadable_reasons(title) else ""
        label = f"{noun}{'s' if noun == 'rule' and len(ids) > 1 else ''} {shown}{more}{named}"
        shared = any(
            change_identity(c) != change_identity(change) and _rule_ids(c) == _rule_ids(change)
            for c in deployed_rules(changes or [])
        )
        if not shared:
            return label
    else:
        label = f"the {noun}"
    via = f" via {platform_name(str(change['integration']))}" if change.get("integration") else ""
    return f"{label}{via}{f' recorded on {day}' if day else ''}"


#: Overlap groups one validation card names at most (#6043).
_OVERLAP_GROUPS_SHOWN = 3


#: The state of a duplicate's removal decision (``ctem_overlap_removal.removal_states``).
REMOVAL_OPEN = "open"
REMOVAL_DECIDED = "decided"


def overlap_sentence(events: list[CtemCaseEvent], removals: Mapping[str, str] | None = None) -> str:
    """The sentence a validation gate of the case carries when two deployed detection changes overlap (#6043). Pure.

    ``""`` when none do. One part per overlap group, deduplicated by membership (#6111), naming its
    changes and which one is the newer. #6381: a shared technique id does not say that one rule repeats the
    other, so the sentence says their queries were not compared and never asks for a removal. *removals* maps a duplicate (``change_identity``) to the state of its
    removal decision (``ctem_overlap_removal.removal_states``): the card says the removal is tracked only
    for an open decision, says it was answered for a decided one, and otherwise that no decision is filed
    and both stay until one is. A partial duplicate names the techniques it alone covers.
    """
    changes = applied_detection_changes_of(events)
    groups = overlap_groups(changes)
    if not groups:
        return ""
    parts = []
    for group in groups[:_OVERLAP_GROUPS_SHOWN]:
        names = [change_label(c, changes) for c in group["changes"]]
        listed = ", ".join(names[:-1]) + f" and {names[-1]}"
        parts.append(f"{listed} on {', '.join(group['techniques'])} ({group['scope'] or 'tenant-wide'})")
    tracked: list[str] = []
    decided: list[str] = []
    unfiled: list[str] = []
    for duplicate in overlap_duplicates(changes):
        name = change_label({**duplicate["newer"], "ids": duplicate["remove_ids"]}, changes)
        if duplicate.get("uncovered"):
            name = f"{name} (it alone covers {', '.join(duplicate['uncovered'])})"
        state = (removals or {}).get(change_identity(duplicate["newer"]))
        bucket = tracked if state == REMOVAL_OPEN else decided if state == REMOVAL_DECIDED else unfiled
        if name not in bucket:
            bucket.append(name)
    clauses = ["They share a technique; their queries were not compared."]
    if tracked:
        clauses.append(
            f"The removal of {', '.join(tracked)} is tracked as its own production change with its rollback."
        )
    if decided:
        clauses.append(f"The removal of {', '.join(decided)} was already answered on its production change.")
    if unfiled:
        clauses.append(
            f"No production change is filed yet on the removal of {', '.join(unfiled)}: keep every rule until one is."
        )
    return f"Overlap: {'; '.join(parts)}. {' '.join(clauses)} The later rule is not new coverage to validate."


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
        technique = normalised_technique(gap.get("technique")) or "rule"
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

    The verdict from the newest ``Verdict scoping:`` note; the score and bar from the ``relevance``
    event written with it, at the same instant (#5329): the analyst's structured figures, never the
    note's wording. A verdict with no relevance record serves no figure. ``relevance`` is what the
    relevance panel shows of that record (#5355, ``ctem_case_loop.relevance_explained``): the factors,
    the qualifying rule, the decisive factor and the scorer; ``None`` without a record, its
    ``factors`` ``None`` on a record written before they were. ``below_bar_settled`` is served when the
    record carries it (#6415). A read path: nothing is written.
    """
    from app.services import ctem_case_loop as loop

    notes = [row for row in events if row.kind == "note" and row.at is not None and loop.scoping_verdict(row.reason)]
    newest = max(notes, key=lambda row: _aware(row.at), default=None)
    if newest is None:
        return None
    at = _aware(newest.at)
    records = [row for row in events if row.kind == loop.RELEVANCE_KIND and row.at is not None and _aware(row.at) == at]
    relevance = loop.relevance_of(records[-1].evidence) if records else None
    headline = loop.scoping_headline(newest.reason, relevance)
    if not headline:
        return None
    served = {**headline, "at": at.isoformat(), "relevance": loop.relevance_explained(relevance)}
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
    from app.services.ctem_trigger_rules import threshold_for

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

        _row, profile = await org_context.current_profile(db, getattr(case, "organization_id", None))
    except Exception:
        logger.info("CTEM cases: the organization profile was not read for the opening PIR", exc_info=True)
    kind = "threat" if any(r.trigger_path == "relevant_threat" for r in rows) else "vulnerability"
    bars = getattr(profile, "pir_min_scores", None) or {}
    found = opening_pir_of(signals, bars, threshold_for(getattr(profile, "prioritization_policy", None), kind))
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


def exposure_read_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """What the agent read for the newest exposure verdict (#5355): ``{recorded, sources, unreadable, at}``.

    The ``exposure_read`` event written with the newest ``Verdict scoping:`` note, at the same
    instant. A verdict with no such record (a case scoped before #5355) serves ``recorded`` false and
    empty lists: the panel says the sources were not recorded, never reads them from the note.
    ``None`` before any scoping verdict. A read path: nothing is written.
    """
    from app.services import ctem_case_loop as loop

    notes = [row for row in events if row.kind == "note" and row.at is not None and loop.scoping_verdict(row.reason)]
    newest = max(notes, key=lambda row: _aware(row.at), default=None)
    if newest is None:
        return None
    at = _aware(newest.at)
    records = [
        row for row in events if row.kind == loop.EXPOSURE_READ_KIND and row.at is not None and _aware(row.at) == at
    ]
    record = loop.exposure_read_of(records[-1].evidence) if records else None
    if record is None:
        return {"recorded": False, "sources": [], "unreadable": [], "at": at.isoformat()}
    return {"recorded": True, **record, "at": at.isoformat()}


def _data_context_for(events: Any) -> dict[str, Any] | None:
    """The data context of a post-quantum case (#3879): the newest suggestion and confirmation."""
    from app.services import ctem_data_context_loop as data_loop

    return data_loop.view_for(events)


def risk_for(events: list[CtemCaseEvent], view: ViewerView) -> dict[str, Any] | None:
    """The case's risk figures as this viewer may read them (#3068): to a viewer who reads OpenCRQ only."""
    risk = risk_of(events)
    if risk is None:
        return None
    if not view.opencrq:
        return {"restricted": True}
    return {**risk, "restricted": False}


def threat_package_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """The threat package attached to the case: its newest ``threat_package`` event (#1115), whatever the order."""
    packages = [row for row in events if row.kind == "threat_package" and row.at is not None]
    newest = max(packages, key=lambda row: row.at) if packages else None
    if newest is None or not newest.to_value:
        return None
    from app.services.ctem_case_header_text import clean_header_text

    return {
        "grouping_id": newest.to_value,
        # The threat by its name (#5284): never "CTEM threat package - ... (case <id>)".
        "name": clean_header_text(newest.reason) or None,
        "url": newest.evidence,
        "coverage_id": newest.from_value,
        "at": newest.at.isoformat() if newest.at else None,
    }


#: An OpenCTI draft page: the package still sits in a draft (#1453, #1480); the same
#: pattern ``ctem_case_loop.record_threat_package`` accepts.
_DRAFT_PAGE = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/data/import/draft/[0-9a-fA-F-]{36}(?:/[A-Za-z0-9._-]*)?$"
)


#: The review gate of the CTEM loop: its answer decides whether the package may be published (#1573).
REVIEW_GATE = "ctem.analyst_review"

#: Outcomes of the newest review gate of a case (:func:`review_outcome`).
REVIEW_APPROVED = "approved"
REVIEW_WAITING = "waiting"
REVIEW_REJECTED = "rejected"
REVIEW_REPLAN = "replan"
#: Answered with no option recorded: the answer cannot be read, the page rule alone decides.
REVIEW_UNREAD = "unread"

#: An answered option that approves the package, or refuses it, matched on the WHOLE answer:
#: ``record_gate`` stores free text as typed, so "Yes, but split the package first" or
#: "No problem, publish it" must stay a re-plan, never a leading-word match (#1576 review).
_APPROVE_OPTION = re.compile(
    r"^\s*(approve|approved|accept|accepted|validate|validated|publish)"
    r"(\s+(and\s+)?(request\s+(the\s+)?coverage|publish(\s+it)?|it|the\s+package))?\s*\.?\s*$",
    re.I,
)
_REJECT_OPTION = re.compile(
    r"^\s*(reject|rejected|refuse|refused|deny|denied|decline|declined)(\s+(it|the\s+package))?\s*\.?\s*$",
    re.I,
)
#: The analyst's mark in OpenCTI answers by approving (``ctem_analyst_mark``).
_MARK_ANSWER = re.compile(r"analyst'?s? mark", re.I)


def review_outcome(events: list[CtemCaseEvent]) -> str | None:
    """How the newest ``ctem.analyst_review`` gate of the case ended (#1573), ``None`` when none was written.

    ``approved``: passed automatically, answered by the analyst's mark, or
    answered with an approving option; ``rejected``: answered with a refusal;
    ``replan``: answered with free text or any other option; ``waiting``: the
    newest gate waits; ``unread``: answered with no option recorded.
    """
    newest = _newest_review_gate(events)
    if newest is None:
        return None
    if newest.to_value == "passed_automatically":
        return REVIEW_APPROVED
    if newest.to_value != "answered":
        return REVIEW_WAITING
    option = (newest.evidence or "").strip()
    if _APPROVE_OPTION.fullmatch(option) or (not option and _MARK_ANSWER.search(newest.reason or "")):
        return REVIEW_APPROVED
    if _REJECT_OPTION.fullmatch(option) or rules.closes_case(option):
        return REVIEW_REJECTED
    return REVIEW_REPLAN if option else REVIEW_UNREAD


def approved_package(events: list[CtemCaseEvent]) -> str | None:
    """The package reference the case's approved review is bound to (#4177), ``None`` when unbound.

    Read from the newest ``ctem.analyst_review`` gate when :func:`review_outcome`
    reads it approved: the package its decision was filed for (an answer) or the
    package it passed for (a pass by the level). A gate written before #4177
    carries none, and ``verify_package`` then keeps its former rule.
    """
    if review_outcome(events) != REVIEW_APPROVED:
        return None
    newest = _newest_review_gate(events)
    return (newest.issue or None) if newest is not None else None


def _newest_review_gate(events: list[CtemCaseEvent]) -> CtemCaseEvent | None:
    gates = [row for row in events if row.kind == "gate" and row.from_value == REVIEW_GATE and row.at is not None]
    return max(gates, key=lambda row: row.at) if gates else None


def package_review(events: list[CtemCaseEvent]) -> str | None:
    """The review outcome that applies to the case's newest threat package (#1677).

    :func:`review_outcome`, except that a refusal or a re-plan answer stops only
    the package recorded before or at that answer: a package with no page or the
    draft page recorded AFTER it is the new package the loop drafted under the
    answer, which waits for its own review, so ``None`` is answered and the page
    rule reads it ``drafted``. A Grouping page recorded after such an answer
    keeps the stopped state: no approval ever covered it (``verify_package``
    refuses it at record time).
    """
    review = review_outcome(events)
    if review not in (REVIEW_REJECTED, REVIEW_REPLAN):
        return review
    gate = _newest_review_gate(events)
    packages = [row for row in events if row.kind == "threat_package" and row.at is not None]
    newest = max(packages, key=lambda row: row.at) if packages else None
    if gate is None or gate.at is None or newest is None or newest.at is None:
        return review
    if _aware(newest.at) <= _aware(gate.at):
        return review
    url = str(newest.evidence or "").strip()
    return None if not url or _DRAFT_PAGE.match(url) else review


#: The package state of a review that stops it, whatever its page says (#1573).
#: A refusal or a re-plan stops only the package recorded before its answer (#1677, :func:`package_review`).
_STOPPED_BY_REVIEW = {REVIEW_WAITING: "awaiting_review", REVIEW_REJECTED: "rejected", REVIEW_REPLAN: "replan"}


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
    package = threat_package_of(events)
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
        "draft_overdue": pending and sla_due_at is not None and _aware(sla_due_at) < at,
    }
    if not view.opencti:
        return {"restricted": True, **status, "at": package["at"]}
    return {**package, **status, "restricted": False}


def _served_history(events: list[CtemCaseEvent], page: int | None = None) -> list[CtemCaseEvent]:
    """The history rows a case read serves: the versions record left out, then the newest *page* (#2429)."""
    rows = [e for e in events if e.kind != VERSIONS_KIND]
    return rows if page is None else rows[:page]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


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
    visible = [r for r in sorted(rows, key=lambda r: _rank(r, view)) if view.sees(_member_id(r))]
    restricted = len(rows) - len(visible)
    issues = [
        _closed_case_member(
            _visible_issue(r, view.issues.get(_member_id(r)), view.signal_details.get(_member_id(r))), case.state
        )
        for r in visible
    ] + [{"restricted": True} for _ in range(restricted)]
    from app.services import ctem_case_assets as case_assets
    from app.services import ctem_case_owner
    from app.services import ctem_validation_scenario as case_scenario

    return {
        **head,
        # Where it stands, as the list rows read it (#4362): the case page's why line names the gate it waits on.
        **case_position(events, view, case.owner_user_id, state=case.state),
        # Why the case has its owner and the other asset group owners who contribute (#2560).
        **ctem_case_owner.owner_details(events),
        "keys": list(case.keys or []),
        # #5606: the CVEs the duplicate sweep re-keyed the case on, which its rows may not carry.
        "recorded_cves": _recorded_cves(events),
        "issues": issues,
        # The issues' assets, then the hosts a validation ran on, each with its provenance (#2395),
        # then the hosts the case's own evidence requests were asked on (#6306).
        "assets": case_assets.merged_assets(
            issues, case_assets.attached_assets(case.validations), case_assets.decision_hosts(events)
        ),
        # #2890: the hosts its visible signals' evidence named that the inventory lacks, each once.
        "assets_not_in_inventory": case_assets.not_in_inventory(issues),
        # ...and how many more past the caps, so the list's total stays true (#2890).
        "more_assets_not_in_inventory": case_assets.more_not_in_inventory(issues),
        # #6430: the parts of the open evidence requests' assets not read as hosts, until rewritten.
        **({"evidence_assets_not_read": not_read} if (not_read := case_assets.decision_parts_not_read(events)) else {}),
        # The running-versions record (#1694) is served by the case read's ``running_versions.history``.
        "history": [_event(e, view) for e in _served_history(events, history_page)],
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
        "exposure_read": exposure_read_of(events),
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
    asset_names: Iterable[str] | None = None,
    open_only: bool = False,
    owner_group_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One page of the cases this viewer sees and their counts by state.

    A case with no issue visible to the viewer is in neither: a count is data.
    *asset* keeps the cases one of whose issues the viewer sees names that asset
    (case-insensitive), the counts included: the cases on one asset.
    *primary_asset* keeps the cases one of whose visible issues reaches that
    primary asset (#1980 S2): the primary asset page's cases.
    *signal_type* keeps the cases one of whose visible signals has one of those
    trigger paths, ``none`` the cases with no visible signal (#2556); like *state*,
    it narrows the page, not the counts by state. *owner_user_id* also keeps the
    cases a team owns when *owner_group_ids* (that person's groups) holds the team (#2577).
    *owner_group_id* keeps the cases that team owns (#5271).
    A demo case (#3475) is on the page when the caller listed it, never in the counts.
    *asset_names* (#5204) keeps the cases one of whose visible issues names one of those assets: the cases of
    an asset group, each case once, the counts included. *open_only* keeps every case not resolved; like
    *state* it narrows the page, not the counts.
    """
    teams = {str(g) for g in owner_group_ids}
    if asset and asset.strip():
        cases = [(c, members) for c, members in cases if names_asset(members, view, asset)]
    if asset_names is not None:
        wanted = {" ".join(str(n).split()).casefold() for n in asset_names if str(n).strip()}
        cases = [(c, members) for c, members in cases if names_any_asset(members, view, wanted)]
    if primary_asset and primary_asset.strip():
        cases = [(c, members) for c, members in cases if reaches_primary_asset(members, view, primary_asset)]
    rows = [s for s in (summary(c, members, view) for c, members in cases) if s is not None]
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
    rows.sort(key=list_sort_key)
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
    """Whether an issue of the case this viewer sees names *asset* (case-insensitive, spaces folded)."""
    wanted = " ".join(asset.split()).casefold()
    for row in visible_members(rows, view):
        issue = view.issues.get(_member_id(row))
        if issue is not None and any(" ".join(a.split()).casefold() == wanted for a in issue.assets):
            return True
    return False


def names_any_asset(rows: list[CtemCaseIssue], view: ViewerView, wanted: set[str]) -> bool:
    """Whether an issue of the case this viewer sees names one of *wanted* (folded names, #5204)."""
    if not wanted:
        return False
    for row in visible_members(rows, view):
        issue = view.issues.get(_member_id(row))
        if issue is not None and any(" ".join(a.split()).casefold() in wanted for a in issue.assets):
            return True
    return False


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
    from app.services import ctem_access

    return await ctem_access.may_decide(db, user)


def owner_sees(rows: list[CtemCaseIssue], owner_view: ViewerView) -> bool:
    """Whether the would-be owner sees at least one issue of the case in the source products."""
    return bool(visible_members(rows, owner_view))


async def user_sees_case(db: Any, user_id: Any, case_id: Any, vertical: Any = None) -> bool:
    """Whether *user_id* may open case *case_id*: the API's rule (a 404 otherwise), from their own view.

    The platform events of a case reach only such users (#933). *vertical* is
    ignored: the case's own vertical decides the view read. Any unknown or
    unreadable input answers ``False``.
    """
    import uuid

    from app.services import ctem_cases_store as store
    from app.services.organizations import get_primary

    try:
        case_uuid = uuid.UUID(str(case_id))
        uuid.UUID(str(user_id))
    except (ValueError, TypeError):
        return False
    from app.services import ctem_access

    # No CTEM without a right (#2441), re-read at delivery time.
    if await ctem_access.level(db, str(user_id)) is None:
        return False
    primary = await get_primary(db)
    if primary is None:
        return False
    found = await store.get_case(db, case_uuid, organization_id=primary.id)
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
