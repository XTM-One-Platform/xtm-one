# SPDX-License-Identifier: Apache-2.0

"""The signal sources a person added (#4686, S1c refinement of 10 Dec 2026).

Connecting an integration and adding it as a signal source are two acts: the Sources
tab lists only the rows of ``ctem_added_sources`` (``models/ctem_added_source``), the
single list of what feeds the CTEM signals.

- :func:`catalog` is the provider catalog: every provider that produces signals, the
  source keys it has and the paths each can feed (``PATH_SOURCES``, the
  compatibility table), the suggested ones (on by default) first.
- :func:`add_sources` adds integrations (idempotent); :func:`set_paused` pauses
  (intake off, routes kept) or resumes them; :func:`remove_sources` removes them and
  the routes that name them.
- :func:`list_sources` answers one page, searched, filtered and sorted on the server, each row with
  its computed state, what it produces (:mod:`produced_items`) with its own signals per item, and its findings
  of 30 days.

No recording point reads this list yet: they keep reading the exclusion lists and
the intake switches until the slice that writes the sources and routes effective at
upgrade and moves the recording points, so a write here changes no signal today.
No model call.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_added_source import ADDED_SOURCE_ORIGINS, CtemAddedSource
from app.models.ctem_signal_route import ALL_INTEGRATIONS, CtemSignalRoute
from app.services.ctem.signals import evidence_pass, refused_calls, signal_sources, signals, source_paths
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.signal_sources import OAUTH_DEFAULT_INTEGRATION
from app.services.ctem.signals.source_paths import INVENTORY_PASS, PATH_SOURCES
from app.services.ctem.signals.stored_routes import SourceRef
from app.services.ctem.sources import produced_items
from app.services.ctem.surface import crypto_sync

#: The provider of a custom webhook source (``webhook_sources.PROVIDER``).
WEBHOOK_PROVIDER = "webhook"
#: Sources one call may add, pause, resume or remove.
MAX_SOURCES_PER_CALL = 200
#: Rows one page of :func:`list_sources` may hold.
MAX_PAGE = 200
#: The days of the Signals (30 days) column (#5598): the Overview's window, today included.
SIGNALS_WINDOW_DAYS = 30


class AddedSourceError(ValueError):
    """A source that cannot be added or changed, with the reason in words."""


#: The product name a source with no integration reads by, never its provider key (B6 on #4736).
NO_INTEGRATION_NAMES: dict[str, str] = {INVENTORY_PASS[0]: "XTM One"}


def _clean(ref: SourceRef) -> SourceRef:
    return SourceRef(ref.provider.strip().lower(), (ref.integration_id or "").strip().lower())


def catalog() -> list[dict[str, Any]]:
    """Every provider that produces signals: its sources and the paths each can feed, by provider name.

    ``suggested_paths`` are the paths a source feeds by default (``default_on``): the Add source dialog
    ticks them, since the person adds the source on purpose. A custom webhook source is not listed: it
    is created on one path from the dialog.
    """
    out: dict[str, dict[str, Any]] = {}
    for path, sources in PATH_SOURCES.items():
        for s in sources:
            entry = out.setdefault(
                s.provider,
                {
                    "provider": s.provider,
                    "needs_integration": s.provider not in NO_INTEGRATION_PROVIDERS,
                    "sources": {},
                },
            )
            src = entry["sources"].setdefault(
                s.key, {"source_key": s.key, "kind": s.kind, "paths": [], "suggested_paths": []}
            )
            src["paths"].append(path)
            if s.default_on:
                src["suggested_paths"].append(path)
    rows = []
    for provider in sorted(out):
        entry = out[provider]
        listed: list[dict[str, Any]] = sorted(entry["sources"].values(), key=lambda v: v["source_key"])
        rows.append(
            {
                "provider": provider,
                "needs_integration": entry["needs_integration"],
                "kinds": sorted({v["kind"] for v in listed}),
                "paths": sorted({p for v in listed for p in v["paths"]}),
                # #7468: what it can produce, signals first, in the words its page shows.
                "produces": produced_items.provider_items(provider),
                "sources": listed,
            }
        )
    return rows


def catalog_providers() -> frozenset[str]:
    """The providers of :func:`catalog`."""
    return frozenset(s.provider for sources in PATH_SOURCES.values() for s in sources)


async def _check(db: AsyncSession, refs: list[SourceRef]) -> None:
    """Refuse a source of a provider outside the catalog, or an integration that is not of that provider."""
    from app.models.ctem_webhook_source import CtemWebhookSource
    from app.models.integration import Integration
    from app.models.oauth_default import OAuthDefault

    providers = catalog_providers()
    for ref in refs:
        if ref.provider == WEBHOOK_PROVIDER:
            try:
                hook = uuid.UUID(ref.integration_id)
            except ValueError:
                raise AddedSourceError(f"Unknown webhook source: {ref.integration_id or '(none)'}") from None
            if await db.get(CtemWebhookSource, hook) is None:
                raise AddedSourceError(f"Unknown webhook source: {ref.integration_id}")
            continue
        if ref.provider not in providers:
            raise AddedSourceError(f"{ref.provider} produces no signal")
        if ref.provider in NO_INTEGRATION_PROVIDERS:
            if ref.integration_id:
                raise AddedSourceError(f"{ref.provider} takes no integration")
            continue
        if ref.integration_id == OAUTH_DEFAULT_INTEGRATION:
            found = (
                await db.execute(select(OAuthDefault.provider).where(OAuthDefault.provider == ref.provider))
            ).first()
            if found is None:
                raise AddedSourceError(f"{ref.provider} has no OAuth default app")
            continue
        try:
            iid = uuid.UUID(ref.integration_id)
        except ValueError:
            raise AddedSourceError(f"Unknown integration: {ref.integration_id or '(none)'}") from None
        row = await db.get(Integration, iid)
        if row is None or row.provider != ref.provider:
            raise AddedSourceError(f"Integration {ref.integration_id} is not a {ref.provider} integration")


def _bounded(refs: Iterable[SourceRef]) -> list[SourceRef]:
    wanted = sorted({_clean(r) for r in refs})
    if len(wanted) > MAX_SOURCES_PER_CALL:
        raise AddedSourceError(f"At most {MAX_SOURCES_PER_CALL} sources per call")
    return wanted


def _match(refs: list[SourceRef]) -> Any:
    return or_(
        *(
            and_(CtemAddedSource.provider == r.provider, CtemAddedSource.integration_id == r.integration_id)
            for r in refs
        )
    )


async def add_sources(
    db: AsyncSession,
    organization_id: uuid.UUID,
    refs: Iterable[SourceRef],
    *,
    origin: str = "person",
    created_by: str | None = None,
) -> list[SourceRef]:
    """Add *refs* (the caller commits); answers the sources newly added, one already there skipped.

    Every source is checked first: one refused source writes nothing.
    """
    if origin not in ADDED_SOURCE_ORIGINS:
        raise AddedSourceError(f"origin must be one of {', '.join(ADDED_SOURCE_ORIGINS)}")
    wanted = _bounded(refs)
    await _check(db, wanted)
    added: list[SourceRef] = []
    for r in wanted:
        inserted = (
            await db.execute(
                pg_insert(CtemAddedSource)
                .values(
                    id=uuid.uuid4(),
                    organization_id=organization_id,
                    provider=r.provider,
                    integration_id=r.integration_id,
                    paused=False,
                    origin=origin,
                    created_by=created_by,
                )
                .on_conflict_do_nothing(constraint="uq_ctem_added_sources_provider_integration")
                .returning(CtemAddedSource.id)
            )
        ).first()
        if inserted is not None:
            added.append(r)
    if added:
        _forget_maps()
    return added


async def set_paused(db: AsyncSession, organization_id: uuid.UUID, refs: Iterable[SourceRef], paused: bool) -> int:
    """Pause (intake off, routes kept) or resume *refs* (the caller commits); answers the rows changed."""
    wanted = _bounded(refs)
    if not wanted:
        return 0
    result: Any = await db.execute(
        update(CtemAddedSource)
        .where(
            CtemAddedSource.organization_id == organization_id,
            CtemAddedSource.paused.is_not(paused),
            _match(wanted),
        )
        .values(paused=paused)
    )
    _forget_maps()
    return int(result.rowcount or 0)


def _forget_maps() -> None:
    """A source written: the recorders' cached exclusion maps of this pod are read again (#4686 slice 2b-ii)."""
    signal_sources.forget_exclusions()


