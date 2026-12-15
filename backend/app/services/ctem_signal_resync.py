# SPDX-License-Identifier: Apache-2.0

"""Step 3 of the purge of every signal (#2528, #2578): resync the signals from their sources.

Run by ``ctem_signal_purge.run_job`` only when the administrator ticked the box,
after the delete step, beside live intake (#2820: the intake pause covers the delete
step only; ``RESYNC_BYPASS`` still lets the resync record should a pause come back).
The scheduled passes wait for the whole job. Each signal
goes through the same recording point as live intake, so the same exclusions,
dedupe keys and scope gate apply, with the current threshold, and the
case-opening switch stays as the administrator left it.

Every route has its own read window, in days or hours, chosen in the purge dialog
(:data:`WINDOWS`, defaults in one place, validated by :func:`validate_windows` for the
days-only payload and :func:`plan` for the per-source one, #2745), can be unticked
there so it is not read at all, and has its own cap, so no type starves another (#2578: one query over every type
with one shared cap let vulnerabilities, enriched daily, fill it before any
threat actor was read):

- **World events from OpenCTI** (paths 1, 2, 10): one query and one cap per
  entity type the live listener reads, fed to ``ctem_signal_listeners.note_event``
  as an ``update`` delivery. Vulnerabilities default to 7 days, the rest to 30.
- **PIR matches** (paths 1, 2): the entities flagged in each PIR the live PIR
  playbooks listen to (enabled, selected for a PIR path), at or above that PIR's
  minimum score, with their PIR score, delivered as the PIR playbook delivers
  them, so the relevance floor is computed as live.
- **Third-party events** (path 11): the reports naming a tracked organization's
  OpenCTI identity, through ``note_tracked_organizations``.
- **Inside state** (paths 3, 10): the open Aikido issues and the open Dependabot
  alerts of the connected GitHub organizations, listed by API whatever their age
  unless the administrator set a window.
- **OpenAEV findings** (path 5, #2641, #2643): the open findings of every enabled
  OpenAEV listener source, read through ``POST /api/findings/search`` with the
  purge starter's credential (#3196), each fed to ``note_event`` as the provisioned
  ``finding_created`` trigger delivers it, so the dedupe key is the live one.
- **Scheduled passes** (paths 5, 6, 7, 9, 12): the attack surface and evidence
  health passes run once now, their outcome (counts, off, skipped and why) reported.

A route that cannot be listed is reported with its reason (GitLab findings come
with the GitLab asset sync; OpenAEV simulation results and score degradations are
transitions of a simulation run, raised again by running a simulation). The job
result counts, per route, what was read and recorded with the window used, and per
trigger path the signals and cases.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace, TracebackType
from typing import Any

from sqlalchemy import func, select

logger = logging.getLogger(__name__)

#: OpenCTI page size, and the most entities one route reads per source.
PAGE = 200
MAX_PER_ROUTE = 5000
#: The longest window an administrator may set, in days.
MAX_WINDOW_DAYS = 365
#: The units a window may be given in (#2745), with their length in hours.
UNITS: dict[str, int] = {"days": 24, "hours": 1}
#: Why a route or a pass the administrator unticked was not read (#2745).
NOT_SELECTED = "not selected in the purge dialog"
#: Told of each entity a route reads (#2652): the purge job's live progress; set by :func:`resync`.
_ON_READ: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar("ctem_resync_on_read", default=None)
#: The route whose entities are read in this task (#4290): the job's progress counts each read on its route.
_ROUTE: ContextVar[str | None] = ContextVar("ctem_resync_route", default=None)


def current_route() -> str | None:
    """The route key the entity being read belongs to (#4290); ``None`` outside a route."""
    return _ROUTE.get()


async def _tick() -> None:
    """One entity read: tell the job's progress, when it listens; never raises."""
    hook = _ON_READ.get()
    if hook is None:
        return
    try:
        await hook()
    except Exception:
        logger.info("CTEM resync: progress not written", exc_info=True)


#: The most entities the resync gates at once when the setting is unreadable (#3139).
DEFAULT_CONCURRENCY = 12
#: The ceiling of ``CTEM_SIGNAL_RESYNC_CONCURRENCY``: each gate holds one web pool connection
#: (15 + 10 by default), so the UI keeps some while a resync runs.
MAX_CONCURRENCY = 20


def concurrency() -> int:
    """How many entities the resync gates at once, ``CTEM_SIGNAL_RESYNC_CONCURRENCY`` clamped to 1..20."""
    from app.core.config import settings

    try:
        wanted = int(getattr(settings, "ctem_signal_resync_concurrency", DEFAULT_CONCURRENCY))
    except (TypeError, ValueError):
        wanted = DEFAULT_CONCURRENCY
    return max(1, min(wanted, MAX_CONCURRENCY))


class _Gate:
    """The bound every route of one resync shares (#3139): at most *limit* entities gated at once.

    Two deliveries of the same subject (one OpenCTI entity read by its type route and its
    PIR route, say) never gate together: each holds the subject's lock, so the second sees
    the signal and case the first wrote, as two live deliveries in a row do.
    """

    def __init__(self, limit: int) -> None:
        self.limit = max(1, limit)
        self.slots = asyncio.Semaphore(self.limit)
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def run(self, key: str, call: Callable[[], Awaitable[Any]]) -> Any:
        """*call* under *key*'s lock; the lock is dropped once nobody waits on it."""
        if not key:
            return await call()
        lock, users = self._locks.get(key) or (asyncio.Lock(), 0)
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                return await call()
        finally:
            lock, users = self._locks[key]
            if users <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)


#: The gate of the running resync, set by :func:`resync` so its concurrent routes share one bound.
_GATE: ContextVar[_Gate | None] = ContextVar("ctem_resync_gate", default=None)


