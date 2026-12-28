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
(:func:`all_windows`, defaults in one place, validated by :func:`validate_windows` for the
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
- **Inside state** (paths 3, 10): the open findings of each source that declares a
  route (``app.integrations.signal_resync``, #6760), read by the source's own module,
  whatever their age unless the administrator set a window.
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
import importlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace, TracebackType
from typing import Any

from sqlalchemy import func, select

from app.integrations.signal_resync import SignalResync, signal_resyncs

logger = logging.getLogger(__name__)

#: The most entities one route reads per source.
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


async def tick() -> None:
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


class Batch:
    """The entities one route hands to the gate; leaving the block waits for every one of them.

    :meth:`add` returns once a slot is free, so a route reads no further ahead than the
    bound. Each answer adds to ``out["recorded"]`` (a bool counts one, an int its value).
    A route cut (a cancelled job) or raising cancels the gates it started.
    """

    def __init__(self) -> None:
        self.gate = _GATE.get() or _Gate(concurrency())
        self.tasks: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> Batch:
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
    #: exists for (:func:`unlisted`): no window applies, so the dialog draws no field.
    windowed: bool = True
    #: The OpenCTI entity type a world route reads.
    entity_type: str = ""
    #: Why a route is not resynced, short and in English (the dialog translates it).
    note: str = ""


#: The world routes reading one OpenCTI entity type each.
ENTITY_WINDOWS: tuple[Window, ...] = (
    Window("vulnerability", "world", "Vulnerabilities", 7, entity_type="Vulnerability"),
    Window("intrusion_set", "world", "Intrusion sets", 30, entity_type="Intrusion-Set"),
    Window("threat_actor_group", "world", "Threat actor groups", 30, entity_type="Threat-Actor-Group"),
    Window("threat_actor_individual", "world", "Threat actor individuals", 30, entity_type="Threat-Actor-Individual"),
    Window("campaign", "world", "Campaigns", 30, entity_type="Campaign"),
    Window("malware", "world", "Malware", 30, entity_type="Malware"),
    Window("user_account", "world", "Leaked user accounts", 30, entity_type="User-Account"),
    Window("email_addr", "world", "Leaked email addresses", 30, entity_type="Email-Addr"),
)
#: The passes, run once each after every route.
PASS_WINDOWS: tuple[Window, ...] = (
    Window("attack_surface", "pass", "Attack surface pass", None, windowed=False),
    Window("evidence_health", "pass", "Evidence health pass", None, windowed=False),
    # #3113: the inventory pass (#2642) runs on every resync, so the dialog lists it and may untick it.
    Window("inventory_staleness", "pass", "Inventory staleness pass", None, windowed=False),
)


def _sources() -> dict[str, SignalResync]:
    """The resync route each source declares, by provider key (``app.integrations.signal_resync``, #6760)."""
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return signal_resyncs()


def source_keys() -> list[str]:
    """The declared sources a module reads, in order; the others are in :func:`unlisted`."""
    return [key for key, route in _sources().items() if route.module]


def _reader(key: str) -> Any:
    """The module reading the source *key*: its ``resync_signals`` and ``check_signals``."""
    return importlib.import_module(_sources()[key].module)


def all_windows() -> tuple[Window, ...]:
    """Every resync route, in the dialog's order: the world routes, the inside ones, the passes."""
    return (
        *ENTITY_WINDOWS,
        Window("pir", "world", "PIR matches", 30),
        Window("third_party", "world", "Third-party and sub-processor events", 30),
        *(
            Window(key, "inside", route.label, route.default_days, windowed=bool(route.module), note=route.note)
            for key, route in _sources().items()
        ),
        Window("openaev_findings", "inside", "Open findings OpenAEV reported on your assets", None),
        # The dialog's short line (a catalog key); the job reports the full reason from unlisted().
        Window("openaev", "inside", "OpenAEV simulation results", None, windowed=False, note="Delivered by event only"),
        *PASS_WINDOWS,
    )


def unlisted() -> dict[str, str]:
    """The routes no listing exists for, with the reason the job reports."""
    return {
        **{key: route.unlisted for key, route in _sources().items() if not route.module},
        "openaev": "Simulation results and score degradations are transitions: run a simulation to raise them again",
    }


class WindowError(ValueError):
    """A resync window the server refuses."""


def default_windows() -> dict[str, int | None]:
    """Every windowed route with its default (``None``: no age limit)."""
    return {w.key: w.default for w in all_windows() if w.windowed}


def describe_windows() -> list[dict[str, Any]]:
    """The routes as the purge dialog draws them: key, group, label, default, windowed, note.

    ``note`` is set on a route the resync does not read (:func:`unlisted`): the dialog shows
    it as a read-only line, never an editable window the server would ignore.
    """
    no_listing = unlisted()
    return [
        {
            "key": w.key,
            "group": w.group,
            "label": w.label,
            "default": w.default,
            "windowed": w.windowed,
            # Can be unticked in the dialog (#2745): every route the resync reads, and the passes.
            "selectable": w.key not in no_listing,
            "note": w.note or None,
        }
        for w in all_windows()
    ]


def validate_windows(raw: dict[str, Any] | None) -> dict[str, int | None]:
    """The defaults overlaid with *raw*; :class:`WindowError` on an unknown route or a bad value.

    A world route takes a whole number of days from 1 to :data:`MAX_WINDOW_DAYS`; an
    inside route takes that or ``None`` (no age limit); a pass takes no window.
    """
    out = default_windows()
    by_key = {w.key: w for w in all_windows()}
    for key, value in (raw or {}).items():
        window = by_key.get(key)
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
    no listing exists for (:func:`unlisted`) takes no entry. ``spans`` holds every enabled
    windowed route in hours; ``windows`` keeps the days view for the routes set in days.
    """
    days = validate_windows(windows)
    spans = spans_from_days(days)
    skip: list[str] = []
    by_key = {w.key: w for w in all_windows()}
    no_listing = unlisted()
    for key, raw in (sources or {}).items():
        window = by_key.get(key)
        if window is None or key in no_listing:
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


def window_start(now: datetime, hours: int | None) -> datetime | None:
    return None if hours is None else now - timedelta(hours=hours)


def route_counts(key: str, windows: dict[str, int | None]) -> dict[str, Any]:
    """A route's counts, with the window it read: *windows* are spans in hours (#2745)."""
    hours = windows.get(key)
    days = None if hours is None or hours % 24 else hours // 24
    return {"window_days": days, "window_hours": hours, "read": 0, "recorded": 0, "errors": []}


async def enabled_sources(db: Any, provider: str, kind: str = "") -> list[Any]:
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


def in_window(item: dict[str, Any], since: datetime | None, keys: tuple[str, ...]) -> bool:
    if since is None:
        return True
    when = _issue_time(item, keys)
    return when is None or when >= since


async def visible_integrations(sessions: Any, provider: str, actor_id: Any) -> list[Any]:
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


#: Whose credential the credential-bound routes (the declared sources, OpenAEV findings) read with
#: (#3157, #3196): named in their errors.
PURGE_STARTER_CREDENTIAL = "the purge starter's credential"


def integration_label(provider: str, integration: Any) -> str:
    """*provider* and the integration's name, the name left out when it is the provider's (#3157)."""
    name = str(getattr(integration, "name", "") or "").strip()
    return provider if not name or name.casefold() == provider.casefold() else f"{provider} {name}"


async def starter_credential(sessions: Any, integration: Any, provider: str, actor_id: Any) -> tuple[Any, str | None]:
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


async def starter_token(sessions: Any, integration: Any, provider: str, actor_id: Any) -> str | None:
    """A token for the purge's administrator on one integration *integrations* returned to them."""
    return (await starter_credential(sessions, integration, provider, actor_id))[1]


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

    A declared source's route: its module's ``check_signals`` (a token for the purge's
    administrator, and a target to read where the source has one); the OpenAEV findings route:
    their token answers a one-row search (#3196). A route with nothing to read
    (no integration, source off) or unticked is left out. Never raises and never refuses
    the purge: the result is written in the job status for the operator.
    """
    from app.integrations.providers.openaev import signal_resync as openaev
    from app.integrations.providers.openaev._common import _api, _search_body

    out: dict[str, str] = {}
    skipped = set(skip)

    def _verdict(found: list[str]) -> str:
        problems = [p for p in found if p != "ok"]
        return "; ".join(problems)[:600] if problems else "ok"

    async def _source(key: str) -> list[str]:
        found: list[str] = await _reader(key).check_signals(sessions, actor_id)
        return found

    async def _openaev() -> list[str]:
        if await openaev._openaev_findings_excluded(sessions):
            return []
        async with sessions() as db:
            sources = await enabled_sources(db, "openaev", "listener")
        names = await openaev._integration_names(sessions, [source.integration_id for source in sources])
        found = []
        for source in sources:
            label = integration_label(
                "OpenAEV", SimpleNamespace(name=names.get(str(source.integration_id)) or source.integration_id)
            )
            if connect is not None:
                connection = await connect(str(source.integration_id))
            else:
                connection = await openaev.openaev_connection(sessions, str(source.integration_id), actor_id)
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
                json=_search_body(page=0, size=1, filter_group={"mode": "and", "filters": [openaev._OPEN_FINDING]}),
            )
            found.append(openaev.openaev_error(label, err or "no answer") if err or resp is None else "ok")
        return found

    checks: list[tuple[str, Callable[[], Awaitable[list[str]]]]] = [
        *((key, functools.partial(_source, key)) for key in source_keys()),
        ("openaev_findings", _openaev),
    ]
    for route, check in checks:
        if route in skipped:
            continue
        try:
            found = await asyncio.wait_for(check(), timeout=PREFLIGHT_SECONDS)
        except TimeoutError:
            out[route] = f"not checked: no answer within {int(PREFLIGHT_SECONDS)} s"
        except Exception as exc:  # a preflight never stops the purge
            logger.info("CTEM resync preflight: %s not checked", route, exc_info=True)
            out[route] = f"not checked: {type(exc).__name__}"
        else:
            if found:
                out[route] = _verdict(found)
    return out


async def resync_passes(sessions: Any, *, skip: Collection[str] = ()) -> dict[str, Any]:
    """The attack surface (paths 5, 6, 7), evidence health (9, 12) and inventory (6, #2642) passes, once each, now.

    A pass named in *skip* (unticked in the purge dialog, #2745) does not run.
    """
    from app.services import ctem_attack_surface, ctem_evidence_health, ctem_inventory_staleness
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


def route_keys() -> tuple[str, ...]:
    """The progress reports one resync makes, in order: each world route, the other listed routes, the passes."""
    return (
        *(w.key for w in ENTITY_WINDOWS),
        "pir",
        "third_party",
        *source_keys(),
        "openaev_findings",
        *(w.key for w in PASS_WINDOWS),
    )


async def _read_source(key: str, sessions: Any, **kwargs: Any) -> dict[str, Any]:
    """One declared source's route, read by the module it names."""
    counts: dict[str, Any] = await _reader(key).resync_signals(sessions, **kwargs)
    return counts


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
    from app.integrations.providers.openaev import signal_resync as openaev
    from app.integrations.providers.opencti import signal_resync as opencti

    routes: dict[str, Any] = {}
    reported: set[str] = set()

    async def report(key: str, counts: dict[str, Any]) -> None:
        # #2996: one report per route, the moment it ends; its counts first, so a cut job keeps them.
        routes[key] = counts
        reported.add(key)
        if on_counts is not None:
            await on_counts(key, counts)
        await progress(key, int(counts.get("recorded") or 0))

    sources = source_keys()
    steps: tuple[tuple[str, Callable[..., Awaitable[Any]]], ...] = (
        ("world", opencti.resync_world),
        ("pir", opencti.resync_pir),
        ("third_party", opencti.resync_third_party),
        *((key, functools.partial(_read_source, key)) for key in sources),
        ("openaev_findings", openaev.resync_signals),
    )
    # The inside-state routes read with the administrator's own access to each integration
    # (#3157; the OpenAEV findings too since #3196, never as the integration's owner).
    as_actor = {*sources, "openaev_findings"}
    world_keys = [w.key for w in ENTITY_WINDOWS]

    async def run_step(name: str, step: Callable[..., Awaitable[Any]]) -> None:
        if name in skip or (name == "world" and all(k in skip for k in world_keys)):
            # Unticked in the purge dialog (#2745): the source is not queried at all.
            keys = world_keys if name == "world" else [name]
            found = {key: {**route_counts(key, spans), "skipped": NOT_SELECTED} for key in keys}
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
                found = {name: {**route_counts(name, spans), "errors": [f"{type(exc).__name__}: {exc}"[:300]]}}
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
    for key, reason in unlisted().items():
        routes[key] = {**route_counts(key, spans), "skipped": reason}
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