def _route_keys(provider: str) -> set[str]:
    return {s.key for sources in PATH_SOURCES.values() for s in sources if s.provider == provider}


async def remove_sources(db: AsyncSession, organization_id: uuid.UUID, refs: Iterable[SourceRef]) -> dict[str, int]:
    """Remove *refs* and the routes that name them (the caller commits); a source not added is not an error.

    A route of one integration goes with it; a route of every integration of a source goes once no
    integration of that provider is left added. A custom webhook source takes its own routes.
    """
    wanted = _bounded(refs)
    if not wanted:
        return {"sources": 0, "routes": 0}
    result: Any = await db.execute(
        delete(CtemAddedSource).where(CtemAddedSource.organization_id == organization_id, _match(wanted))
    )
    removed = int(result.rowcount or 0)
    routes = 0
    for provider in sorted({r.provider for r in wanted}):
        mine = [r for r in wanted if r.provider == provider]
        clause: Any
        if provider == WEBHOOK_PROVIDER:
            keys = [f"{WEBHOOK_PROVIDER}:{WEBHOOK_PROVIDER}:{r.integration_id}" for r in mine]
            clause = CtemSignalRoute.source_key.in_(keys)
        else:
            keys = sorted(_route_keys(provider))
            if not keys:
                continue
            left = (
                await db.execute(
                    select(func.count())
                    .select_from(CtemAddedSource)
                    .where(CtemAddedSource.organization_id == organization_id, CtemAddedSource.provider == provider)
                )
            ).scalar_one()
            ids = [r.integration_id for r in mine if r.integration_id]
            if not left:
                ids.append(ALL_INTEGRATIONS)
            if not ids:
                continue
            clause = and_(CtemSignalRoute.source_key.in_(keys), CtemSignalRoute.integration_id.in_(ids))
        gone: Any = await db.execute(
            delete(CtemSignalRoute).where(CtemSignalRoute.organization_id == organization_id, clause)
        )
        routes += int(gone.rowcount or 0)
    _forget_maps()
    return {"sources": removed, "routes": routes}


