# SPDX-License-Identifier: Apache-2.0

"""Platform URL validation and auto-correction for assistant responses.

Deterministic post-processing layer that runs over the FINAL
assistant text before persistence / delivery:

1. **Detect** platform URLs — markdown links ``[text](url)``, raw
   absolute URLs on a known platform origin, and relative
   ``/dashboard/...`` paths.
2. **Validate** the route segments against a maintained manifest of
   known-valid OpenCTI routes (``OPENCTI_ROUTE_MANIFEST``).
3. **Auto-correct** commonly hallucinated segments via data-driven
   rules (``CORRECTION_RULES``), a unique-section reverse lookup
   (e.g. ``threats/indicators`` -> ``observations/indicators``), and a
   singular-to-plural fix. Any UUID-bearing deep link whose path cannot
   be verified is rewritten to OpenCTI's universal ID resolver route
   ``<base>/dashboard/id/<uuid>`` — valid by construction for any
   entity type.
4. **Fall back** when a URL cannot be validated or corrected: markdown
   links with meaningful text become a prefilled search link
   (``<base>/dashboard/search/<text>``); otherwise the hyperlink is
   dropped and the text degrades gracefully to plain/inline-code text.

Design constraints (hard requirements):

* **No system prompt text** — this module fixes output quality with
  deterministic code only; it must never inject prompt instructions.
* **No network calls** — pure CPU regex/string work. Batch entity
  existence checks (FR3) are deferred until the host platforms expose
  an RBAC-aware batch endpoint; the pipeline stages are composable so
  an existence-check stage can be slotted in later.
* **Fail-open** — any internal error returns the original text
  unchanged (with a warning log). A guard bug must never eat a
  response.
* **External URLs are never touched** — only URLs whose origin matches
  a provided platform base URL (or relative ``/dashboard/`` paths) are
  processed. Code blocks and inline code spans are skipped.

Telemetry: every detection / validation / correction / removal is
logged via the standard ``logging`` logger with structured ``extra``
fields (events ``url.detected``, ``url.validated``, ``url.corrected``,
``url.removed``) and conversation/run correlation ids. High-volume
events (``detected`` / ``validated``) log at DEBUG; mutations
(``corrected`` / ``removed``) log at INFO.

The route manifest and correction rules are defined as data below and
can be extended without code changes via an optional JSON file
(``URL_GUARD_MANIFEST_PATH`` setting, ``{"routes": {...},
"corrections": {...}}``) merged over the built-ins at first use.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from app.core.config import settings
from app.core.utils import format_exception_message

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.platform_identity import RegisteredPlatform
    from app.models.integration import Integration

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Route manifest (data — extend via URL_GUARD_MANIFEST_PATH, not code)
# ---------------------------------------------------------------------------
#
# Known-valid OpenCTI route sections under ``/dashboard/``. Keys are
# first-level segments; values are the known second-level segments for
# that section. An EMPTY set means "any second-level segment is
# accepted" (sections whose sub-routes are dynamic: ids, queries,
# settings pages, ...). Validation is intentionally limited to the
# first two path levels — deeper segments (entity UUIDs, knowledge
# tabs, ...) are too dynamic to enumerate and are accepted as-is.
#
# This manifest MUST at minimum validate every route pattern this
# repository itself emits (see ``integrations/providers/opencti/``):
# ``/dashboard/id/<uuid>``, ``/dashboard/workspaces/dashboards/<id>``,
# ``/dashboard/workspaces/investigations/<id>``,
# ``/dashboard/data/import/draft/<id>``.
#
# Section list verified against the OpenCTI front router
# (``opencti-front/src/private/Index.tsx``) — a VALID section missing
# from this manifest is worse than a missing correction rule: the
# guard would "fix" a working native link into a resolver/search
# fallback and break in-app navigation in the embedded chatbot.
OPENCTI_ROUTE_MANIFEST: dict[str, set[str]] = {
    "analyses": {
        "reports",
        "groupings",
        "malware_analyses",
        "notes",
        "external_references",
    },
    "cases": {"incidents", "feedbacks", "rfis", "rfts", "tasks"},
    "events": {"incidents", "sightings", "observed_data"},
    "observations": {"indicators", "observables", "artifacts", "infrastructures"},
    "threats": {
        "threat_actors_group",
        "threat_actors_individual",
        "intrusion_sets",
        "campaigns",
    },
    "arsenal": {"malwares", "channels", "tools", "vulnerabilities"},
    "techniques": {
        "attack_patterns",
        "narratives",
        "courses_of_action",
        "data_components",
        "data_sources",
    },
    "entities": {"sectors", "events", "organizations", "systems", "individuals"},
    "locations": {
        "regions",
        "countries",
        "administrative_areas",
        "cities",
        "positions",
    },
    "data": {
        "entities",
        "relationships",
        "ingestion",
        "import",
        "sharing",
        "processing",
        "connectors",
        "restriction",
    },
    "workspaces": {"dashboards", "investigations"},
    # Dynamic sections — any sub-path accepted.
    "dashboards": set(),
    "settings": set(),
    "profile": set(),
    "search": set(),
    "search_bulk": set(),
    "id": set(),
    # PIRs, audits, trash and the XTM Hub page are top-level sections
    # with dynamic sub-paths (ids / queries).
    "pirs": set(),
    "audits": set(),
    "trash": set(),
    "xtm-hub": set(),
}

# Ordered known-bad -> known-good rewrites applied to the route path
# after ``/dashboard/`` (whole leading segments; first match wins).
# Seeded with the hallucinations observed plus obvious
# legacy-section mistakes; extend via the JSON override, not code.
CORRECTION_RULES: dict[str, str] = {
    # The canonical example: indicators live under observations.
    "threats/indicators": "observations/indicators",
    "threats/observables": "observations/observables",
    "threats/malwares": "arsenal/malwares",
    "threats/vulnerabilities": "arsenal/vulnerabilities",
    "arsenal/attack_patterns": "techniques/attack_patterns",
    "arsenal/intrusion_sets": "threats/intrusion_sets",
    "arsenal/campaigns": "threats/campaigns",
    "techniques/malwares": "arsenal/malwares",
    "observations/reports": "analyses/reports",
    "events/reports": "analyses/reports",
    "analyses/incidents": "events/incidents",
    "entities/countries": "locations/countries",
    "entities/regions": "locations/regions",
    "entities/cities": "locations/cities",
    # Trash is a top-level section (Index.tsx ``/trash/*``), not a Data
    # sub-route — the UI just surfaces it inside the Data menu.
    "data/trash": "trash",
}

# ---------------------------------------------------------------------------
# OpenAEV route manifest (``/admin/...``)
#
# OpenAEV's UI uses a different root segment than OpenCTI, so its links were
# never inspected at all before: the fast bail-out and the relative-path
# alternative both looked only for ``/dashboard``. Section list verified
# against the OpenAEV front router (``openaev-front/src/admin/Index.tsx``
# plus the nested ``settings/Index.tsx``), NOT against
# ``constants/BaseUrls.ts`` - that file still exports a ``PAYLOAD_BASE_URL``
# of ``/admin/payloads`` for which no route exists any more (the screen is
# ``/admin/threat-arsenal``).
#
# An EMPTY set means "any second-level segment is accepted", which is the
# common case here: most OpenAEV sections are a flat list at
# ``/admin/<section>`` with a detail page at ``/admin/<section>/<id>``. The
# value of this manifest is therefore mostly in validating the FIRST segment,
# which is exactly where the stale-route mistakes live.
#
# Same warning as the OpenCTI manifest: a VALID section missing from here is
# worse than a missing correction rule, because the guard would demote a
# working in-app link to plain text.
OPENAEV_ROUTE_MANIFEST: dict[str, set[str]] = {
    "results": set(),
    "fulltextsearch": set(),
    "profile": set(),
    "findings": set(),
    "simulations": set(),
    "atomic_testings": set(),
    "scenarios": set(),
    "deploy-scenario": set(),
    "assets": set(),
    "asset_groups": set(),
    "security_platforms": set(),
    "persons": set(),
    "teams": set(),
    "organizations": set(),
    "components": set(),
    "agents": set(),
    "reporting": set(),
    "threat-arsenal": set(),
    "integrations": set(),
    "settings": set(),
    "workspaces": {"custom_dashboards"},
}

#: OpenAEV sections that are a LIST screen with NO per-item detail route, so a
#: trailing id must be dropped rather than carried onto a path that 404s.
#:
#: An empty sub-set in the manifest above means "any second segment is valid",
#: which is right for the many sections whose detail page is
#: ``/<section>/<id>`` but wrong for these: they have no detail route at all.
#:
#: Kept deliberately minimal. Wrongly marking a section list-only would demote
#: a WORKING link, which is the exact failure mode this manifest exists to
#: avoid, so a section only belongs here once verified against the front
#: router. ``threat-arsenal`` is a single ``<Route path="threat-arsenal">``
#: with no ``:id`` child and no ``/*`` wildcard, unlike ``findings`` (which
#: declares ``findings/:findingId``) or the ``components/*`` style sections.
OPENAEV_LIST_ONLY_SECTIONS: frozenset[str] = frozenset({"threat-arsenal"})

# Known-bad -> known-good rewrites for OpenAEV routes, applied to the path
# after ``/admin/``. Corrections only run on routes that FAILED validation, so
# a rule is only useful when it fixes a first segment that is not in the
# manifest (or a second segment under a section with an explicit sub-set).
#
# That is why the v2 aliases under ``assets/`` and ``teams/`` are NOT listed:
# those sections accept any second segment (their detail pages are
# ``/<section>/<id>``), so ``assets/endpoints/<id>`` validates and never
# reaches the correction stage. It happens to be harmless - OpenAEV still
# declares those legacy paths as redirect routes.
OPENAEV_CORRECTION_RULES: dict[str, str] = {
    # v3 renames whose first segment no longer exists at all.
    "payloads": "threat-arsenal",
    "exercises": "simulations",
    "reports": "reporting",
    # ``workspaces`` has an explicit sub-set, so this one does reach the
    # correction stage.
    "workspaces/dashboards": "workspaces/custom_dashboards",
}

#: Root segment -> (manifest, corrections, supports_id_resolver). OpenCTI has a
#: universal ``/dashboard/id/<uuid>`` resolver and a ``/dashboard/search/<text>``
#: route, so an unfixable link can be salvaged. OpenAEV has neither, so an
#: unfixable OpenAEV link can only be demoted to plain text.
_PLATFORM_PREFIXES: tuple[str, ...] = ("dashboard", "admin")

#: XTM One's own case page (``ctem_cases.case_page_url``), on the ``FRONTEND_URL``
#: host (#3784). A model that writes it by hand doubles the host's first label or
#: leaves code in it; the guard rebuilds it on that host or, in a structured
#: field, drops a value that is not one well-formed case URL. In answer text
#: (#3792) such a link is demoted to plain text instead.
_CASE_ROUTE = "/ctem/cases/"

# A link that means a case page: the route then an id-like segment (eight hex
# characters at least). The case list, its board (``/ctem/cases/kanban``) and
# their queries are other pages, left to the rest of the pipeline.
_CASE_PAGE_RE = re.compile(r"/ctem/cases/[0-9a-f]{8}", re.IGNORECASE)

# Integration providers whose configured base URL points at a platform
# UI whose route structure is guarded here (``/dashboard/`` for OpenCTI,
# ``/admin/`` for OpenAEV).
PLATFORM_URL_PROVIDERS: tuple[str, ...] = ("opencti", "openaev")

# UUID (any version) — OpenCTI internal ids are UUIDs.
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)

# What OpenCTI's ``/dashboard/id/`` resolver resolves: a full internal id (a
# UUID) or a STIX id (``malware--<uuid>``). A short hex prefix of an id, or any
# other shorthand, resolves to nothing, so it is never validated (#3519).
_RESOLVABLE_ID_RE = re.compile(
    rf"(?:[a-z][a-z0-9-]*--)?{_UUID_RE.pattern}",
    re.IGNORECASE,
)

# Markdown link, raw absolute URL, or raw relative /dashboard, /admin or
# /ctem/cases path.
# The markdown alternative is first so its URL is consumed whole and
# never re-matched by the raw-URL alternatives. The relative
# alternative's lookbehind only excludes word chars and "/" (so paths
# embedded in hosts or longer paths never match) — a preceding "(" is
# fine: prose like "(/dashboard/...)" must still be guarded, and
# well-formed markdown targets are already consumed by the first
# alternative before the relative one is ever tried.
_URL_TOKEN_RE = re.compile(
    r"\[(?P<text>[^\]]*)\]\((?P<target>[^)\s]+)\)"
    r"|(?P<raw><?https?://[^\s<>\"']+>?)"
    r"|(?P<rel>(?<![\w/])/(?:dashboard|admin|ctem/cases)/[^\s<>)\]\"',]+)"
)

# A well-formed case page path: the route, one full case id, an optional query
# or fragment, nothing else (no quote, backtick or code after the id).
_CASE_PATH_RE = re.compile(
    rf"/ctem/cases/(?P<case>{_UUID_RE.pattern})/?(?:[?#][^\s<>\"'`]*)?",
    re.IGNORECASE,
)

# Fenced code blocks and inline code spans — never rewritten.
_CODE_SPAN_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)

# Trailing punctuation that belongs to prose, not the URL.
_TRAILING_PUNCT = ".,;:!?"


@dataclass
class URLGuardStats:
    """Counters for one ``guard_urls`` pass (useful for tests/telemetry)."""

    detected: int = 0
    validated: int = 0
    corrected: int = 0
    removed: int = 0


@dataclass
class _GuardContext:
    base_urls: list[tuple[str, str, str]]  # (base_url, netloc_lower, base_path)
    routes: dict[str, set[str]]
    corrections: dict[str, str]
    conversation_id: str | None
    run_id: str | None
    stats: URLGuardStats = field(default_factory=URLGuardStats)
    # XTM One's own base (``FRONTEND_URL``) as (base_url, netloc_lower, base_path),
    # the only host a case page lives on (#3784); ``None`` when it is not set.
    case_base: tuple[str, str, str] | None = None

    def routes_for(self, prefix: str) -> dict[str, set[str]]:
        """Manifest for a root segment (``dashboard`` -> OpenCTI, ``admin`` -> OpenAEV)."""
        return OPENAEV_ROUTE_MANIFEST if prefix == "admin" else self.routes

    def corrections_for(self, prefix: str) -> dict[str, str]:
        return OPENAEV_CORRECTION_RULES if prefix == "admin" else self.corrections

    def log_extra(self, **kw: object) -> dict[str, object]:
        extra: dict[str, object] = {}
        if self.conversation_id:
            extra["conversation_id"] = self.conversation_id
        if self.run_id:
            extra["run_id"] = self.run_id
        extra.update(kw)
        return extra


@dataclass
class _MatchedURL:
    base_url: str  # "" for relative URLs
    route_path: str  # path relative to the platform base, starts /<prefix>
    suffix: str  # original "?query#fragment" (preserved on rewrites)
    prefix: str = "dashboard"  # root segment: "dashboard" (OpenCTI) | "admin" (OpenAEV)
    # The URL's host is a subdomain of the platform host (a doubled label such
    # as ``ctem.ctem.example``) or a sibling of it (``ctem.ono.example`` for
    # ``ctem.octi.example``, #3813): the link is rebuilt on the platform base.
    host_repaired: bool = False
    # A mangled platform host that no single platform base explains (#3813):
    # the link cannot be rebuilt, so it is dropped or demoted, never shown.
    unsalvageable: bool = False

    @property
    def supports_salvage(self) -> bool:
        """Whether the platform offers an id resolver / search route.

        OpenCTI does (``/dashboard/id/<uuid>``, ``/dashboard/search/<text>``),
        so an unfixable link can be rewritten into something guaranteed valid.
        OpenAEV has neither, so an unfixable OpenAEV link must degrade to text
        rather than be pointed at a route that does not exist.
        """
        return self.prefix == "dashboard" and not self.unsalvageable


# ---------------------------------------------------------------------------
# JSON override loading (cached at first use)
# ---------------------------------------------------------------------------

_override_cache: tuple[dict[str, set[str]], dict[str, str]] | None = None


def _load_manifest() -> tuple[dict[str, set[str]], dict[str, str]]:
    """Return (routes, corrections) with the optional JSON override merged.

    The override file shape is ``{"routes": {"section": ["sub", ...]},
    "corrections": {"bad/path": "good/path"}}``. Routes are merged
    per-section (sets unioned, new sections added); corrections are
    merged with override entries winning. Cached after first load.
    """
    global _override_cache
    if _override_cache is not None:
        return _override_cache

    routes = {k: set(v) for k, v in OPENCTI_ROUTE_MANIFEST.items()}
    corrections = dict(CORRECTION_RULES)

    path = settings.url_guard_manifest_path
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            for section, subs in (data.get("routes") or {}).items():
                if not isinstance(section, str):
                    continue
                existing = routes.setdefault(section, set())
                if isinstance(subs, list):
                    existing.update(s for s in subs if isinstance(s, str))
            for bad, good in (data.get("corrections") or {}).items():
                if isinstance(bad, str) and isinstance(good, str):
                    corrections[bad.strip("/")] = good.strip("/")
            logger.info(
                "url_guard: merged manifest override from %s "
                "(%d sections, %d correction rules)",
                path,
                len(routes),
                len(corrections),
            )
        except Exception as exc:
            logger.warning(
                "url_guard: failed to load manifest override %s: %s — "
                "using built-in manifest",
                path,
                format_exception_message(exc),
            )

    _override_cache = (routes, corrections)
    return _override_cache


def reset_manifest_cache() -> None:
    """Drop the cached merged manifest (tests / config reloads)."""
    global _override_cache
    _override_cache = None


# ---------------------------------------------------------------------------
# Base URL collection helpers
# ---------------------------------------------------------------------------


def collect_base_urls_from_integrations(
    integrations: Iterable[Integration],
    platforms: Mapping[str, RegisteredPlatform] | None = None,
) -> list[str]:
    """Extract guarded-platform base URLs from Integration rows.

    Only providers in ``PLATFORM_URL_PROVIDERS`` are considered, and URL
    extraction reuses the hardened ``get_integration_public_url``
    (scheme/userinfo/control-character validation, secret-free).
    *platforms* (integration id -> registration reached on an internal URL,
    ``platforms_reached_internally``) puts such a platform on its registered
    URL, the one its links are shown on.
    """
    from app.services.integration_tools import get_integration_public_url

    urls: list[str] = []
    try:
        for integ in integrations:
            provider = (getattr(integ, "provider", "") or "").lower()
            if provider not in PLATFORM_URL_PROVIDERS:
                continue
            platform = platforms.get(str(integ.id)) if platforms else None
            url = get_integration_public_url(integ, platform)
            if url and url not in urls:
                urls.append(url)
    except Exception as exc:
        logger.warning("url_guard: base URL collection failed: %s", format_exception_message(exc))
    return urls


@dataclass(frozen=True)
class PlatformLinkBases:
    """What an answer's platform links are checked and shown against.

    ``urls`` are the guard's base URLs (:func:`guard_urls`); ``platforms`` the
    bound platforms XTM One reaches on an internal URL, whose links are moved
    onto their registered URL before anything is shown.
    """

    urls: list[str] = field(default_factory=list)
    platforms: tuple[RegisteredPlatform, ...] = ()


# The platforms whose integrations a registration creates. A link on one's
# internal URL is shown on its registered URL; only the first two have routes
# the guard validates.
_REGISTERED_PLATFORM_PROVIDERS: tuple[str, ...] = (*PLATFORM_URL_PROVIDERS, "opencrq")


async def collect_platform_link_bases(db: AsyncSession, integration_bindings: dict | None) -> PlatformLinkBases:
    """Load bound integrations: their guarded-platform base URLs, and the
    platforms among them reached on an internal URL.

    ``integration_bindings`` is the standard ``{provider: [ids] | id}``
    agent/GA bindings dict. Only the registered platforms' bindings are
    loaded. Keys are normalized to their base provider first: a flattened
    dict (``flatten_bindings``) names extra instances of the same provider
    ``opencti#2``, ``opencti#3``, … and every one of those instances'
    /dashboard links must be guardable, not just the first. Empty on any
    failure (the guard still validates relative ``/dashboard/`` paths
    without base URLs).
    """
    if not integration_bindings:
        return PlatformLinkBases()
    raw_ids: list[str] = []
    for provider, integ_ids in integration_bindings.items():
        provider_base = (provider or "").split("#", 1)[0].lower()
        if provider_base not in _REGISTERED_PLATFORM_PROVIDERS or not integ_ids:
            continue
        items = integ_ids if isinstance(integ_ids, list) else [integ_ids]
        raw_ids.extend(str(i) for i in items)
    if not raw_ids:
        return PlatformLinkBases()
    try:
        import uuid as _uuid

        from sqlalchemy import select

        from app.core.platform_identity import platforms_reached_internally
        from app.models.integration import Integration

        uuids = []
        for i in raw_ids:
            try:
                uuids.append(_uuid.UUID(i))
            except (ValueError, TypeError):
                continue
        if not uuids:
            return PlatformLinkBases()
        # One savepoint around the whole best-effort lookup: a failure is
        # rolled back to it, so the caller's transaction stays usable.
        async with db.begin_nested():
            result = await db.execute(select(Integration).where(Integration.id.in_(uuids)))
            integrations = list(result.scalars().all())
            platforms = await platforms_reached_internally(
                db, [i.id for i in integrations if getattr(i, "auth_type", None) == "platform_managed"]
            )
        return PlatformLinkBases(
            urls=collect_base_urls_from_integrations(integrations, platforms),
            platforms=tuple(platforms.values()),
        )
    except Exception as exc:
        logger.warning(
            "url_guard: failed to load integrations for base URLs: %s", format_exception_message(exc)
        )
        return PlatformLinkBases()


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------


def _match_platform_url(url: str, ctx: _GuardContext) -> _MatchedURL | None:
    """Return match info when ``url`` is a guardable platform URL.

    Relative URLs match when the path starts with ``/dashboard/``.
    Absolute URLs match when the origin equals a known platform base
    (host compared case-insensitively, base path honoured) AND the
    remaining path is a ``/dashboard`` route. Anything else returns
    ``None`` — it is never touched.
    """
    if url.startswith("/"):
        # Protocol-relative URLs (``//host/...``) are not platform paths.
        if url.startswith("//"):
            return None
        try:
            rel = urlparse(url)
        except ValueError:
            return None
        rel_prefix = _route_prefix(rel.path)
        if rel_prefix is None:
            return None
        # Carry ``?query#fragment`` separately so validation sees a clean
        # path and corrections preserve the suffix (same as absolute URLs).
        rel_suffix = (f"?{rel.query}" if rel.query else "") + (
            f"#{rel.fragment}" if rel.fragment else ""
        )
        return _MatchedURL(
            base_url="",
            route_path=rel.path,
            suffix=rel_suffix,
            prefix=rel_prefix,
        )
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    netloc = (parsed.netloc or "").lower()
    suffix = (f"?{parsed.query}" if parsed.query else "") + (
        f"#{parsed.fragment}" if parsed.fragment else ""
    )
    # Exact origins first: a subdomain repair only applies when no configured
    # base names the URL's host itself (two platforms may share a parent domain).
    exact = [b for b in ctx.base_urls if b[1] == netloc]
    for base_url, base_netloc, base_path in exact or ctx.base_urls:
        host_repaired = False
        if netloc != base_netloc:
            # The platform host with its first label written twice or more
            # (``ctem.ctem.example`` for ``ctem.example``) is a mangled link,
            # never another platform: it is rebuilt on the platform base below.
            if not _is_doubled_host(netloc, base_netloc):
                continue
            host_repaired = True
        path = parsed.path or "/"
        if base_path:
            if path == base_path:
                route_path = "/"
            elif path.startswith(base_path + "/"):
                route_path = path[len(base_path) :]
            else:
                continue
        else:
            route_path = path
        matched_prefix = _route_prefix(route_path)
        if matched_prefix is not None:
            return _MatchedURL(
                base_url=base_url,
                route_path=route_path,
                suffix=suffix,
                prefix=matched_prefix,
                host_repaired=host_repaired,
            )
        # Platform origin but not a guarded route under THIS base —
        # keep trying: another configured base on the same host may carry
        # a path prefix that does match (e.g. ``https://host`` and
        # ``https://host/opencti``). If none does, the URL is left
        # untouched.
        continue
    return _match_sibling_host(parsed.path or "/", netloc, suffix, ctx)


def _match_sibling_host(path: str, netloc: str, suffix: str, ctx: _GuardContext) -> _MatchedURL | None:
    """A guarded route on a host one label away from a platform host (#3813).

    A model that rewrites a platform link sometimes changes one label of its
    host (``ctem.ono.example.io`` for ``ctem.octi.example.io``): a host that
    does not exist. With a ``/dashboard`` or ``/admin`` route under the same
    registrable domain it is a mangled platform link, never an external site:
    rebuilt on the one base it can be (``host_repaired``), or flagged
    ``unsalvageable`` when several bases are one label away. A host on another
    domain returns ``None`` and is never touched.
    """
    if any(b[1] == netloc for b in ctx.base_urls):
        return None  # a registered platform host is never a mangled one
    candidates: list[tuple[str, str, str]] = []
    for base_url, base_netloc, base_path in ctx.base_urls:
        if not _is_sibling_host(netloc, base_netloc):
            continue
        if base_path:
            if not path.startswith(base_path + "/"):
                continue
            route_path = path[len(base_path) :]
        else:
            route_path = path
        if _route_prefix(route_path) is not None:
            candidates.append((base_url, route_path, base_netloc))
    if not candidates:
        return None
    base_url, route_path, _ = candidates[0]
    prefix = _route_prefix(route_path) or "dashboard"
    if len({c[2] for c in candidates}) > 1:
        return _MatchedURL(base_url="", route_path=route_path, suffix=suffix, prefix=prefix, unsalvageable=True)
    return _MatchedURL(base_url=base_url, route_path=route_path, suffix=suffix, prefix=prefix, host_repaired=True)


def _is_sibling_host(netloc: str, base_netloc: str) -> bool:
    """True when *netloc* is *base_netloc* with exactly one label changed, the
    registrable domain (its last two labels, port included) left as is."""
    labels = netloc.split(".")
    base_labels = base_netloc.split(".")
    if len(labels) != len(base_labels) or len(labels) < 3:
        return False
    if labels[-2:] != base_labels[-2:]:
        return False
    return sum(a != b for a, b in zip(labels, base_labels, strict=True)) == 1


def _is_doubled_host(netloc: str, base_netloc: str) -> bool:
    """True when *netloc* is *base_netloc* with its first label repeated."""
    if not netloc.endswith("." + base_netloc):
        return False
    first = base_netloc.split(".", 1)[0]
    extra = netloc[: -len(base_netloc) - 1].split(".")
    return bool(first) and all(label == first for label in extra)


def _route_prefix(path: str) -> str | None:
    """Return the guarded root segment of *path*, or ``None``.

    ``/dashboard/...`` is OpenCTI, ``/admin/...`` is OpenAEV. The bare section
    root (``/dashboard``, ``/admin``) also matches so a platform home link is
    recognised rather than left unguarded.
    """
    for prefix in _PLATFORM_PREFIXES:
        if path.startswith(f"/{prefix}/") or path in (f"/{prefix}", f"/{prefix}/"):
            return prefix
    return None


def _is_valid_route(route_path: str, ctx: _GuardContext, prefix: str) -> bool:
    """Validate the first two ``/<prefix>/<s1>/<s2>`` segments."""
    routes = ctx.routes_for(prefix)
    segments = [s for s in route_path.split("/") if s]
    # segments[0] == prefix guaranteed by _match_platform_url
    if len(segments) == 1:
        return True  # bare platform home
    s1 = segments[1]
    if s1 not in routes:
        return False
    if s1 == "id":
        # Universal resolver: it resolves a full id (UUID) or a STIX id only.
        # A short id prefix (``/dashboard/id/8b3cbfca``) is a dead link.
        return len(segments) >= 3 and _RESOLVABLE_ID_RE.fullmatch(segments[2]) is not None
    if prefix == "admin" and s1 in OPENAEV_LIST_ONLY_SECTIONS:
        # A list screen with no detail route: only the bare section is valid.
        # Without this, the empty sub-set below would accept any trailing id
        # and happily leave a link that 404s.
        return len(segments) == 2
    known_subs = routes[s1]
    if len(segments) == 2 or not known_subs:
        return True
    return segments[2] in known_subs


def _try_correct_route(route_path: str, ctx: _GuardContext, prefix: str) -> str | None:
    """Return a corrected route path, or ``None`` when not confidently fixable."""
    routes = ctx.routes_for(prefix)
    corrections = ctx.corrections_for(prefix)
    segments = [s for s in route_path.split("/") if s]
    if len(segments) < 2:
        return None
    inner = "/".join(segments[1:])  # path after "<prefix>/"

    # 1. Explicit data-driven rules (whole leading segments only).
    for bad, good in corrections.items():
        if inner == bad or inner.startswith(bad + "/"):
            remainder = inner[len(bad) :]
            # A rename landing on a LIST-ONLY section must DROP the trailing
            # id: carrying it over just moves the 404 to a new path (e.g.
            # /admin/payloads/<id> -> /admin/threat-arsenal/<id>, where the
            # Threat Arsenal has no per-action detail route).
            if prefix == "admin" and good.split("/")[0] in OPENAEV_LIST_ONLY_SECTIONS:
                remainder = ""
            candidate = f"/{prefix}/" + good + remainder
            if _is_valid_route(candidate, ctx, prefix):
                return candidate

    # 1b. A list-only section carrying extra segments (a hallucinated detail
    #     link such as /admin/threat-arsenal/<id>): truncate to the section
    #     root rather than demote, so the user still lands on the right screen.
    if (
        prefix == "admin"
        and len(segments) >= 3
        and segments[1] in OPENAEV_LIST_ONLY_SECTIONS
    ):
        return f"/{prefix}/{segments[1]}"

    if len(segments) >= 3:
        s1, s2 = segments[1], segments[2]

        # 2. Singular -> plural second segment (e.g. analyses/report).
        if s1 in routes and routes[s1] and s2 not in routes[s1]:
            plural = s2 + "s"
            if plural in routes[s1]:
                return "/" + "/".join([prefix, s1, plural, *segments[3:]])

        # 3. Wrong section, valid sub-section that exists in exactly one
        #    section (e.g. <anything>/indicators -> observations/indicators).
        owners = [sec for sec, subs in routes.items() if subs and s2 in subs]
        if len(owners) == 1 and owners[0] != s1:
            return "/" + "/".join([prefix, owners[0], s2, *segments[3:]])

    return None


def _extract_uuid(route_path: str) -> str | None:
    m = _UUID_RE.search(route_path)
    return m.group(0).lower() if m else None


def _meaningful_link_text(text: str) -> bool:
    """True when markdown link text is usable as a search query."""
    stripped = text.strip()
    if not stripped or len(stripped) < 3:
        return False
    return not stripped.lower().startswith(
        ("http://", "https://", "/dashboard", "/admin")
    )


def _process_platform_url(
    url: str, matched: _MatchedURL, ctx: _GuardContext
) -> str | None:
    """Run validate -> correct -> UUID-resolver fallback for one URL.

    Returns the URL to use (possibly unchanged), or ``None`` when the
    URL could not be salvaged (caller degrades to search link / text).
    """
    ctx.stats.detected += 1
    logger.debug(
        "url.detected", extra=ctx.log_extra(url=url, event="url.detected")
    )

    if matched.unsalvageable:
        ctx.stats.removed += 1
        logger.info("url.removed", extra=ctx.log_extra(url=url, event="url.removed", strategy="mangled_host"))
        return None

    if _is_valid_route(matched.route_path, ctx, matched.prefix):
        if matched.host_repaired:
            new_url = matched.base_url + matched.route_path + matched.suffix
            ctx.stats.corrected += 1
            logger.info(
                "url.corrected",
                extra=ctx.log_extra(
                    original_url=url,
                    corrected_url=new_url,
                    event="url.corrected",
                    strategy="host_repair",
                ),
            )
            return new_url
        ctx.stats.validated += 1
        logger.debug(
            "url.validated", extra=ctx.log_extra(url=url, event="url.validated")
        )
        return url

    corrected = _try_correct_route(matched.route_path, ctx, matched.prefix)
    if corrected is not None:
        new_url = matched.base_url + corrected + matched.suffix
        ctx.stats.corrected += 1
        logger.info(
            "url.corrected",
            extra=ctx.log_extra(
                original_url=url,
                corrected_url=new_url,
                event="url.corrected",
                strategy="route_rewrite",
            ),
        )
        return new_url

    # Universal fallback: any UUID-bearing deep link can be rewritten to
    # OpenCTI's ID resolver route, valid by construction for any type.
    # OpenAEV has no equivalent resolver, so an unfixable OpenAEV link is
    # demoted instead of being pointed at a route that does not exist.
    entity_uuid = _extract_uuid(matched.route_path) if matched.supports_salvage else None
    if entity_uuid:
        new_url = f"{matched.base_url}/dashboard/id/{entity_uuid}{matched.suffix}"
        ctx.stats.corrected += 1
        logger.info(
            "url.corrected",
            extra=ctx.log_extra(
                original_url=url,
                corrected_url=new_url,
                event="url.corrected",
                strategy="id_resolver",
            ),
        )
        return new_url

    ctx.stats.removed += 1
    logger.info("url.removed", extra=ctx.log_extra(url=url, event="url.removed"))
    return None


def _split_trailing_punct(url: str) -> tuple[str, str]:
    trailing = ""
    while url:
        ch = url[-1]
        if ch in _TRAILING_PUNCT:
            trailing = ch + trailing
            url = url[:-1]
        elif ch == ")" and url.count("(") < url.count(")"):
            # An unbalanced closing paren belongs to the surrounding
            # prose — "(see https://host/dashboard/...)" — not the URL,
            # so it must survive a URL rewrite instead of being eaten.
            trailing = ch + trailing
            url = url[:-1]
        else:
            break
    return url, trailing


def _guard_case_link_in_text(url: str, ctx: _GuardContext) -> tuple[str | None, bool]:
    """An XTM One case link written in answer text (#3792): (new URL or ``None``, handled).

    The case page check of :func:`_guard_case_link`, for a link a person reads
    in a free-text answer or run result; the case list and board pages are
    left to the rest of the pipeline. ``None`` means the caller demotes the link to text.
    """
    if _CASE_PAGE_RE.search(url) is None:
        return url, False
    return _guard_case_link(url, ctx)


def _replace_token(match: re.Match[str], ctx: _GuardContext) -> str:
    full = match.group(0)

    # ── Markdown link ──
    if match.group("target") is not None:
        text = match.group("text")
        target = match.group("target").strip("<>")
        new_case, handled = _guard_case_link_in_text(target, ctx)
        if handled:
            if new_case is None:
                return text or ""
            return full if new_case == target else f"[{text}]({new_case})"
        matched = _match_platform_url(target, ctx)
        if matched is None:
            return full  # external or unknown — never touched
        new_url = _process_platform_url(target, matched, ctx)
        if new_url is not None:
            return full if new_url == target else f"[{text}]({new_url})"
        # FR5 fallback: search link from meaningful text, else plain text.
        # Only OpenCTI has a /search/<text> route to fall back on.
        if matched.supports_salvage and _meaningful_link_text(text):
            search_url = (
                f"{matched.base_url}/dashboard/search/"
                f"{quote(text.strip(), safe='')}"
            )
            return f"[{text}]({search_url})"
        return text or ""

    # ── Raw absolute URL ──
    if match.group("raw") is not None:
        raw = match.group("raw")
        wrapped = raw.startswith("<") and raw.endswith(">")
        url, trailing = _split_trailing_punct(raw.strip("<>"))
        new_case, handled = _guard_case_link_in_text(url, ctx)
        if handled:
            if new_case is None:
                return f"`{url}`{trailing}"
            if new_case == url:
                return full
            return (f"<{new_case}>" if wrapped else new_case) + trailing
        matched = _match_platform_url(url, ctx)
        if matched is None:
            return full
        new_url = _process_platform_url(url, matched, ctx)
        if new_url is not None:
            if new_url == url:
                return full
            return (f"<{new_url}>" if wrapped else new_url) + trailing
        # Degrade to inline code so a broken URL never renders as an
        # active hyperlink while the text stays readable (FR5/FR6).
        return f"`{url}`{trailing}"

    # ── Raw relative /dashboard, /admin or /ctem/cases path ──
    url, trailing = _split_trailing_punct(match.group("rel"))
    new_case, handled = _guard_case_link_in_text(url, ctx)
    if handled:
        if new_case is None:
            return f"`{url}`{trailing}"
        return full if new_case == url else new_case + trailing
    matched = _match_platform_url(url, ctx)
    if matched is None:
        return full
    new_url = _process_platform_url(url, matched, ctx)
    if new_url is not None:
        return full if new_url == url else new_url + trailing
    return f"`{url}`{trailing}"


def _guard_segment(text: str, ctx: _GuardContext) -> str:
    return _URL_TOKEN_RE.sub(lambda m: _replace_token(m, ctx), text)


def _guard_text(text: str, ctx: _GuardContext) -> str:
    """*text* guarded outside its code blocks and inline code, left as written."""
    out: list[str] = []
    last = 0
    for m in _CODE_SPAN_RE.finditer(text):
        out.append(_guard_segment(text[last : m.start()], ctx))
        out.append(m.group(0))
        last = m.end()
    out.append(_guard_segment(text[last:], ctx))
    return "".join(out)


def _guard_context(
    base_urls: list[str] | None,
    *,
    conversation_id: str | None,
    run_id: str | None,
) -> _GuardContext:
    """The guard's context: the manifest, the parsed platform base URLs and XTM One's own base."""
    routes, corrections = _load_manifest()
    parsed_bases = [parsed for parsed in (_parse_base(b) for b in base_urls or []) if parsed is not None]
    return _GuardContext(
        base_urls=parsed_bases,
        routes=routes,
        corrections=corrections,
        conversation_id=conversation_id,
        run_id=run_id,
        case_base=_parse_base(getattr(settings, "frontend_url", "") or ""),
    )


def _parse_base(base: str) -> tuple[str, str, str] | None:
    """*base* as (base_url, netloc_lower, base_path), ``None`` when it is not an http(s) origin."""
    if not base:
        return None
    try:
        p = urlparse(base)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return base.rstrip("/"), p.netloc.lower(), (p.path or "").rstrip("/")


def _has_guardable_route(text: str) -> bool:
    """Whether *text* names a product route or an XTM One case page."""
    return _CASE_ROUTE in text or any(f"/{p}" in text for p in _PLATFORM_PREFIXES)


_HOST_RE = re.compile(r"https?://(?P<host>[^/\s<>\"'`]+)", re.IGNORECASE)


def _guard_case_link(value: str, ctx: _GuardContext) -> tuple[str | None, bool]:
    """An XTM One case link, held alone in a structured field (#3784) or written in text (#3792): (new value, handled).

    A link on the ``FRONTEND_URL`` host (or a host under it, such as
    ``ctem.ctem.<host>``: the case route exists on XTM One alone, so a label
    written before its host is a mangled link; or a relative ``/ctem/cases/``
    path) is rebuilt as
    ``<FRONTEND_URL>/ctem/cases/<id>``; one that is not a single well-formed case
    URL (a quote, code or a second token after the id) is dropped (``None``).
    A link on any other host is not XTM One's and is left alone (not handled).
    """
    base = ctx.case_base
    if base is None:
        return value, False
    base_url, base_netloc, base_path = base
    if value.startswith("/") and not value.startswith("//"):
        rest = value
    else:
        m = _HOST_RE.match(value)
        if m is None:
            return value, False
        host = m.group("host").lower()
        if host != base_netloc and not host.endswith("." + base_netloc):
            return value, False
        rest = value[m.end() :]
        if base_path and rest.startswith(base_path + "/"):
            rest = rest[len(base_path) :]
    ctx.stats.detected += 1
    matched = _CASE_PATH_RE.fullmatch(rest)
    if matched is None:
        ctx.stats.removed += 1
        logger.info("url.removed", extra=ctx.log_extra(url=value, event="url.removed", route="ctem_case"))
        return None, True
    new_url = f"{base_url}{_CASE_ROUTE}{matched.group('case').lower()}{rest[matched.end('case') :].lstrip('/')}"
    if new_url == value:
        ctx.stats.validated += 1
        return value, True
    ctx.stats.corrected += 1
    logger.info(
        "url.corrected",
        extra=ctx.log_extra(original_url=value, corrected_url=new_url, event="url.corrected", strategy="case_page"),
    )
    return new_url, True


def guard_urls(
    text: str,
    base_urls: list[str] | None,
    *,
    conversation_id: str | None = None,
    run_id: str | None = None,
    stats_out: URLGuardStats | None = None,
) -> str:
    """Validate / auto-correct platform URLs in a final assistant response.

    Pipeline per detected platform URL: validate route -> data-driven
    correction -> UUID resolver fallback -> search-link / plain-text
    degradation. External URLs, code blocks, and inline code are never
    modified. Fail-open: any internal error returns ``text`` unchanged.

    Args:
        text: final assistant response (markdown).
        base_urls: known platform base URLs (from the agent's bound
            OpenCTI / OpenAEV integrations). May be empty — relative
            ``/dashboard/...`` paths are still validated.
        conversation_id / run_id: correlation ids for telemetry.
        stats_out: optional mutable stats receiver (tests/telemetry).
    """
    if not settings.url_guard_enabled:
        return text
    if not text or not _has_guardable_route(text):
        return text  # fast bail-out — nothing guardable present (FR7)

    try:
        ctx = _guard_context(base_urls, conversation_id=conversation_id, run_id=run_id)

        # Skip code blocks / inline code: process only non-code slices.
        guarded = _guard_text(text, ctx)

        if stats_out is not None:
            stats_out.detected = ctx.stats.detected
            stats_out.validated = ctx.stats.validated
            stats_out.corrected = ctx.stats.corrected
            stats_out.removed = ctx.stats.removed
        return guarded
    except Exception as exc:
        logger.warning(
            "url_guard: post-processing failed — returning original text: %s",
            format_exception_message(exc),
            exc_info=True,
        )
        return text


def _guard_json_value(value: object, ctx: _GuardContext, *, drop: bool = True) -> tuple[object, bool]:
    """*value* with its platform URLs guarded, and whether it is kept.

    A string that is one platform URL is validated, corrected or, when it
    cannot be salvaged, dropped (its key removed): a structured field such as
    ``source_ref.url`` takes a link or nothing, never a search page or inline
    code. Without *drop* such a value is guarded like answer text instead,
    so the key stays. Any other string is guarded like answer text, its code
    blocks and inline code left as written.
    """
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in value.items():
            new, keep = _guard_json_value(item, ctx, drop=drop)
            if keep:
                out[key] = new
        return out, True
    if isinstance(value, list):
        items = [_guard_json_value(item, ctx, drop=drop) for item in value]
        return [new for new, keep in items if keep], True
    if not isinstance(value, str) or not _has_guardable_route(value):
        return value, True
    stripped = value.strip()
    if drop and _CASE_ROUTE in stripped and stripped and not any(ch.isspace() for ch in stripped):
        new_case, handled = _guard_case_link(stripped, ctx)
        if handled:
            return (new_case, True) if new_case is not None else (None, False)
    if drop and stripped and "`" not in stripped and not any(ch.isspace() for ch in stripped):
        matched = _match_platform_url(stripped, ctx)
        if matched is not None:
            new_url = _process_platform_url(stripped, matched, ctx)
            return (new_url, True) if new_url is not None else (None, False)
    return _guard_text(value, ctx), True


def _breaks_schema(guarded: object, original: object, schema: dict[str, Any]) -> bool:
    """Whether *guarded* is off *schema* while *original* met it."""
    from jsonschema import Draft7Validator  # type: ignore[import-untyped]

    from app.services.output_schema_validation import output_schema_errors, output_schema_validator

    validator = output_schema_validator(schema, Draft7Validator)
    if output_schema_errors(validator, original, limit=1):
        return False
    return bool(output_schema_errors(validator, guarded, limit=1))


def is_json_payload(text: str) -> bool:
    """Whether *text* parses as one JSON object or array."""
    stripped = text.strip() if text else ""
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        json.loads(stripped)
    except ValueError:
        return False
    return True


def guard_json_urls(
    text: str,
    base_urls: list[str] | None,
    *,
    conversation_id: str | None = None,
    run_id: str | None = None,
    stats_out: URLGuardStats | None = None,
    schema: dict[str, Any] | None = None,
) -> str:
    """Validate / auto-correct platform URLs inside a structured JSON answer.

    The JSON twin of :func:`guard_urls` (#3519): every string value goes
    through the same pipeline; a value that is a single platform URL the
    guard cannot salvage loses its key. When *schema* is given and removing
    those values would break a payload that met it (a required property, a
    minimum item count), they are kept and guarded like answer text instead.
    *text* is returned unchanged when it is not JSON, carries no platform
    route, or nothing changed; otherwise it is re-serialized the way the
    structured-output repair writes it. Fail-open like :func:`guard_urls`.
    """
    if not settings.url_guard_enabled:
        return text
    if not text or not _has_guardable_route(text):
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    try:
        ctx = _guard_context(base_urls, conversation_id=conversation_id, run_id=run_id)
        guarded, _keep = _guard_json_value(payload, ctx)
        if schema and _breaks_schema(guarded, payload, schema):
            ctx = _guard_context(base_urls, conversation_id=conversation_id, run_id=run_id)
            guarded, _keep = _guard_json_value(payload, ctx, drop=False)
        if stats_out is not None:
            stats_out.detected = ctx.stats.detected
            stats_out.validated = ctx.stats.validated
            stats_out.corrected = ctx.stats.corrected
            stats_out.removed = ctx.stats.removed
        if guarded == payload:
            return text
        return json.dumps(guarded, indent=2, ensure_ascii=False)
    except Exception as exc:
        logger.warning(
            "url_guard: JSON post-processing failed — returning original text: %s",
            format_exception_message(exc),
            exc_info=True,
        )
        return text


def show_platform_links(text: str, platforms: Iterable[RegisteredPlatform]) -> str:
    """*text* with every link on the internal URL of one of *platforms* moved onto its
    registered URL. Code blocks and inline code are left as written, like
    the guard leaves them: a configuration snippet may name the internal URL on
    purpose."""
    from app.core.platform_identity import show_on_public_urls

    reached = tuple(platforms)
    if not text or not reached:
        return text
    out: list[str] = []
    last = 0
    for m in _CODE_SPAN_RE.finditer(text):
        out.append(show_on_public_urls(text[last : m.start()], reached))
        out.append(m.group(0))
        last = m.end()
    out.append(show_on_public_urls(text[last:], reached))
    return "".join(out)


async def finalize_platform_links(
    text: str,
    resolve_bases: Callable[[], Awaitable[PlatformLinkBases | list[str]]],
    *,
    conversation_id: str | None = None,
    run_id: str | None = None,
    guard: bool = True,
    json_payload: bool = False,
    schema: dict[str, Any] | None = None,
) -> str:
    """The platform links of an answer as a person is shown them.

    Links on the internal URL of a bound platform are moved onto its
    registered URL, then :func:`guard_urls` validates the ``/dashboard``
    links and the XTM One case links (:func:`guard_json_urls` for a structured JSON result,
    *json_payload* when the text parses as JSON; *schema* is the output
    schema a removed field must not break). Both are the answer's URL
    post-processing, off with
    ``URL_GUARD_ENABLED=false``. *resolve_bases* costs a query, so it only
    runs for a text that carries a link at all. ``guard=False`` only moves
    the links, for a text the guard never rewrote (a failed run's summary).
    """
    if not text or not settings.url_guard_enabled:
        return text
    # A structured result is guarded on every platform route (an OpenAEV
    # ``/admin`` field too); answer text keeps its ``/dashboard`` trigger and
    # adds XTM One's own case pages (#3792).
    guard = guard and ("/dashboard" in text or _CASE_ROUTE in text or (json_payload and _has_guardable_route(text)))
    if not guard and "://" not in text:
        return text
    bases = await resolve_bases()
    if not isinstance(bases, PlatformLinkBases):
        bases = PlatformLinkBases(urls=list(bases or []))
    try:
        text = show_platform_links(text, bases.platforms)
    except Exception as exc:
        logger.warning(
            "url_guard: could not show the platform links on their registered URLs: %s",
            format_exception_message(exc),
            exc_info=True,
        )
    if guard and json_payload and is_json_payload(text):
        text = guard_json_urls(text, bases.urls, conversation_id=conversation_id, run_id=run_id, schema=schema)
    elif guard:
        text = guard_urls(text, bases.urls, conversation_id=conversation_id, run_id=run_id)
    return text