class _Batch:
    """The entities one route hands to the gate; leaving the block waits for every one of them.

    :meth:`add` returns once a slot is free, so a route reads no further ahead than the
    bound. Each answer adds to ``out["recorded"]`` (a bool counts one, an int its value).
    A route cut (a cancelled job) or raising cancels the gates it started.
    """

    def __init__(self) -> None:
        self.gate = _GATE.get() or _Gate(concurrency())
        self.tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> _Batch:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        if kind is not None:
            await self._cancel()
            return
        try:
            while self.tasks:
                await asyncio.gather(*list(self.tasks))
        except BaseException:
            await self._cancel()
            raise

    async def _cancel(self) -> None:
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)

    async def add(self, key: str, out: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> None:
        await self.gate.slots.acquire()
        try:
            task = asyncio.create_task(self._one(key, out, call))
        except BaseException:
            self.gate.slots.release()
            raise
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _one(self, key: str, out: dict[str, Any], call: Callable[[], Awaitable[Any]]) -> None:
        try:
            answer = await self.gate.run(key, call)
            out["recorded"] += int(answer or 0)
        except Exception:  # the recording points never raise; one that does costs its entity only
            logger.warning("CTEM resync: an entity was not gated", exc_info=True)
        finally:
            self.gate.slots.release()


@dataclass(frozen=True)
class Window:
    """One resync route the dialog shows: its group, its default window (``None``: no age limit)."""

    key: str
    group: str  # world | inside | pass
    label: str
    default: int | None
    #: ``False`` for a pass (it reads the current state) and for a route no listing
    #: exists for (:data:`UNLISTED`): no window applies, so the dialog draws no field.
    windowed: bool = True
    #: The OpenCTI entity type a world route reads.
    entity_type: str = ""
    #: Why a route is not resynced, short and in English (the dialog translates it).
    note: str = ""


#: Every resync route, in the dialog's order; the defaults live here only.
WINDOWS: tuple[Window, ...] = (
    Window("vulnerability", "world", "Vulnerabilities", 7, entity_type="Vulnerability"),
    Window("intrusion_set", "world", "Intrusion sets", 30, entity_type="Intrusion-Set"),
    Window("threat_actor_group", "world", "Threat actor groups", 30, entity_type="Threat-Actor-Group"),
    Window("threat_actor_individual", "world", "Threat actor individuals", 30, entity_type="Threat-Actor-Individual"),
    Window("campaign", "world", "Campaigns", 30, entity_type="Campaign"),
    Window("malware", "world", "Malware", 30, entity_type="Malware"),
    Window("user_account", "world", "Leaked user accounts", 30, entity_type="User-Account"),
    Window("email_addr", "world", "Leaked email addresses", 30, entity_type="Email-Addr"),
    Window("pir", "world", "PIR matches", 30),
    Window("third_party", "world", "Third-party and sub-processor events", 30),
    Window("aikido", "inside", "Aikido open issues", None),
    Window("github", "inside", "GitHub Dependabot alerts", None),
    Window(
        "gitlab", "inside", "GitLab dependency findings", None, windowed=False, note="Recorded by the GitLab asset sync"
    ),
    Window("openaev_findings", "inside", "Open findings OpenAEV reported on your assets", None),
    # The dialog's short line (a catalog key); the job reports the full reason from UNLISTED.
    Window("openaev", "inside", "OpenAEV simulation results", None, windowed=False, note="Delivered by event only"),
    Window("attack_surface", "pass", "Attack surface pass", None, windowed=False),
    Window("evidence_health", "pass", "Evidence health pass", None, windowed=False),
    # #3113: the inventory pass (#2642) runs on every resync, so the dialog lists it and may untick it.
    Window("inventory_staleness", "pass", "Inventory staleness pass", None, windowed=False),
)
_BY_KEY: dict[str, Window] = {w.key: w for w in WINDOWS}

#: The OpenCTI entity types the live listener reads as entities.
WORLD_TYPES: tuple[str, ...] = tuple(w.entity_type for w in WINDOWS if w.entity_type)
#: The listener object type of each OpenCTI entity type (``ctem_signal_listeners.LISTENERS``).
_STIX_TYPE: dict[str, str] = {
    "Threat-Actor-Individual": "threat-actor",
}

#: The routes no listing exists for, with the reason the job reports.
UNLISTED: dict[str, str] = {
    "gitlab": "GitLab dependency findings are recorded by the GitLab asset sync: run a sync of the GitLab source",
    "openaev": "Simulation results and score degradations are transitions: run a simulation to raise them again",
}


class WindowError(ValueError):
    """A resync window the server refuses."""


def default_windows() -> dict[str, int | None]:
    """Every windowed route with its default (``None``: no age limit)."""
    return {w.key: w.default for w in WINDOWS if w.windowed}


def describe_windows() -> list[dict[str, Any]]:
    """The routes as the purge dialog draws them: key, group, label, default, windowed, note.

    ``note`` is set on a route the resync does not read (:data:`UNLISTED`): the dialog shows
    it as a read-only line, never an editable window the server would ignore.
    """
    return [
        {
            "key": w.key,
            "group": w.group,
            "label": w.label,
            "default": w.default,
            "windowed": w.windowed,
            # Can be unticked in the dialog (#2745): every route the resync reads, and the passes.
            "selectable": w.key not in UNLISTED,
            "note": w.note or None,
        }
        for w in WINDOWS
    ]


def validate_windows(raw: dict[str, Any] | None) -> dict[str, int | None]:
    """The defaults overlaid with *raw*; :class:`WindowError` on an unknown route or a bad value.

    A world route takes a whole number of days from 1 to :data:`MAX_WINDOW_DAYS`; an
    inside route takes that or ``None`` (no age limit); a pass takes no window.
    """
    out = default_windows()
    for key, value in (raw or {}).items():
        window = _BY_KEY.get(key)
        if window is None:
            raise WindowError(f"unknown resync route: {key}")
        if not window.windowed:
            raise WindowError(f"{key} reads the current state and takes no window")
        if value is None:
            if window.group != "inside":
                raise WindowError(f"{key} needs a window in days")
            out[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_WINDOW_DAYS:
            raise WindowError(f"{key}: a whole number of days from 1 to {MAX_WINDOW_DAYS}")
        out[key] = value
    return out


def default_spans() -> dict[str, int | None]:
    """Every windowed route with its default window in hours (``None``: no age limit)."""
    return spans_from_days(default_windows())


def spans_from_days(windows: dict[str, int | None]) -> dict[str, int | None]:
    """Windows in days (:func:`validate_windows`) as the spans in hours the routes read."""
    return {key: None if days is None else days * 24 for key, days in windows.items()}


def plan(windows: dict[str, Any] | None = None, sources: dict[str, Any] | None = None) -> dict[str, Any]:
    """The resync plan of a purge (#2745): ``{windows, spans, skip}``; :class:`WindowError` on a bad entry.

    *windows* is the days-only payload (``resync_windows``, #2578), validated as before.
    *sources* is the per-source one (``resync_sources``): ``{route: {enabled, window, unit}}``,
    every field optional. ``enabled`` false leaves a windowed route or a pass out of the
    resync entirely (``skip``); ``window`` with ``unit`` (``days``, the default, or ``hours``)
    replaces the route's window; ``None`` is no age limit, for an inside route only. A route
    no listing exists for (:data:`UNLISTED`) takes no entry. ``spans`` holds every enabled
    windowed route in hours; ``windows`` keeps the days view for the routes set in days.
    """
    days = validate_windows(windows)
    spans = spans_from_days(days)
    skip: list[str] = []
    for key, raw in (sources or {}).items():
        window = _BY_KEY.get(key)
        if window is None or key in UNLISTED:
            raise WindowError(f"unknown resync route: {key}")
        if not isinstance(raw, dict) or set(raw) - {"enabled", "window", "unit"}:
            raise WindowError(f"{key}: expected {{enabled, window, unit}}")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise WindowError(f"{key}: enabled is true or false")
        if not enabled:
            skip.append(key)
            spans.pop(key, None)
            days.pop(key, None)
            continue
        if "window" not in raw and "unit" not in raw:
            continue
        if not window.windowed:
            raise WindowError(f"{key} reads the current state and takes no window")
        unit = raw.get("unit", "days")
        if unit not in UNITS:
            raise WindowError(f"{key}: the unit is days or hours")
        value = raw.get("window", days.get(key))
        if value is None:
            if window.group != "inside":
                raise WindowError(f"{key} needs a window")
            spans[key] = days[key] = None
            continue
        top = MAX_WINDOW_DAYS * 24 // UNITS[unit]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top:
            raise WindowError(f"{key}: a whole number of {unit} from 1 to {top}")
        spans[key] = value * UNITS[unit]
        if unit == "days":
            days[key] = value
        else:
            days.pop(key, None)
    return {"windows": days, "spans": spans, "skip": skip}


def _since(now: datetime, hours: int | None) -> datetime | None:
    return None if hours is None else now - timedelta(hours=hours)


_QUERY = """
query CtemResync($types: [String], $filters: FilterGroup, $first: Int, $after: ID) {
  stixCoreObjects(types: $types, filters: $filters, first: $first, after: $after, orderBy: updated_at, orderMode: desc) {
    edges { node {
      id entity_type standard_id
      ... on Vulnerability { name x_opencti_cvss_base_score x_opencti_epss_score x_opencti_cisa_kev }
      ... on IntrusionSet { name }
      ... on ThreatActor { name }
      ... on Campaign { name }
      ... on Malware { name }
      ... on UserAccount { account_login user_id display_name is_disabled }
      ... on EmailAddr { value }
    } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_PIRS = "query CtemResyncPirs { pirs(first: 100) { edges { node { id name } } } }"

_PIR_ENTITIES = """
query CtemResyncPir($pirId: ID!, $types: [String], $filters: FilterGroup, $first: Int, $after: ID) {
  stixDomainObjects(pirId: $pirId, types: $types, filters: $filters, first: $first, after: $after) {
    edges { node {
      id entity_type standard_id
      ... on Vulnerability { name x_opencti_cvss_base_score x_opencti_epss_score x_opencti_cisa_kev }
      ... on IntrusionSet { name }
      ... on ThreatActor { name }
      ... on Campaign { name }
      ... on Malware { name }
      pirInformation(pirId: $pirId) { pir_score }
    } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_REPORTS = """
query CtemResyncReports($filters: FilterGroup, $first: Int, $after: ID) {
  reports(filters: $filters, first: $first, after: $after, orderBy: updated_at, orderMode: desc) {
    edges { node { id standard_id name } }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def _filters(since: datetime | None, *extra: dict[str, Any]) -> dict[str, Any]:
    filters = list(extra)
    if since is not None:
        filters.append({"key": ["updated_at"], "values": [since.isoformat()], "operator": "gt"})
    return {"mode": "and", "filters": filters, "filterGroups": []}


def delivery(node: dict[str, Any], *, pir_id: str = "") -> dict[str, Any] | None:
    """The live listener's delivery for one OpenCTI entity, ``None`` for a type it does not read.

    With *pir_id*, the PIR playbook's delivery: the entity's PIR score rides in its
    OpenCTI extension and ``xtm_source`` names the playbook, so the listener reads
    the PIR match and computes its relevance floor as live.
    """
    from app.services.ctem_signal_listeners import OPENCTI_EXTENSION

    entity_type = str(node.get("entity_type") or "")
    if entity_type not in WORLD_TYPES or not node.get("id"):
        return None
    skipped = ("id", "entity_type", "standard_id", "pirInformation")
    data: dict[str, Any] = {k: v for k, v in node.items() if k not in skipped and v not in (None, "")}
    data["type"] = _STIX_TYPE.get(entity_type, entity_type.lower())
    data["id"] = node.get("standard_id") or node["id"]
    extension: dict[str, Any] = {"id": node["id"]}
    payload: dict[str, Any] = {"type": "update", "data": data}
    if pir_id:
        info = node.get("pirInformation") or {}
        info = info[0] if isinstance(info, list) and info else info
        score = info.get("pir_score") if isinstance(info, dict) else None
        if isinstance(score, int | float) and not isinstance(score, bool):
            extension["pir_information"] = [{"pir_id": pir_id, "pir_score": score}]
        payload["xtm_source"] = "pir_playbook"
    data["extensions"] = {OPENCTI_EXTENSION: extension}
    # #2815: no event message, the listener would copy it into the evidence or the label; a replay
    # records exactly what a live update without a message records.
    return payload


def _route(key: str, windows: dict[str, int | None]) -> dict[str, Any]:
    """A route's counts, with the window it read: *windows* are spans in hours (#2745)."""
    hours = windows.get(key)
    days = None if hours is None or hours % 24 else hours // 24
    return {"window_days": days, "window_hours": hours, "read": 0, "recorded": 0, "errors": []}


async def _enabled_sources(db: Any, provider: str, kind: str = "") -> list[Any]:
    """The enabled platform sources of *provider* (of *kind* when given), one per integration."""
    from app.models.ctem_signal_source import CtemSignalSource

    query = select(CtemSignalSource).where(CtemSignalSource.provider == provider)
    if kind:
        query = query.where(CtemSignalSource.kind == kind)
    seen: set[str] = set()
    out = []
    for row in (await db.execute(query)).scalars():
        if row.enabled and str(row.integration_id) not in seen:
            seen.add(str(row.integration_id))
            out.append(row)
    return out


async def _opencti_sources(db: Any) -> list[Any]:
    return await _enabled_sources(db, "opencti")


async def _opencti_connections(sessions: Any) -> tuple[list[Any], list[str]]:
    from app.services import opencti_trigger_provisioning as prov

    connections, errors = [], []
    async with sessions() as db:
        for row in await _opencti_sources(db):
            conn = await prov.integration_connection(db, str(row.integration_id), row.run_as_user_id)
            if isinstance(conn, str):
                errors.append(conn)
            else:
                connections.append(conn[0])
    return connections, errors


#: The one line a route reports when OpenCTI refused the token, whatever its long wording.
AUTH_REFUSED = "OpenCTI refused the integration's token (AUTH_REQUIRED): re-authorize the OpenCTI integration"


def _is_auth_refusal(err: str) -> bool:
    lowered = err.lower()
    return "auth_required" in lowered or "must be logged in" in lowered


def _route_error(err: str) -> str:
    """The error a route reports: :data:`AUTH_REFUSED` for a refused token, else the message, cut."""
    return AUTH_REFUSED if _is_auth_refusal(err) else f"OpenCTI: {err}"[:300]


async def _pages(gql: Any, query: str, variables: dict[str, Any], root: str, out: dict[str, Any]) -> Any:
    """Yield the nodes of *root*, page by page, up to :data:`MAX_PER_ROUTE`; an error lands in *out*."""
    after: str | None = None
    taken = 0
    while taken < MAX_PER_ROUTE:
        data, err = await gql(query, {**variables, "first": PAGE, "after": after})
        if err:
            out["errors"].append(_route_error(err))
            return
        block = (data or {}).get(root) or {}
        for edge in block.get("edges") or []:
            node = (edge or {}).get("node") or {}
            taken += 1
            yield node
        page = block.get("pageInfo") or {}
        if not page.get("hasNextPage") or not page.get("endCursor"):
            return
        after = page["endCursor"]
    out["capped"] = True


def listener_path(entity_type: str) -> str:
    """The trigger path the live OpenCTI listener records an *entity_type* delivery on, ``""`` for none."""
    from app.services.ctem_signal_listeners import LISTENERS

    kind = _STIX_TYPE.get(entity_type, entity_type.lower())
    return next((row.trigger_path for row in LISTENERS if row.provider == "opencti" and kind in row.object_types), "")


#: Why a world route reads nothing: the live listener's own source is off on its path.
LISTENER_OFF = "The OpenCTI listener source is off for this trigger path (Settings > Organization > signal sources)"


async def _excluded_listener_paths(sessions: Any) -> set[str]:
    """The trigger paths the OpenCTI listener source records nothing on in the current profile.

    ``note_event`` drops such a delivery without a word, so a route read on one would
    say N read, 0 recorded with no reason; the resync skips it and says why instead.
    """
    from app.services.ctem_signal_sources import (PATH_SOURCES,
                                                  excluded_sources,
                                                  is_excluded)
    from app.services.organizations import get_primary

    try:
        async with sessions() as db:
            primary = await get_primary(db)
            if primary is None:
                return set()
            excluded = await excluded_sources(db, primary.id)
    except Exception:  # an unreadable profile never stops the resync; the recording point still decides
        logger.info("CTEM resync: signal source exclusions not read", exc_info=True)
        return set()
    return {path for path in PATH_SOURCES if is_excluded(excluded, path, "opencti", "listener")}


async def resync_world(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
    on_route: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Each OpenCTI entity type with its own window and cap, from every enabled OpenCTI source.

    A route whose trigger path has the OpenCTI listener source switched off is skipped
    with that reason. A connection whose token OpenCTI refuses is not asked again on the
    later routes: each says :data:`AUTH_REFUSED` once. *on_route* is awaited with each
    route's key and counts the moment that route ends, skipped ones included (#2996).
    """
    from app.services.ctem_signal_listeners import note_event

    notify = note or note_event
    windows = windows or default_spans()
    at = now or datetime.now(UTC)
    off_paths = await _excluded_listener_paths(sessions)
    connections, errors = await _opencti_connections(sessions)
    refused: set[int] = set()
    routes: dict[str, dict[str, Any]] = {}
    for window in WINDOWS:
        if not window.entity_type:
            continue
        out = routes[window.key] = _route(window.key, windows)
        # #4290: the world routes run one after the other in this task; each read counts on its own.
        _ROUTE.set(window.key)
        if window.key not in windows:
            # Unticked in the purge dialog (#2745): not queried at all.
            out["skipped"] = NOT_SELECTED
        elif listener_path(window.entity_type) in off_paths:
            out["skipped"] = LISTENER_OFF
        else:
            out["errors"] += errors
            variables = {"types": [window.entity_type], "filters": _filters(_since(at, windows.get(window.key)))}
            for index, gql in enumerate(connections):
                if index in refused:
                    if AUTH_REFUSED not in out["errors"]:
                        out["errors"].append(AUTH_REFUSED)
                    continue
                seen = len(out["errors"])
                # #3139: the entities are gated concurrently, within the resync's one bound.
                async with _Batch() as batch:
                    async for node in _pages(gql, _QUERY, variables, "stixCoreObjects", out):
                        payload = delivery(node)
                        if payload is None:
                            continue
                        out["read"] += 1
                        await _tick()
                        call = functools.partial(notify, "opencti", "update", payload, verified=True)
                        await batch.add(f"opencti:{node['id']}", out, call)
                if AUTH_REFUSED in out["errors"][seen:]:
                    refused.add(index)
        if on_route is not None:
            # #2996: each route reports as it ends, never all eight after the last one.
            await on_route(window.key, out)
    return routes


async def _pir_scope(sessions: Any) -> dict[str, int]:
    """The PIRs the live PIR playbooks listen to, each with its own minimum score (#2436, #2435).

    The union of :func:`ctem_platform_sources.pir_path_selections` over the PIR
    paths; a PIR's minimum is its Intelligence policy row's, 1 otherwise, as the
    provisioning reads it.
    """
    from app.models.organization_pir import OrganizationPir
    from app.services.ctem_platform_sources import pir_path_selections
    from sqlalchemy import select

    async with sessions() as db:
        selected = {pid for ids in (await pir_path_selections(db)).values() for pid in ids}
        rows = (await db.execute(select(OrganizationPir).where(OrganizationPir.enabled.is_(True)))).scalars().all()
    minimums = {r.pir_id: int(r.min_score) for r in rows}
    return {pid: minimums.get(pid, 1) for pid in selected}


def _pir_score(node: dict[str, Any]) -> float | None:
    info = node.get("pirInformation") or {}
    info = info[0] if isinstance(info, list) and info else info
    score = info.get("pir_score") if isinstance(info, dict) else None
    return float(score) if isinstance(score, int | float) and not isinstance(score, bool) else None


async def resync_pir(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """The entities flagged in each PIR the playbooks listen to, at or above that PIR's minimum score.

    Delivered as the PIR playbook delivers them. A PIR switched off, not selected
    for any PIR path, or a match below its PIR's minimum is never delivered live,
    so the resync leaves it too (``below_minimum`` counts the latter).
    """
    from app.integrations.providers.opencti.pir import \
        _build_pir_context_filters
    from app.services.ctem_signal_listeners import note_event
    from app.services.ctem_signal_sources import PIR_PATHS

    notify = note or note_event
    windows = windows or default_spans()
    out = _route("pir", windows)
    out["below_minimum"] = 0
    try:
        scope_by_pir = await _pir_scope(sessions)
    except Exception as exc:  # one route's failure is reported, the resync goes on
        out["errors"].append(f"PIR selection: {type(exc).__name__}"[:300])
        return out
    if not scope_by_pir:
        out["skipped"] = "no enabled PIR is selected for a PIR path (Settings > Organization)"
        return out
    since = _since(now or datetime.now(UTC), windows.get("pir"))
    types = sorted({t for entity_types in PIR_PATHS.values() for t in entity_types})
    connections, errors = await _opencti_connections(sessions)
    out["errors"] += errors
    for gql in connections:
        data, err = await gql(_PIRS, {})
        if err:
            out["errors"].append(AUTH_REFUSED if _is_auth_refusal(err) else f"OpenCTI PIRs: {err}"[:300])
            continue
        pirs = [((e or {}).get("node") or {}).get("id") for e in ((data or {}).get("pirs") or {}).get("edges") or []]
        for pir_id in [p for p in pirs if p in scope_by_pir]:
            minimum = scope_by_pir[pir_id]
            scope = _filters(since) if since is not None else None
            variables = {"pirId": pir_id, "types": types, "filters": _build_pir_context_filters(pir_id, scope)}
            async with _Batch() as batch:
                async for node in _pages(gql, _PIR_ENTITIES, variables, "stixDomainObjects", out):
                    score = _pir_score(node)
                    if score is None or score < minimum:
                        out["below_minimum"] += 1
                        continue
                    payload = delivery(node, pir_id=pir_id)
                    if payload is None:
                        continue
                    out["read"] += 1
                    await _tick()
                    call = functools.partial(notify, "opencti", "update", payload, verified=True)
                    # The entity's own key: its type route never gates it at the same time (#3139).
                    await batch.add(f"opencti:{node['id']}", out, call)
    return out


async def resync_third_party(
    sessions: Any,
    *,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """Path 11: the reports naming a tracked organization's OpenCTI identity, one signal per organization."""
    from app.services.ctem_signal_listeners import (OPENCTI_EXTENSION,
                                                    note_tracked_organizations)
    from app.services.organizations import list_organizations

    notify = note or note_tracked_organizations
    windows = windows or default_spans()
    out = _route("third_party", windows)
    since = _since(now or datetime.now(UTC), windows.get("third_party"))
    async with sessions() as db:
        tracked = [
            (str(o.id), o.opencti_organization_id)
            for o in await list_organizations(db)
            if o.role != "primary" and o.opencti_organization_id
        ]
    if not tracked:
        out["skipped"] = "no tracked organization is linked to an OpenCTI organization"
        return out
    connections, errors = await _opencti_connections(sessions)
    out["errors"] += errors
    for gql in connections:
        for org_id, opencti_id in tracked:
            named = {"key": ["objects"], "values": [opencti_id], "operator": "eq"}
            variables = {"filters": _filters(since, named)}
            async with _Batch() as batch:
                async for node in _pages(gql, _REPORTS, variables, "reports", out):
                    if not node.get("id"):
                        continue
                    out["read"] += 1
                    await _tick()
                    data = {
                        "type": "report",
                        "id": node.get("standard_id") or node["id"],
                        "name": node.get("name") or "",
                        "extensions": {OPENCTI_EXTENSION: {"id": node["id"]}},
                    }
                    call = functools.partial(notify, {"type": "update", "data": data}, [org_id], verified=True)
                    await batch.add(f"report:{node['id']}:{org_id}", out, call)
    return out


def _issue_time(item: dict[str, Any], keys: tuple[str, ...]) -> datetime | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str) and value:
            try:
                when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            return when if when.tzinfo else when.replace(tzinfo=UTC)
    return None


def _in_window(item: dict[str, Any], since: datetime | None, keys: tuple[str, ...]) -> bool:
    if since is None:
        return True
    when = _issue_time(item, keys)
    return when is None or when >= since


async def _integrations(sessions: Any, provider: str, actor_id: Any) -> list[Any]:
    """The *provider* integrations the administrator who started the purge may see (none without one)."""
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration

    if actor_id is None:
        return []
    async with sessions() as db:
        query = select(Integration).where(
            Integration.provider == provider, await integration_visible_filter(db, actor_id)
        )
        return list((await db.execute(query)).scalars())


#: Whose credential the credential-bound routes (GitHub, Aikido, OpenAEV findings) read with
#: (#3157, #3196): named in their errors.
PURGE_STARTER_CREDENTIAL = "the purge starter's credential"


def _label(provider: str, integration: Any) -> str:
    """*provider* and the integration's name, the name left out when it is the provider's (#3157)."""
    name = str(getattr(integration, "name", "") or "").strip()
    return provider if not name or name.casefold() == provider.casefold() else f"{provider} {name}"


async def _credential(sessions: Any, integration: Any, provider: str, actor_id: Any) -> tuple[Any, str | None]:
    """The token holder agents use for the purge's administrator on *integration*, and its token.

    ``integration_user_credentials.resolve_token_holder`` as the tool build does (#3157): on a
    ``per_user`` integration the administrator's own connected account, never the row's
    stored token; ``(None, None)`` when they hold none.
    """
    from app.services.integration_tools import _get_token
    from app.services.integration_user_credentials import resolve_token_holder

    async with sessions() as db:
        holder = await resolve_token_holder(db, integration, actor_id)
        if holder is None:
            return None, None
        token = await _get_token(db, str(integration.id), provider, user_id=str(actor_id), integ=holder)
    return holder, token


async def _token(sessions: Any, integration: Any, provider: str, actor_id: Any) -> str | None:
    """A token for the purge's administrator on one integration *integrations* returned to them."""
    return (await _credential(sessions, integration, provider, actor_id))[1]


async def openaev_connection(sessions: Any, integration_id: str, actor_id: Any) -> tuple[str, Any] | None:
    """The base URL and headers of one OpenAEV integration with the purge starter's credential (#3196).

    The same holder and token agents use for the purge's administrator (:func:`_credential`):
    on a platform-managed integration a JWT minted for them, never for the row's owner.
    ``None`` when there is no starter, the integration is not visible to them or no token resolves.
    """
    from app.api.v1.helpers import integration_visible_filter
    from app.integrations.providers.openaev._common import _headers
    from app.models.integration import Integration

    if actor_id is None:
        return None
    try:
        wanted = uuid.UUID(str(integration_id))
    except ValueError:
        return None
    async with sessions() as db:
        query = select(Integration).where(
            Integration.id == wanted,
            Integration.provider == "openaev",
            await integration_visible_filter(db, actor_id),
        )
        integration = (await db.execute(query)).scalars().first()
    if integration is None:
        return None
    token = await _token(sessions, integration, "openaev", actor_id)
    if not token or "||" not in str(token):
        return None
    base_url, _, api_token = str(token).partition("||")
    return base_url.strip().rstrip("/"), _headers(api_token.strip())


async def resync_aikido(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Paths 3 and 10: the open issues of every Aikido integration, as their ``issue.open.created`` delivery."""
    from app.integrations.providers.aikido._client import (AikidoClient,
                                                           parse_aikido_token)
    from app.services.ctem_signal_listeners import note_event

    notify = note or note_event
    windows = windows or default_spans()
    out = _route("aikido", windows)
    since = _since(now or datetime.now(UTC), windows.get("aikido"))
    integrations = await _integrations(sessions, "aikido", actor_id)
    if not integrations:
        out["skipped"] = "no Aikido integration is visible to the administrator who started the purge"
        return out
    for integration in integrations:
        token = await _token(sessions, integration, "aikido", actor_id)
        if not token:
            out["errors"].append(f"{_label('Aikido', integration)}: no credential ({PURGE_STARTER_CREDENTIAL})")
            continue
        client = AikidoClient(parse_aikido_token(token))
        resp, err = await client.request(
            "GET", "/issues/export", "export the open issues", params={"filter_status": "open", "format": "json"}
        )
        if err or resp is None:
            out["errors"].append(
                f"{_label('Aikido', integration)}: {err or 'no answer'} ({PURGE_STARTER_CREDENTIAL})"[:300]
            )
            continue
        issues = resp.data if isinstance(resp.data, list) else []
        async with _Batch() as batch:
            for issue in issues[:MAX_PER_ROUTE]:
                if not isinstance(issue, dict) or not _in_window(
                    issue, since, ("first_detected_at", "created_at", "detected_at")
                ):
                    continue
                out["read"] += 1
                await _tick()
                payload = {"event_type": "issue.open.created", "payload": issue}
                # #3040: each Aikido integration's issues are attributed to it, as its live deliveries are.
                call = functools.partial(
                    notify,
                    "aikido",
                    "issue_open_created",
                    payload,
                    verified=True,
                    integration_id=str(integration.id),
                )
                await batch.add(f"aikido:{issue.get('id') or ''}", out, call)
    return out


async def github_organizations(integration: Any) -> list[str]:
    """The organization logins a GitHub token holder records installations on, read per installation.

    Each installation's login and account type are read together (the binding metadata
    sorts the two lists apart, so pairing them would mismatch); ``[]`` on any read failure.
    The column may hold vault references, so it is read through ``reveal_json_field``; a
    person's own credential (``per_user``) reads its account's extra, as the OAuth callback
    writes it (#3157).
    """
    from app.services.integration_user_credentials import (account_extra,
                                                           is_user_credential)
    from app.services.vault import reveal_json_field

    if not getattr(integration, "extra_config_enc", None):
        return []
    try:
        if is_user_credential(integration):
            extra = account_extra(integration)
        else:
            extra = await reveal_json_field(integration, "extra_config_enc")
        installs = (extra.get("installations") if isinstance(extra, dict) else None) or []
    except Exception:
        logger.info("CTEM resync: GitHub installations not read", exc_info=True)
        return []
    logins = [
        str(inst.get("account_login") or "").strip()
        for inst in installs
        if isinstance(inst, dict) and str(inst.get("account_type") or "").lower() == "organization"
    ]
    return list(dict.fromkeys(login for login in logins if login))


#: Pages of ``GET /user/installations`` or ``GET /user/orgs`` the GitHub route reads at most.
_ORG_PAGES = 10


async def _github_pages(client: Any, url: str, token: str, action: str) -> tuple[list[Any] | None, str | None]:
    """Every page of a GitHub list (bounded), or ``(None, error)`` when the first page is refused."""
    from app.integrations.providers.github._common import (_PROVIDER, _headers,
                                                           safe_request)

    items: list[Any] = []
    next_url: str | None = f"{url}?per_page=100"
    for _ in range(_ORG_PAGES):
        if not next_url:
            break
        resp, err = await safe_request(client, "get", next_url, _PROVIDER, action, headers=_headers(token))
        if err or resp is None:
            if not items:
                return None, err or "no answer"
            break
        body = resp.json()
        page = body.get("installations") if isinstance(body, dict) else body
        if not isinstance(page, list):
            return (items, None) if items else (None, "an unexpected answer")
        items.extend(page)
        next_url = (getattr(resp, "links", None) or {}).get("next", {}).get("url")
    return items, None


async def token_organizations(client: Any, token: str) -> tuple[list[str], str, str | None]:
    """The organization logins *token* reaches, the sources asked, and the read error (#3157).

    As the agents' ``list_github_organizations`` tool: the organizations of the GitHub App
    installations the token sees (``GET /user/installations``, account type
    ``Organization``), else, for a token outside a GitHub App or one that sees none, its
    organizations (``GET /user/orgs``). The error is set only when no source answered.
    """
    from app.integrations.providers.github._common import _BASE_URL

    asked = ["GET /user/installations"]
    installs, err = await _github_pages(client, f"{_BASE_URL}/user/installations", token, "list installations")
    logins = [
        str((inst.get("account") or {}).get("login") or "").strip()
        for inst in installs or []
        if isinstance(inst, dict) and str((inst.get("account") or {}).get("type") or "").lower() == "organization"
    ]
    found = list(dict.fromkeys(login for login in logins if login))
    if found:
        return found, asked[0], None
    asked.append("GET /user/orgs")
    orgs, org_err = await _github_pages(client, f"{_BASE_URL}/user/orgs", token, "list organizations")
    if orgs is None and installs is None:
        return [], " and ".join(asked), str(org_err or err)
    logins = [str(org.get("login") or "").strip() for org in orgs or [] if isinstance(org, dict)]
    return list(dict.fromkeys(login for login in logins if login)), " and ".join(asked), None


#: Where the GitHub route's targets came from (#3193): the integration's managed webhooks, the
#: holder's recorded installations, or the organizations its token reaches (only when neither).
SCOPE_WEBHOOKS = "webhooks"
SCOPE_INSTALLATIONS = "installations"
SCOPE_TOKEN = "token"  # noqa: S105 - a scope name, not a secret


async def github_webhook_targets(integration: Any) -> list[str]:
    """The organizations and repositories the integration's managed webhooks listen on (#3193).

    ``extra_config["managed_webhooks"]`` as ``integration_github_webhooks`` writes it: an
    organization webhook (``org`` true) gives its login, a repository webhook ``owner/name``.
    Every managed webhook delivers to ``note_event`` with this integration's id, whatever its
    target, so each one is a live scope. ``[]`` when none is recorded or on a read failure.
    """
    from app.services.vault import reveal_json_field

    if not getattr(integration, "extra_config_enc", None):
        return []
    try:
        extra = await reveal_json_field(integration, "extra_config_enc")
        hooks = (extra.get("managed_webhooks") if isinstance(extra, dict) else None) or []
    except Exception:
        logger.info("CTEM resync: GitHub managed webhooks not read", exc_info=True)
        return []
    targets = [str(hook.get("repo") or "").strip().strip("/") for hook in hooks if isinstance(hook, dict)]
    return list(dict.fromkeys(target for target in targets if target))


def alerts_path(target: str) -> str:
    """The Dependabot alerts path of one target: ``owner/name`` a repository, else an organization."""
    return f"/repos/{target}/dependabot/alerts" if "/" in target else f"/orgs/{target}/dependabot/alerts"


async def github_targets(
    sessions: Any, integration: Any, actor_id: Any, client: Any
) -> tuple[str | None, list[str], str | None, str | None]:
    """The token, the targets, the error when there is nothing to read, and the scope of one integration.

    A target is an organization login or an ``owner/name`` repository. The scope of a replay
    is the scope of live intake (#3193): the integration's managed webhooks first, else the
    holder's recorded installations, else, only when it has neither, the organizations the
    token of the holder the agents use for the purge's administrator reaches (#3157).
    """
    label = _label("GitHub", integration)
    holder, token = await _credential(sessions, integration, "github", actor_id)
    if not token:
        return None, [], f"{label}: no credential ({PURGE_STARTER_CREDENTIAL})", None
    targets = await github_webhook_targets(integration)
    if targets:
        return token, targets, None, SCOPE_WEBHOOKS
    logins = await github_organizations(holder)
    if logins:
        return token, logins, None, SCOPE_INSTALLATIONS
    logins, asked, err = await token_organizations(client, token)
    if logins:
        return token, logins, None, SCOPE_TOKEN
    if err:
        return (
            None,
            [],
            f"{label}: the token's organizations were not read ({asked}: {err}; {PURGE_STARTER_CREDENTIAL})"[:300],
            SCOPE_TOKEN,
        )
    return (
        None,
        [],
        f"{label}: no webhook, no organization recorded and the token reaches no organization "
        f"(asked {asked}; {PURGE_STARTER_CREDENTIAL})",
        SCOPE_TOKEN,
    )


async def resync_github(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Path 3: the open Dependabot alerts of each target an integration listens on (#3193).

    The targets and their scope (:func:`github_targets`) are reported in ``targets`` and
    ``scope``; every replayed delivery is marked a replay (``replay=True``) so its signal does
    not read as a live delivery, the listener's source key kept for the exclusions.
    """
    from app.core.egress import egress_client
    from app.integrations.providers.github._common import (_BASE_URL,
                                                           _PROVIDER, _headers,
                                                           safe_request)
    from app.services.ctem_signal_listeners import note_event

    notify = note or note_event
    windows = windows or default_spans()
    out = _route("github", windows)
    since = _since(now or datetime.now(UTC), windows.get("github"))
    integrations = await _integrations(sessions, "github", actor_id)
    if not integrations:
        out["skipped"] = "no GitHub integration is visible to the administrator who started the purge"
        return out
    out["targets"] = []
    scopes: list[str] = []
    for integration in integrations:
        async with egress_client(timeout=30) as client:
            token, logins, problem, scope = await github_targets(sessions, integration, actor_id, client)
            if scope and scope not in scopes:
                scopes.append(scope)
                out["scope"] = ", ".join(scopes)
            if problem or not token:
                out["errors"].append(problem or f"{_label('GitHub', integration)}: no credential")
                continue
            for login in logins:
                if login not in out["targets"]:
                    out["targets"].append(login)
                url: str | None = f"{_BASE_URL}{alerts_path(login)}?state=open&per_page=100"
                while url and out["read"] < MAX_PER_ROUTE:
                    resp, err = await safe_request(
                        client, "get", url, _PROVIDER, f"list the Dependabot alerts of {login}", headers=_headers(token)
                    )
                    if err or resp is None:
                        out["errors"].append(
                            f"{_label('GitHub', integration)}, {login}: {err or 'no answer'} "
                            f"({PURGE_STARTER_CREDENTIAL})"[:300]
                        )
                        break
                    async with _Batch() as batch:
                        for alert in resp.json() or []:
                            if not isinstance(alert, dict) or not _in_window(alert, since, ("created_at",)):
                                continue
                            out["read"] += 1
                            await _tick()
                            repository = alert.get("repository") or {}
                            payload = {"action": "reopened", "alert": alert, "repository": repository}
                            call = functools.partial(
                                notify,
                                "github",
                                "dependabot_alert.reopened",
                                payload,
                                verified=True,
                                integration_id=str(integration.id),
                                replay=True,
                            )
                            subject = f"github:{(repository or {}).get('id') or ''}:{alert.get('number') or ''}"
                            await batch.add(subject, out, call)
                    url = (getattr(resp, "links", None) or {}).get("next", {}).get("url")
    return out


#: Why the OpenAEV findings route reads nothing: its source is off on path 5 (off by default, #2436).
OPENAEV_FINDINGS_OFF = (
    "The OpenAEV source 'A finding is created on one of your assets' is off for new exposures "
    "(Settings > Organization > signal sources)"
)
#: Only the findings still open at source (``finding_status`` is queryable on the search).
_OPEN_FINDING = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}
#: Findings per search page.
_FINDINGS_PAGE = 200


async def _openaev_findings_excluded(sessions: Any) -> bool:
    """Whether the ``finding_created`` listener source is off on path 5 in the current profile."""
    from app.services.ctem_signal_sources import excluded_sources, is_excluded
    from app.services.organizations import get_primary

    try:
        async with sessions() as db:
            primary = await get_primary(db)
            if primary is None:
                return False
            excluded = await excluded_sources(db, primary.id)
    except Exception:  # an unreadable profile never stops the resync; the recording point still decides
        logger.info("CTEM resync: signal source exclusions not read", exc_info=True)
        return False
    return is_excluded(excluded, "new_exposure", "openaev", "listener", "finding_created")


def finding_delivery(raw: dict[str, Any], base_url: str, source: str = "") -> dict[str, Any] | None:
    """The provisioned ``finding_created`` trigger's normalized delivery for one search row.

    The ``_openaev_event`` shape ``webhooks._normalize_openaev_payload`` writes, so the
    listener keys the signal on the finding id as live intake does (a second resync
    adds nothing). ``None`` for a row without an id. #4557: *source* is the injector type of
    the row's inject (a Censys or Shodan finding is passive by its source contract).
    """
    from app.integrations.providers.openaev._common import (
        finding_with_source, parse_finding)
    from app.services.ctem_signal_listeners import finding_label, finding_meta

    finding = parse_finding(raw)
    if finding is None:
        return None
    finding = finding_with_source(finding, source)
    meta = {
        "event_type": "finding_created",
        "operation": "CREATE",
        "resource_type": "FINDING",
        "resource_id": finding.id,
        "message": finding_label(finding.type, finding.value, finding.asset_labels, finding.name),
        # #3208: the type, value and assets as fields, so the scope gate matches the inventory on them.
        **finding_meta(finding),
    }
    # #2815: no trigger name either: nothing of the replay reaches what a reader sees.
    if base_url:
        meta["platform_url"] = base_url.rstrip("/")
    return {"_openaev_event": meta}


async def _integration_names(sessions: Any, ids: Collection[Any]) -> dict[str, str]:
    """The names of the integrations *ids*, by id; ``{}`` when unread (an error then names none)."""
    from app.models.integration import Integration

    wanted = []
    for value in ids:
        try:
            wanted.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    if not wanted:
        return {}
    try:
        async with sessions() as db:
            rows = (await db.execute(select(Integration.id, Integration.name).where(Integration.id.in_(wanted)))).all()
    except Exception:
        logger.info("CTEM resync: integration names not read", exc_info=True)
        return {}
    return {str(row[0]): str(row[1] or "") for row in rows}


def openaev_error(label: str, err: str) -> str:
    """One OpenAEV route error naming the integration and the purge starter's credential (#3157, #3196).

    A refused token (401) says OpenAEV did not accept the purge starter: on a platform-managed
    integration that is a starter with no OpenAEV user of their email; nothing is to re-authorize.
    """
    lowered = err.lower()
    if any(word in lowered for word in ("401", "unauthorized", "authentication failed", "expired", "revoked")):
        return (
            f"{label}: OpenAEV refused the purge starter's token (no OpenAEV user for them, "
            f"or a stored token no longer valid) ({PURGE_STARTER_CREDENTIAL})"
        )
    return f"{label}: {err} ({PURGE_STARTER_CREDENTIAL})"[:300]


async def _inject_source(
    request: Callable[..., Awaitable[Any]], base_url: str, headers: Any, inject_id: str | None, known: dict[str, str]
) -> str:
    """#4557: the injector type of *inject_id* (``GET /api/injects/{id}``), cached in *known*; ``""`` when unread."""
    from app.integrations.providers.openaev._common import inject_source

    if not inject_id:
        return ""
    if inject_id not in known:
        resp, err = await request(base_url, headers, "get", f"/api/injects/{inject_id}", "read the inject")
        try:
            known[inject_id] = "" if err or resp is None else inject_source(resp.json())
        except ValueError:
            known[inject_id] = ""
    return known[inject_id]


async def resync_openaev_findings(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
    connect: Callable[[str], Awaitable[Any]] | None = None,
    api: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Path 5 (#2641, #2643): the open findings of every enabled OpenAEV listener source.

    Read through ``POST /api/findings/search`` page by page up to :data:`MAX_PER_ROUTE`,
    with the purge starter's credential (:func:`openaev_connection`, as the GitHub and Aikido
    routes, #3196), each delivered to ``note_event`` as the provisioned ``finding_created`` trigger. Skipped
    with its reason when that source is off on path 5; a refused read is one error line
    for its integration, the other integrations and routes go on.
    """
    from app.integrations.providers.openaev._common import (_api, _search_body,
                                                            parse_finding)
    from app.services.ctem_signal_listeners import note_event

    notify = note or note_event
    open_connection = connect or functools.partial(openaev_connection, sessions, actor_id=actor_id)
    request = api or _api
    windows = windows or default_spans()
    out = _route("openaev_findings", windows)
    if await _openaev_findings_excluded(sessions):
        out["skipped"] = OPENAEV_FINDINGS_OFF
        return out
    async with sessions() as db:
        sources = await _enabled_sources(db, "openaev", "listener")
    if not sources:
        out["skipped"] = "no OpenAEV listener source is switched on (Settings > Organization > signal sources)"
        return out
    since = _since(now or datetime.now(UTC), windows.get("openaev_findings"))
    filters: list[dict[str, Any]] = [_OPEN_FINDING]
    if since is not None:
        stamp = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        filters.append({"key": "finding_updated_at", "mode": "and", "operator": "gte", "values": [stamp]})
    group = {"mode": "and", "filters": filters}
    names = await _integration_names(sessions, [source.integration_id for source in sources])
    for source in sources:
        label = _label("OpenAEV", SimpleNamespace(name=names.get(str(source.integration_id)) or source.integration_id))
        connection = await open_connection(str(source.integration_id))
        if connection is None:
            out["errors"].append(f"{label}: no credential ({PURGE_STARTER_CREDENTIAL})")
            continue
        base_url, headers = connection
        # #4557: the injector type of each inject, read once per integration and pass.
        known: dict[str, str] = {}
        page = 0
        while out["read"] < MAX_PER_ROUTE:
            resp, err = await request(
                base_url,
                headers,
                "post",
                "/api/findings/search",
                "search the open findings",
                json=_search_body(page=page, size=_FINDINGS_PAGE, filter_group=group),
                retry_transient=True,
            )
            if err or resp is None:
                out["errors"].append(openaev_error(label, err or "no answer"))
                break
            body = resp.json() or {}
            content = [f for f in body.get("content") or [] if isinstance(f, dict)]
            async with _Batch() as batch:
                for raw in content:
                    parsed = parse_finding(raw)
                    source = await _inject_source(
                        request, base_url, headers, parsed.inject_id if parsed else None, known
                    )
                    payload = finding_delivery(raw, base_url, source)
                    if payload is None:
                        continue
                    out["read"] += 1
                    await _tick()
                    call = functools.partial(notify, "openaev", "finding_created", payload, verified=True)
                    await batch.add(f"openaev:{payload['_openaev_event']['resource_id']}", out, call)
                    if out["read"] >= MAX_PER_ROUTE:
                        out["capped"] = True
                        break
            page += 1
            if not content or page >= int(body.get("totalPages") or 0):
                break
    return out


def pass_outcome(result: Any) -> dict[str, Any]:
    """A pass's answer as the job reports it: its counts, or why it raised nothing."""
    if result is None:
        return {"recorded": 0, "skipped": "off in the profile, or no owned domain or range to read"}
    if not isinstance(result, dict):
        return {"recorded": 0}
    out = dict(result)
    out.setdefault("recorded", 0)
    if not out.get("skipped") and not out.get("error") and not out["recorded"]:
        out["note"] = "the pass ran and found no difference to raise"
    return out


#: How long the credential preflight of the resync routes may take, in seconds (#3157).
PREFLIGHT_SECONDS = 30.0


async def preflight(
    sessions: Any,
    *,
    actor_id: Any = None,
    skip: Collection[str] = (),
    connect: Callable[[str], Awaitable[Any]] | None = None,
    api: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, str]:
    """Whether each credential-bound route can read, before the delete step (#3157): ``{route: ok | why}``.

    The GitHub route: a token for the purge's administrator and a target to read
    (:func:`github_targets`); the Aikido route: a token for them; the OpenAEV findings route:
    their token answers a one-row search (#3196). A route with nothing to read
    (no integration, source off) or unticked is left out. Never raises and never refuses
    the purge: the result is written in the job status for the operator.
    """
    from app.core.egress import egress_client
    from app.integrations.providers.openaev._common import _api, _search_body

    out: dict[str, str] = {}
    skipped = set(skip)

    def _verdict(found: list[str]) -> str:
        problems = [p for p in found if p != "ok"]
        return "; ".join(problems)[:600] if problems else "ok"

    async def _github() -> None:
        found = []
        for integration in await _integrations(sessions, "github", actor_id):
            async with egress_client(timeout=15) as client:
                problem = (await github_targets(sessions, integration, actor_id, client))[2]
            found.append(problem or "ok")
        if found:
            out["github"] = _verdict(found)

    async def _aikido() -> None:
        found = []
        for integration in await _integrations(sessions, "aikido", actor_id):
            token = await _token(sessions, integration, "aikido", actor_id)
            found.append(
                "ok" if token else f"{_label('Aikido', integration)}: no credential ({PURGE_STARTER_CREDENTIAL})"
            )
        if found:
            out["aikido"] = _verdict(found)

    async def _openaev() -> None:
        if await _openaev_findings_excluded(sessions):
            return
        async with sessions() as db:
            sources = await _enabled_sources(db, "openaev", "listener")
        names = await _integration_names(sessions, [source.integration_id for source in sources])
        found = []
        for source in sources:
            label = _label(
                "OpenAEV", SimpleNamespace(name=names.get(str(source.integration_id)) or source.integration_id)
            )
            if connect is not None:
                connection = await connect(str(source.integration_id))
            else:
                connection = await openaev_connection(sessions, str(source.integration_id), actor_id)
            if connection is None:
                found.append(f"{label}: no credential ({PURGE_STARTER_CREDENTIAL})")
                continue
            base_url, headers = connection
            resp, err = await (api or _api)(
                base_url,
                headers,
                "post",
                "/api/findings/search",
                "check the purge starter's token",
                json=_search_body(page=0, size=1, filter_group={"mode": "and", "filters": [_OPEN_FINDING]}),
            )
            found.append(openaev_error(label, err or "no answer") if err or resp is None else "ok")
        if found:
            out["openaev_findings"] = _verdict(found)

    for route, check in (("github", _github), ("aikido", _aikido), ("openaev_findings", _openaev)):
        if route in skipped:
            continue
        try:
            await asyncio.wait_for(check(), timeout=PREFLIGHT_SECONDS)
        except TimeoutError:
            out[route] = f"not checked: no answer within {int(PREFLIGHT_SECONDS)} s"
        except Exception as exc:  # a preflight never stops the purge
            logger.info("CTEM resync preflight: %s not checked", route, exc_info=True)
            out[route] = f"not checked: {type(exc).__name__}"
    return out


async def resync_passes(sessions: Any, *, skip: Collection[str] = ()) -> dict[str, Any]:
    """The attack surface (paths 5, 6, 7), evidence health (9, 12) and inventory (6, #2642) passes, once each, now.

    A pass named in *skip* (unticked in the purge dialog, #2745) does not run.
    """
    from app.services import (ctem_attack_surface, ctem_evidence_health,
                              ctem_inventory_staleness)
    from app.services.ctem_pass_runs import triggered_by

    out: dict[str, Any] = {}
    for name, module in (
        ("attack_surface", ctem_attack_surface),
        ("evidence_health", ctem_evidence_health),
        ("inventory_staleness", ctem_inventory_staleness),
    ):
        if name in skip:
            out[name] = {"recorded": 0, "skipped": NOT_SELECTED}
            continue
        await module.release_pass_slot()
        async with sessions() as db:
            try:
                # #3059: the pass's kept run says it was started by the purge resync.
                with triggered_by("purge_resync"):
                    outcome = await module.scheduled_pass(db)
                out[name] = pass_outcome(outcome)
            except Exception as exc:
                await db.rollback()
                logger.warning("CTEM resync: the %s pass failed", name, exc_info=True)
                out[name] = {"recorded": 0, "error": f"{type(exc).__name__}: {exc}"[:300]}
    return out


async def reraise_held(sessions: Any) -> dict[str, Any]:
    """Step 3's first move (#2634): what the last committed attack surface pass held when the purge deleted it,
    raised again at once from the stored baseline, dated now. The pass itself runs only after every route
    (``resync_passes``), possibly 30 minutes later, and diffs against the pre-purge pass: without this, paths 5
    and 7 stay empty meanwhile and after. The counts per path; never raises (an ``error`` instead)."""
    from app.services import ctem_attack_surface, ctem_case_loop

    try:
        async with sessions() as db:
            held = await ctem_attack_surface.reraise_held(db)
            await db.commit()
    except Exception as exc:
        logger.warning("CTEM resync: the held attack surface signals were not raised again", exc_info=True)
        return {"recorded": 0, "error": f"{type(exc).__name__}: {exc}"[:300]}
    if not held:
        return {"recorded": 0, "note": "the attack surface pass is off"}
    await ctem_case_loop.publish_pending(held["pending"])
    counts: dict[str, Any] = held["counts"]
    return counts


async def by_trigger_path(sessions: Any) -> dict[str, dict[str, int]]:
    """Per trigger path, the signals the resync recorded and the cases they opened or joined."""
    from app.models.ctem_signal import TRIGGER_PATHS, CtemSignal

    out = {p: {"signals": 0, "cases": 0} for p in TRIGGER_PATHS}
    async with sessions() as db:
        rows = await db.execute(
            select(CtemSignal.trigger_path, func.count(), func.count(func.distinct(CtemSignal.case_id))).group_by(
                CtemSignal.trigger_path
            )
        )
        for path, signals, cases in rows.all():
            if path in out:
                out[path] = {"signals": int(signals), "cases": int(cases)}
    return out


async def resync(
    *,
    sessions: Any,
    actor_id: uuid.UUID,
    progress: Callable[[str, int], Awaitable[None]],
    windows: dict[str, int | None] | None = None,
    on_read: Callable[[], Awaitable[None]] | None = None,
    spans: dict[str, int | None] | None = None,
    skip: Collection[str] | None = None,
    on_counts: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Step 3: every route with its window, then the passes; counts per route and per trigger path.

    *on_read* is awaited for each entity a route reads (the job's live progress, #2652).
    *on_counts* is awaited with a route's key and counts as that route ends, just before
    *progress* (#2996): the job keeps them, so a cut job still says what each route did.
    *spans* and *skip* are the job's :func:`plan` (#2745): a route or pass in *skip* is not
    read; without them, the days-only *windows* apply to every route, as before.
    """
    windows = validate_windows(windows)
    skipped = set(skip or ())
    if spans is None:
        spans = {k: v for k, v in spans_from_days(windows).items() if k not in skipped}
    token = _ON_READ.set(on_read)
    from app.services.ctem_scope_gate_store import shared_reads

    # #3139: one bound for every route of this resync, whichever runs at the same time.
    gate_token = _GATE.set(_Gate(concurrency()))
    try:
        # #3139 reopen: each entity records in its own session, so without this every one rebuilt
        # the software profile and link index (CPU in one thread pool, so the bound gained nothing).
        with shared_reads():
            return await _resync(
                sessions=sessions,
                actor_id=actor_id,
                progress=progress,
                windows=windows,
                spans=spans,
                skip=skipped,
                on_counts=on_counts,
            )
    finally:
        _GATE.reset(gate_token)
        _ON_READ.reset(token)


#: The progress reports one resync makes, in order: each world route, the other listed routes, the passes.
ROUTE_KEYS: tuple[str, ...] = (
    *(w.key for w in WINDOWS if w.entity_type),
    "pir",
    "third_party",
    "aikido",
    "github",
    "openaev_findings",
    "attack_surface",
    "evidence_health",
    "inventory_staleness",
)
ROUTE_COUNT = len(ROUTE_KEYS)


async def _resync(
    *,
    sessions: Any,
    actor_id: uuid.UUID,
    progress: Callable[[str, int], Awaitable[None]],
    windows: dict[str, int | None],
    spans: dict[str, int | None],
    skip: set[str],
    on_counts: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    routes: dict[str, Any] = {}
    reported: set[str] = set()

    async def report(key: str, counts: dict[str, Any]) -> None:
        # #2996: one report per route, the moment it ends; its counts first, so a cut job keeps them.
        routes[key] = counts
        reported.add(key)
        if on_counts is not None:
            await on_counts(key, counts)
        await progress(key, int(counts.get("recorded") or 0))

    steps: tuple[tuple[str, Callable[..., Awaitable[Any]]], ...] = (
        ("world", resync_world),
        ("pir", resync_pir),
        ("third_party", resync_third_party),
        ("aikido", resync_aikido),
        ("github", resync_github),
        ("openaev_findings", resync_openaev_findings),
    )
    # The inside-state routes read with the administrator's own access to each integration
    # (#3157; the OpenAEV findings too since #3196, never as the integration's owner).
    as_actor = {"aikido", "github", "openaev_findings"}
    world_keys = [w.key for w in WINDOWS if w.entity_type]

    async def run_step(name: str, step: Callable[..., Awaitable[Any]]) -> None:
        if name in skip or (name == "world" and all(k in skip for k in world_keys)):
            # Unticked in the purge dialog (#2745): the source is not queried at all.
            keys = world_keys if name == "world" else [name]
            found = {key: {**_route(key, spans), "skipped": NOT_SELECTED} for key in keys}
        else:
            try:
                if name != "world":
                    # #4290: this task reads one route; the world step names each of its own.
                    _ROUTE.set(name)
                extra: dict[str, Any] = {"actor_id": actor_id} if name in as_actor else {}
                if name == "world":
                    extra["on_route"] = report
                answer = await step(sessions, windows=spans, **extra)
                found = answer if name == "world" else {name: answer}
            except Exception as exc:
                logger.warning("CTEM resync: the %s route failed", name, exc_info=True)
                found = {name: {**_route(name, spans), "errors": [f"{type(exc).__name__}: {exc}"[:300]]}}
        for key, counts in found.items():
            if key in reported:
                # Already reported as it ended (#2996); the step's answer only confirms it.
                routes[key] = counts
                continue
            await report(key, counts)

    # #3139: the sources share no state, so they are read at the same time, their entities
    # gated within the one bound :func:`resync` set; each route still reports as it ends.
    # A cut job (cancelled) cancels every one of them.
    await asyncio.gather(*(run_step(name, step) for name, step in steps))
    for key, reason in UNLISTED.items():
        routes[key] = {**_route(key, spans), "skipped": reason}
    passes = await resync_passes(sessions, skip=skip)
    for name, counts in passes.items():
        await report(name, {"window_days": None, **counts})
    return {
        "windows": windows,
        "spans": spans,
        "skip": sorted(skip),
        "routes": routes,
        "by_path": await by_trigger_path(sessions),
    }