#: The states a row of the Sources tab shows, in the order they sort.
SOURCE_STATES = ("reading", "paused", "error", "not_connected", "pass_not_set_up", "no_organization", "unrouted")
#: The columns :func:`list_sources` sorts on.
SORT_KEYS = (
    "name",
    "kinds",
    "paths",
    "signals",
    "last_signal",
    "findings",
    "last_seen",
    "last_read",
    "state",
    "created",
)


def source_state(
    paused: bool,
    status: str,
    routed: bool = True,
    pass_set_up: bool = True,
    *,
    read_failed: bool = False,
    calls_refused: bool = False,
    nothing_to_watch: bool = False,
) -> str:
    """The state of an added source: paused first, then what its integration says, then its routes. Pure.

    The Sources tab draws and filters on this word, so a filter label always matches its rows. A source that
    reads its integration but feeds no trigger path is ``unrouted``, never ``reading``: its findings reach no
    case (B2 of UX round 1 on #4760). A source fed only by a scheduled pass that does not run on its integration
    is ``pass_not_set_up``, the word of its path settings row (B2 of UX round 3 on #4760). One whose findings
    reader last ended on an error is in ``error`` until a read succeeds (#7331), and one whose signed calls are
    refused until one is accepted (#7523). One whose every used path waits for an organization to be monitored is
    ``no_organization``, the word of its path rows (UX round 1 on #7512).
    """
    if paused:
        return "paused"
    if status == "error":
        return "error"
    if status and status not in ("connected", "active"):
        return "not_connected"
    if not routed:
        return "unrouted"
    if read_failed or calls_refused:
        return "error"
    if not pass_set_up:
        return "pass_not_set_up"
    return "no_organization" if nothing_to_watch else "reading"


def _call_target(source: CtemAddedSource) -> str:
    """What the recorded calls to *source* name it by (``webhook_calls.target``)."""
    kind = "ctem_source" if source.provider == WEBHOOK_PROVIDER else "integration"
    return f"{kind}:{(source.integration_id or '').lower()}"


async def _refused(db: AsyncSession, rows: Sequence[Any]) -> dict[str, refused_calls.RefusedCalls]:
    """#7523: per :func:`_call_target`, the calls refused since the last accepted one of each source of *rows*."""
    delivered = await signal_sources.last_deliveries(db, {row[0].provider for row in rows})
    accepted: dict[str, datetime] = {}
    for source, *_shown, own in rows:
        stamp = delivered.get((source.provider, (source.integration_id or "").lower()))
        if at := own or (datetime.fromisoformat(stamp) if stamp else None):
            accepted[_call_target(source)] = at
    return await refused_calls.refused_since(db, accepted)


def _is_pass_key(source_key: str) -> bool:
    parts = str(source_key).split(":", 2)
    return len(parts) > 1 and parts[1] == "pass"


def pass_set_up(
    used_keys: Iterable[str], provider: str, integration_id: str, runs_on: Mapping[str, AbstractSet[str]] | None
) -> bool:
    """Whether a source's used routes record: False only when every one is a scheduled pass of its provider and that
    pass does not run on this integration (*runs_on*: per provider, the integration ids the pass runs on). Pure.

    *runs_on* ``None`` (not read) never demotes a source.
    """
    keys = list(used_keys)
    if runs_on is None or provider not in runs_on or not keys or not all(_is_pass_key(k) for k in keys):
        return True
    return (integration_id or "").lower() in {i.lower() for i in runs_on[provider]}


def pass_runs_on(
    profile: Any, platform: Mapping[str, AbstractSet[str]], evidence_connected: Iterable[str]
) -> dict[str, set[str]]:
    """Per scheduled pass provider, the connected integration ids its pass runs on, by the rule of
    ``signal_sources.bound_sources`` (the attack surface pass on its declared integrations when on, the
    evidence health pass on the one ``resolve_pass`` picks). Pure.
    """
    out: dict[str, set[str]] = {}
    surface = profile.attack_surface
    declared = {str(i) for i in [surface.integration, *surface.integrations] if i}
    for provider in signal_sources.attack_surface_providers():
        out[provider] = declared & set(platform.get(provider, set())) if surface.enabled else set()
    state, picked = evidence_pass.resolve_pass(profile.evidence_health, list(evidence_connected))
    for provider in source_paths.EVIDENCE_HEALTH_PROVIDERS:
        on = state == evidence_pass.PASS_ON and picked in platform.get(provider, set())
        out[provider] = {picked} if on else set()
    return out


async def _pass_runs_on(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, set[str]]:
    from app.services.organization import profile as org_context

    platform = await signal_sources.platform_connected_ids(
        db, signal_sources.attack_surface_providers() + source_paths.EVIDENCE_HEALTH_PROVIDERS
    )
    version = await org_context.current_version(db, organization_id)
    profile = await org_context.settings_profile(db, version)
    return pass_runs_on(profile, platform, await evidence_pass.connected_integration_ids(db))


def nothing_to_watch(
    used: Iterable[Sequence[Any]], integration_id: str, waiting: Mapping[tuple[str, str, str], AbstractSet[str]]
) -> bool:
    """Whether every used route (:func:`used_routes`) waits for an organization to be monitored (*waiting*:
    ``signal_sources.waiting_paths``), so the source reads nothing yet (#7504). Pure.
    """
    iid = (integration_id or "").lower()
    held = [str(r[0]) in waiting.get((*signal_sources.pair_of_key(str(r[1])), iid), set()) for r in used]
    return bool(held) and all(held)


def used_paths(
    routes: Iterable[Sequence[Any]],
    integration_id: str,
    path_off: Mapping[str, AbstractSet[tuple[str, ...]]],
    integration_off: Mapping[str, AbstractSet[str]],
) -> set[str]:
    """The paths of :func:`used_routes`. Pure."""
    return {str(r[0]) for r in used_routes(routes, integration_id, path_off, integration_off)}


def used_routes(
    routes: Iterable[Sequence[Any]],
    integration_id: str,
    path_off: Mapping[str, AbstractSet[tuple[str, ...]]],
    integration_off: Mapping[str, AbstractSet[str]],
) -> list[Sequence[Any]]:
    """The *routes* (``trigger_path, source_key, integration_id``) the recorders read as feeding their path. Pure.

    A route records nothing on its path when the path map takes its source key off the path, or the integration
    map takes this source's integration off the key (the maps of ``signal_sources.routed_maps``).
    """
    iid = (integration_id or "").lower()
    out: list[Sequence[Any]] = []
    for route in routes:
        path, key = str(route[0]), str(route[1])
        if tuple(key.split(":", 2)) in path_off.get(path, set()):
            continue
        if iid and iid in integration_off.get(key, set()):
            continue
        out.append(route)
    return out


def per_source_activity(
    sources: list[tuple[str, str]], activity: Mapping[str, dict[tuple[str, str], dict[str, Any]]]
) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    """The signals of each added source per trigger path, from ``signals.activity_by_path``. Pure."""
    out: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for path, seen in activity.items():
        for source, row in signals.attribute_signals(sources, seen).items():
            if row["signals_30d"] or row["last_signal_at"]:
                out.setdefault(source, {})[path] = row
    return out


def parse_sort(sort: str) -> tuple[str, bool]:
    """``key:asc`` or ``key:desc`` into (key, descending); an unknown key sorts on the name."""
    key, _, direction = (sort or "").partition(":")
    key = key.strip().lower()
    return (key if key in SORT_KEYS else "name"), direction.strip().lower() == "desc"


def _last_read_rank(row: dict[str, Any]) -> tuple[int, str]:
    """The Last read sort (#5219, UX r1 B3 on #5220): a read that ran, by its end; then the failed reads, by
    their end; then the sources never read and those with no reader of their own, together. Pure."""
    run = row.get("last_run") if row.get("findings_reader", True) else None
    if not isinstance(run, dict):
        return (0, "")
    return (1 if run.get("error") else 2, str(run.get("finished_at") or ""))


def _sort_value(row: dict[str, Any], key: str) -> Any:
    if key == "kinds":
        return ", ".join(row["kinds"])
    if key == "paths":
        return len(row["paths"])
    if key == "signals":
        # Not read: below every count, never a zero among them.
        return -1 if row.get("signals_30d") is None else row["signals_30d"]
    if key == "last_signal":
        return row.get("last_signal_at") or ""
    if key == "findings":
        return row["findings_30d"]
    if key == "last_seen":
        return row["last_seen_at"] or ""
    if key == "last_read":
        return _last_read_rank(row)
    if key == "state":
        return SOURCE_STATES.index(row["state"])
    if key == "created":
        return row["created_at"] or ""
    return str(row["name"] or "").lower()


def sort_rows(rows: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """*rows* in the order *sort* names, the name then the provider breaking ties. Pure."""
    key, descending = parse_sort(sort)
    tie = sorted(rows, key=lambda r: (str(r["name"] or "").lower(), r["provider"], r["integration_id"]))
    return sorted(tie, key=lambda r: _sort_value(r, key), reverse=descending)


async def list_sources(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    q: str = "",
    providers: Iterable[str] = (),
    integration_id: str = "",
    paused: bool | None = None,
    states: Iterable[str] = (),
    kinds: Iterable[str] = (),
    sort: str = "name:asc",
    offset: int = 0,
    limit: int = 50,
    signals_reader: str | None = None,
    signals_since: datetime | None = None,
    with_signals: bool = True,
) -> dict[str, Any]:
    """One page of the added sources, searched, filtered and sorted on the server.

    Each row: ``provider``, ``integration_id``, ``name`` (the integration's, the webhook source's, or the
    provider), ``status``, ``state`` (:func:`source_state`), ``paused``, ``origin``, ``created_by``,
    ``created_at``, ``paths`` (the trigger paths a route of this source feeds: its own integration, or
    every integration), ``produces`` and ``inventory`` (#7468: its signal items with their own count, whether it can
    feed each and whether each is on, its inventory items), ``kinds`` (the keys of both), ``signals_by_path``, ``findings_30d`` and ``last_seen_at`` (its
    open findings seen in 30 days and its last sighting), ``last_run`` (#5219: its findings reader's last run on
    that integration, ``None`` when no reader ran), ``signals_30d`` and ``last_signal_at`` (#5598: the signals it
    delivered recorded since *signals_since*, default the UTC day 29 days before today, the Overview's window, seen
    by *signals_reader*, and its newest signal; :func:`ctem_signals.attribute_signals`; every count ``None`` and
    ``signals_unread`` true when they could not be read), ``assets_from_findings`` (#5219 S4: ``match_only`` or ``create``,
    the source's option for a finding on no inventory asset), ``findings_reader`` (#5219 S5: its provider has a
    findings reader of its own that reconciles in the inventory, so the option applies). *providers*, *states*
    and *kinds* keep the rows carrying one of them; *integration_id* keeps the rows of that integration (with
    one provider, the one source a source page reads, whatever its rank among the others); *sort* is ``key:asc|desc`` over
    :data:`SORT_KEYS`. The organization's added sources are one bounded list (one row per integration of a
    signal provider), read whole, then filtered, sorted and paged, so a sort on a computed column (paths,
    state, findings) orders every match, not one page.
    """
    from app.models.ctem_webhook_source import CtemWebhookSource
    from app.models.integration import Integration
    from app.services.exposure_findings import intake_counts, intake_states, last_runs

    limit = max(1, min(limit, MAX_PAGE))
    offset = max(0, offset)
    name = func.coalesce(Integration.name, CtemWebhookSource.name, CtemAddedSource.provider)
    status = func.coalesce(Integration.status, "")
    stmt = (
        select(
            CtemAddedSource,
            name.label("name"),
            status.label("status"),
            CtemWebhookSource.trigger_path.label("webhook_path"),
            # Off, it accepts nothing and stamps nothing: its calls say nothing of its state.
            case((CtemWebhookSource.enabled, CtemWebhookSource.last_delivery_at)).label("webhook_accepted_at"),
        )
        .outerjoin(
            Integration,
            and_(
                CtemAddedSource.provider != WEBHOOK_PROVIDER,
                cast(Integration.id, String) == CtemAddedSource.integration_id,
            ),
        )
        .outerjoin(
            CtemWebhookSource,
            and_(
                CtemAddedSource.provider == WEBHOOK_PROVIDER,
                cast(CtemWebhookSource.id, String) == CtemAddedSource.integration_id,
            ),
        )
        .where(CtemAddedSource.organization_id == organization_id)
    )
    if q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(func.lower(name).like(like), CtemAddedSource.provider.like(like)))
    wanted_providers = sorted({p.strip().lower() for p in providers if p and p.strip()})
    if wanted_providers:
        stmt = stmt.where(CtemAddedSource.provider.in_(wanted_providers))
    if integration_id:
        stmt = stmt.where(CtemAddedSource.integration_id == integration_id)
    if paused is not None:
        stmt = stmt.where(CtemAddedSource.paused.is_(paused))
    rows = (await db.execute(stmt)).all()
    routes = (
        await db.execute(
            select(CtemSignalRoute.trigger_path, CtemSignalRoute.source_key, CtemSignalRoute.integration_id).where(
                CtemSignalRoute.organization_id == organization_id
            )
        )
    ).all()
    # What the recorders read (B1 of UX round 2 on #4760): a route the path settings take off records nothing, so
    # the source does not feed that path; a source whose every route is taken off is never Reading signals.

    try:
        maps = await signal_sources.routed_maps(db, organization_id)
    except Exception:
        maps = None
    path_off, integration_off = maps if maps is not None else ({}, {})
    # A scheduled pass that does not run on a source's integration records nothing for it (B2 of UX round 3 on
    # #4760): the source reads Pass not set up, as its path settings row does. A read failure demotes nothing.
    try:
        runs_on: dict[str, set[str]] | None = await _pass_runs_on(db, organization_id)
    except Exception:
        runs_on = None
    waiting = await signal_sources.waiting_paths(db)
    counts = await intake_counts(db, organization_id)
    # #5598: the signals of each source, on the Overview's definition, so the table and Top sources read the same
    # figures. A signal several providers saw counts on each of their rows (#6855), once in the signals tile.

    if signals_since is None:
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        signals_since = today - timedelta(days=SIGNALS_WINDOW_DAYS - 1)
    # #7468: read once per path and source; not read in time, every count is None and the page says so.
    delivered: dict[str, dict[tuple[str, str], dict[str, Any]]] | None = {}
    if with_signals:
        delivered = await signals.bounded_activity(
            db, organization_id=organization_id, recorded_by=signals_reader, since=signals_since
        )
    # Attributed over every added source of the organization, not the filtered page, so a row reads the same
    # figure on the Sources tab and on its own page.
    every = (
        await db.execute(
            select(CtemAddedSource.provider, CtemAddedSource.integration_id).where(
                CtemAddedSource.organization_id == organization_id
            )
        )
    ).all()
    signals_of = per_source_activity([(p, i or "") for p, i in every], delivered or {})
    feeds = await produced_items.inventory_feeds(db)
    # #5219: what the source's findings reader did last, so a row never reads "0, no error" when nothing ran.
    runs = await last_runs(db)
    intake = await intake_states(db)
    from app.services.exposure_finding_inventory import MATCH_ONLY, STATE_KEY, modes, reader_providers
    from app.services.exposure_finding_states import RUN_KEY, closes_by

    checks = await last_runs(db, key=RUN_KEY)
    crypto_reads = await last_runs(db, key=crypto_sync.RUN_KEY)
    options = await modes(db)
    readers = reader_providers()
    refused = await _refused(db, rows)
    wanted_states = {s for s in states if s}
    wanted_kinds = {k for k in kinds if k}
    out = []
    for source, label, integration_status, webhook_path, _accepted_at in rows:
        if source.provider == WEBHOOK_PROVIDER:
            keys = {f"{WEBHOOK_PROVIDER}:{WEBHOOK_PROVIDER}:{source.integration_id}"}
        else:
            keys = _route_keys(source.provider)
        wanted = {ALL_INTEGRATIONS, source.integration_id}
        mine = [r for r in routes if r[1] in keys and (r[2] or ALL_INTEGRATIONS) in wanted]
        paths = sorted({r[0] for r in mine})
        feeding = used_routes(mine, source.integration_id, path_off, integration_off)
        used = {str(r[0]) for r in feeding}
        excluded_paths = [p for p in paths if p not in used]
        set_up = pass_set_up([r[1] for r in mine if r[0] in used], source.provider, source.integration_id, runs_on)
        run = runs.get((source.integration_id or "").lower())
        read_failed = (
            source.provider in readers
            and bool((run or {}).get("error"))
            and intake.get((source.integration_id or "").lower(), True)
        )
        calls = refused.get(_call_target(source))
        state = source_state(
            bool(source.paused),
            str(integration_status or ""),
            bool(used),
            set_up,
            read_failed=read_failed,
            calls_refused=calls is not None,
            nothing_to_watch=nothing_to_watch(feeding, source.integration_id, waiting),
        )
        # What it can feed: the paths its provider declares, or the path a custom webhook was created on.
        can_feed = {*produced_items.provider_paths(source.provider), *paths, *([webhook_path] if webhook_path else [])}
        by_path = signals_of.get((source.provider.lower(), (source.integration_id or "").lower()), {})
        produced = produced_items.signal_rows(
            source.provider, paths=can_feed, used=used, activity=None if delivered is None else by_path
        )
        inventory = produced_items.inventory_rows(source.provider, used=used, feeds=feeds)
        produces = [row["item"] for row in [*produced, *inventory]]
        if wanted_states and state not in wanted_states:
            continue
        if wanted_kinds and not wanted_kinds.intersection(produces):
            continue
        seen = counts.get((source.integration_id or "").lower(), {})
        out.append(
            {
                "provider": source.provider,
                "integration_id": source.integration_id,
                "name": label if source.integration_id else NO_INTEGRATION_NAMES.get(source.provider, label),
                "status": integration_status,
                "state": state,
                "paused": source.paused,
                "origin": source.origin,
                "created_by": source.created_by,
                "created_at": source.created_at.isoformat() if source.created_at else None,
                "paths": paths,
                "excluded_paths": excluded_paths,
                "kinds": produces,
                "produces": produced,
                "inventory": inventory,
                "signals_by_path": by_path,
                "signals_unread": delivered is None,
                "signals_30d": None if delivered is None else sum(int(r["signals_30d"]) for r in by_path.values()),
                "last_signal_at": max(
                    (r["last_signal_at"] for r in by_path.values() if r["last_signal_at"]), default=None
                ),
                "findings_30d": int(seen.get("findings_30d", 0)),
                "last_seen_at": seen.get("last_seen_at"),
                "last_run": run,
                # #7523: its signed calls refused since when, none accepted since; None when they are not.
                "refused_calls": calls.shown() if calls else None,
                STATE_KEY: options.get((source.integration_id or "").lower(), MATCH_ONLY),
                # #5219 S5: the source has a findings reader of its own, so its option applies.
                "findings_reader": source.provider in readers,
                # #6858: how its findings close: a read of them all, the hourly check (its last run), or nothing.
                "findings_close": closes_by(source.provider, readers),
                "last_check": checks.get((source.integration_id or "").lower()),
                # #7332: the last daily read of its cryptographic inventory, said while the integration is connected.
                "crypto_read": crypto_reads.get((source.integration_id or "").lower())
                if integration_status == "connected"
                else None,
            }
        )
    ordered = sort_rows(out, sort)
    return {"total": len(ordered), "offset": offset, "limit": limit, "sources": ordered[offset : offset + limit]}


__all__ = [
    "MAX_PAGE",
    "MAX_SOURCES_PER_CALL",
    "SORT_KEYS",
    "SOURCE_STATES",
    "WEBHOOK_PROVIDER",
    "AddedSourceError",
    "add_sources",
    "catalog",
    "catalog_providers",
    "list_sources",
    "parse_sort",
    "pass_runs_on",
    "pass_set_up",
    "per_source_activity",
    "remove_sources",
    "set_paused",
    "sort_rows",
    "source_state",
]
