# SPDX-License-Identifier: Apache-2.0
"""Which inject expectations a tenant's security platforms and collectors can answer (#6171).

OpenAEV's scenario healthcheck reports ``SECURITY_SYSTEM_COLLECTOR`` ``EMPTY`` in ``ERROR`` as soon as ONE
enabled inject carries a PREVENTION, DETECTION or LOGGING expectation that no collector can answer
(``HealthCheckUtils.hasExpectationWithoutCollector``): a collector answers an expectation when it supports
its type (``Collector.supportsExpectationType``: the declared ``collector_supported_expectation_types``,
else DETECTION and PREVENTION; ``GET /api/collectors`` does not return the declared types, so a collector
read there is taken as answering every type) and manages a security platform of one of the expected
platform types (an empty scope accepts any platform, ``InjectExpectationUtils.isOnExpectedPlatform``).

This module mirrors that rule per inject, so a caller can say WHICH expectation of WHICH inject is
uncovered (the validation card, :mod:`app.services.ctem.validation.validation_healthcheck`) and leave out, when an
inject is created, a LOGGING expectation no collector of the tenant declares (the inject tools). Pure
helpers first, then the reads, which never raise.

Two things that rule does not say (#6171, reopened). "Covered" is what is registered and declared, never
whether the collector works: :meth:`TenantCoverage.run_state` judges the last runs of the collectors the given
expectations need. And a LOGGING expectation no collector answers fails the healthcheck, but OpenAEV creates no
result for it at launch, so it never makes a run unscored: only :data:`SCORED_TYPES` do.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

#: The expectation types that wait for a collector (OpenAEV ``collectorAnsweredType``).
COLLECTOR_TYPES = ("PREVENTION", "DETECTION", "LOGGING")
#: Those whose missing collector leaves a run unscored; OpenAEV skips an unanswered LOGGING at launch.
SCORED_TYPES = frozenset({"PREVENTION", "DETECTION"})
#: What a collector that declared no type answers (OpenAEV ``LEGACY_SUPPORTED_EXPECTATION_TYPES``).
LEGACY_SUPPORTED = frozenset({"DETECTION", "PREVENTION"})
#: How recent a collector's last execution must be to say it runs.
RECENT_RUN = timedelta(hours=2)
#: Platform types that raise no alert: their collector says nothing about an expectation that names no platform.
_NO_ALERT_PLATFORMS = frozenset({"VULNERABILITY_SCANNER"})
#: What :meth:`TenantCoverage.run_state` answers.
RUNNING = "running"
STOPPED = "stopped"
UNREAD = "unread"
NO_COLLECTOR = "no_collector"


def _ref_id(ref: object) -> str:
    if isinstance(ref, Mapping):
        return str(ref.get("collector_id") or ref.get("id") or "").strip()
    return str(ref or "").strip()


def _platform_of(collector: Mapping[str, Any]) -> str:
    """The security platform id an older OpenAEV's collector record carries, or ``""`` (pure)."""
    ref = collector.get("collector_security_platform")
    if isinstance(ref, Mapping):
        return str(ref.get("asset_id") or ref.get("id") or "").strip()
    return str(ref or "").strip()


def supported_types(collector: Mapping[str, Any] | None) -> frozenset[str]:
    """The expectation types *collector* answers (pure).

    A record that carries ``collector_supported_expectation_types`` answers its declared types, or the
    legacy pair when the list is empty (what OpenAEV applies to a collector that declared nothing). A
    record without the field, or no record, says nothing about its types: OpenAEV's ``CollectorOutput``
    (``GET /api/collectors``) does not serialise them, so such a collector is read as answering every
    collector type and only its platform scope decides.
    """
    if collector is None or "collector_supported_expectation_types" not in collector:
        return frozenset(COLLECTOR_TYPES)
    declared = collector.get("collector_supported_expectation_types")
    types = {str(t).strip().upper() for t in declared or [] if str(t or "").strip()}
    return frozenset(types) if types else LEGACY_SUPPORTED


@dataclass(frozen=True)
class CollectorRun:
    """One collector managing a security platform: what it answers and when it last ran."""

    name: str
    types: frozenset[str]
    #: Whether OpenAEV said which types it answers; :func:`supported_types` assumes every type otherwise.
    declared: bool
    #: Whether its record was read: an unread collector is neither running nor stopped.
    read: bool
    last_run: datetime | None

    def state(self, now: datetime | None = None) -> str:
        """:data:`RUNNING`, :data:`STOPPED` (no recent run) or :data:`UNREAD`."""
        if not self.read:
            return UNREAD
        recent = self.last_run is not None and (now or datetime.now(UTC)) - self.last_run <= RECENT_RUN
        return RUNNING if recent else STOPPED


@dataclass
class TenantCoverage:
    """What the tenant's collectors answer, per security platform type (``answers``), and when they ran."""

    #: ``{platform type: expectation types a collector managing a platform of that type answers}``.
    answers: dict[str, set[str]] = field(default_factory=dict)
    #: Every registered security platform type, with or without a collector.
    registered: set[str] = field(default_factory=set)
    #: ``{platform type: {collector id: the collector}}``.
    collectors: dict[str, dict[str, CollectorRun]] = field(default_factory=dict)

    def covers(self, expectation_type: str, scope: Iterable[str]) -> bool:
        """Whether some collector answers *expectation_type* on a platform of *scope* (empty: any)."""
        wanted = {str(t).strip().upper() for t in scope if str(t or "").strip()}
        return any(
            expectation_type in types for platform, types in self.answers.items() if not wanted or platform in wanted
        )

    def _needed(self, expectation_type: str, scope: Iterable[str]) -> dict[str, CollectorRun]:
        """The collectors *expectation_type* on *scope* waits for: those answering it, else those on its platforms."""
        wanted = {str(t).strip().upper() for t in scope if str(t or "").strip()}
        found = {
            cid: c
            for platform, held in self.collectors.items()
            if (platform in wanted if wanted else platform not in _NO_ALERT_PLATFORMS)
            for cid, c in held.items()
        }
        return {cid: c for cid, c in found.items() if expectation_type in c.types} or found

    def run_state(self, expectations: Iterable[tuple[str, Iterable[str]]], *, now: datetime | None = None) -> str:
        """Whether the collectors these ``(type, scope)`` *expectations* need run (pure, #6171).

        :data:`RUNNING` only when every one of them ran recently: another collector of the tenant says nothing
        about them. One that did not is :data:`STOPPED`; else one that was not read is :data:`UNREAD`.
        :data:`NO_COLLECTOR` when they need none that is registered.
        """
        needed: dict[str, CollectorRun] = {}
        for kind, scope in expectations:
            needed.update(self._needed(kind, scope))
        states = {c.state(now) for c in needed.values()}
        return next((s for s in (STOPPED, UNREAD, RUNNING) if s in states), NO_COLLECTOR)

    def declares_logging(self, scope: Iterable[str]) -> bool:
        """Whether some collector on *scope* (empty: any) is known to answer LOGGING, never assumed (pure)."""
        return any(c.declared and "LOGGING" in c.types for c in self._needed("LOGGING", scope).values())

    def logging_gaps(self, rows: object) -> list[Mapping[str, Any]]:
        """:func:`logging_unscored` of *rows* for this tenant (pure)."""
        return logging_unscored(rows, self)

    def collectors_run(self, unscored: Iterable[Uncovered], rows: object) -> bool:
        """Whether the collectors a launch of *rows* needs ran recently (pure, #6171).

        Its *unscored* expectations are asked first: theirs is the collector a repair would be for. When they
        need no registered collector, the scored expectations of *rows* answer. An unread run is not a run.
        """
        state = self.run_state((u.expectation_type, u.scope) for u in unscored)
        if state == NO_COLLECTOR:
            state = self.run_state(
                pair for row in _inject_rows(rows) for pair in collector_expectations(row) if pair[0] in SCORED_TYPES
            )
        return state == RUNNING


def _parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def tenant_coverage(platforms: object, collectors: object) -> TenantCoverage:
    """The :class:`TenantCoverage` of ``GET /api/security_platforms`` and ``GET /api/collectors`` answers (pure).

    A platform's collectors are its ``security_platform_collectors`` (ids or objects); a collector entry
    that still carries ``collector_security_platform`` (an older OpenAEV) is bound to that platform too.
    """
    by_id: dict[str, Mapping[str, Any]] = {}
    for c in collectors if isinstance(collectors, list) else []:
        if isinstance(c, Mapping) and _ref_id(c):
            by_id[_ref_id(c)] = c
    out = TenantCoverage()
    bound: dict[str, set[str]] = {}
    for sp in platforms if isinstance(platforms, list) else []:
        if not isinstance(sp, Mapping) or not isinstance(sp.get("security_platform_type"), str):
            continue
        kind = sp["security_platform_type"].strip().upper()
        out.registered.add(kind)
        platform_id = str(sp.get("asset_id") or sp.get("security_platform_id") or "").strip()
        ids = {_ref_id(r) for r in sp.get("security_platform_collectors") or [] if _ref_id(r)}
        if platform_id:
            ids |= {cid for cid, c in by_id.items() if _platform_of(c) == platform_id}
        bound.setdefault(kind, set()).update(ids)
    for kind, ids in bound.items():
        for cid in ids:
            collector = by_id.get(cid)
            out.answers.setdefault(kind, set()).update(supported_types(collector))
            out.collectors.setdefault(kind, {})[cid] = CollectorRun(
                name=str((collector or {}).get("collector_name") or cid),
                types=supported_types(collector),
                declared=collector is not None and "collector_supported_expectation_types" in collector,
                read=collector is not None,
                last_run=_parse_time((collector or {}).get("collector_last_execution")),
            )
    return out


@dataclass(frozen=True)
class Uncovered:
    """One expectation of one inject that no collector of the tenant can answer."""

    inject_id: str
    inject_title: str
    expectation_type: str
    scope: tuple[str, ...]

    @property
    def scored(self) -> bool:
        """Whether it leaves the run unscored: never a LOGGING one (:data:`SCORED_TYPES`)."""
        return self.expectation_type in SCORED_TYPES


def _inject_rows(rows: object) -> list[Mapping[str, Any]]:
    items = rows.get("content") if isinstance(rows, Mapping) else rows
    return [r for r in items if isinstance(r, Mapping)] if isinstance(items, list) else []


def collector_expectations(row: Mapping[str, Any]) -> list[tuple[str, tuple[str, ...]]]:
    """The ``(type, platform scope)`` of each expectation of one inject row that waits for a collector (pure)."""
    content = row.get("inject_content")
    expectations = content.get("expectations") if isinstance(content, Mapping) else None
    out: list[tuple[str, tuple[str, ...]]] = []
    for e in expectations if isinstance(expectations, list) else []:
        if not isinstance(e, Mapping):
            continue
        kind = str(e.get("expectation_type") or "").strip().upper()
        if kind in COLLECTOR_TYPES:
            scope = e.get("expectation_expected_security_platform_types") or []
            out.append((kind, tuple(str(t).strip().upper() for t in scope if str(t or "").strip())))
    return out


def logging_unscored(rows: object, coverage: TenantCoverage) -> list[Mapping[str, Any]]:
    """The ENABLED injects of *rows* with a LOGGING expectation no collector is known to answer (pure, #6171).

    OpenAEV may not return which types a collector answers: such a collector counts here, since a healthcheck
    in error with every other expectation answered most likely comes from it.
    """
    return [
        row
        for row in _inject_rows(rows)
        if row.get("inject_enabled") is not False
        and any(k == "LOGGING" and not coverage.declares_logging(s) for k, s in collector_expectations(row))
    ]


def uncovered_expectations(rows: object, coverage: TenantCoverage) -> list[Uncovered]:
    """The expectations of the ENABLED injects of *rows* that *coverage* cannot answer, in order (pure).

    *rows* is a ``GET /api/scenarios/{id}/injects`` answer (list or page). A disabled inject is never
    played, so OpenAEV's healthcheck skips it and so does this.
    """
    out: list[Uncovered] = []
    for row in _inject_rows(rows):
        if row.get("inject_enabled") is False:
            continue
        seen: set[str] = set()
        for kind, scope in collector_expectations(row):
            if kind not in seen and not coverage.covers(kind, scope):
                seen.add(kind)
                out.append(
                    Uncovered(
                        inject_id=str(row.get("inject_id") or ""),
                        inject_title=str(row.get("inject_title") or row.get("inject_id") or "unnamed inject"),
                        expectation_type=kind,
                        scope=scope,
                    )
                )
    return out


def coverage_words(uncovered: list[Uncovered], registered: Iterable[str]) -> str:
    """The words of an uncovered set, e.g. Logging and Detection on 1 inject (Nuclei CVE) ... (pure)."""
    kinds: list[str] = []
    injects: list[str] = []
    for u in uncovered:
        if u.expectation_type not in kinds:
            kinds.append(u.expectation_type)
        if u.inject_title not in injects:
            injects.append(u.inject_title)
    names = [k.capitalize() for k in kinds]
    kind_words = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    shown = ", ".join(injects[:3]) + (f" and {len(injects) - 3} more" if len(injects) > 3 else "")
    noun = "inject" if len(injects) == 1 else "injects"
    platforms = ", ".join(sorted({str(t).upper() for t in registered})) or "none"
    return (
        f"{kind_words} on {len(injects)} {noun} ({shown}) match no security platform whose collector "
        f"answers them (registered: {platforms})"
    )


def logging_unanswered(
    expectations: list[dict[str, Any]], coverage: TenantCoverage | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split *expectations* into ``(kept, left_out)``: LOGGING no collector of the tenant answers is left out (pure).

    An empty scope included: OpenAEV fails such an inject's healthcheck whatever the scope says. *coverage*
    ``None`` (not read) decides nothing.
    """
    if coverage is None:
        return list(expectations), []
    kept: list[dict[str, Any]] = []
    left_out: list[dict[str, Any]] = []
    for e in expectations:
        scope = e.get("expectation_expected_security_platform_types") or []
        unanswered = e.get("expectation_type") == "LOGGING" and not coverage.covers("LOGGING", scope)
        (left_out if unanswered else kept).append(e)
    return kept, left_out


async def read_registered_types(base_url: str, headers: Any, *, api: Any = None) -> set[str] | None:
    """The security platform types registered in the tenant, ``None`` when they cannot be read (logged).

    *api* is the caller's own ``_api`` when it has one.
    """
    from ._common import _api, _search_body

    try:
        resp, err = await (api or _api)(
            base_url,
            headers,
            "post",
            "/api/security_platforms/search",
            "search security platforms for expectations scope",
            json=_search_body(size=500),
            retry_transient=True,
        )
        if err or resp is None:
            logger.warning(
                "Could not read the security platforms to scope an inject's expectations (%s); "
                "the inject keeps the contract's predefined ones",
                err or "no response",
            )
            return None
        data = resp.json()
    except Exception:
        logger.warning("Failed to read the security platforms", exc_info=True)
        return None
    items = data.get("content") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None
    return {
        str(p["security_platform_type"]).upper()
        for p in items
        if isinstance(p, dict) and isinstance(p.get("security_platform_type"), str)
    }


#: What an inject with no expectation costs, said on every create answer that leaves one without (#6665).
NO_EXPECTATION_COST = "it measures nothing and a case launch leaves it out"


async def scoped_default_expectations(
    base_url: str, headers: Any, content_json: str | None, *, seeded: bool = False
) -> tuple[list[dict[str, Any]], str]:
    """The expectations to WRITE on a created inject whose caller names none, and the line saying what is stored.

    One rule for every inject creation path (#2378, #5163, #6171, #6665): the contract's default
    (``_contract_default_expectations``) when it has one; else its predefined set minus the PREVENTION,
    DETECTION and LOGGING expectations scoped to platform types the tenant has not registered, and minus a
    LOGGING expectation no collector of the tenant declares (empty scope included). Nothing measurable left
    keeps the whole predefined set, so the inject still runs; platforms that cannot be read keep it too.

    OpenAEV seeds a contract's defaults only on an inject whose WHOLE content is empty (``InjectService``), so
    the set is always returned for the caller to write (#6665). *seeded* True says the content sent is empty:
    OpenAEV then seeds the same set together with the contract's other default fields, which a written
    ``expectations`` key would suppress, so an unreduced set is left to it (``[]``). An empty answer otherwise
    means the inject carries no expectation, and the line says so.
    """
    from .core import (
        _PLATFORM_SCOPED_EXPECTATION_TYPES,
        _contract_default_expectations,
        _contract_predefined_expectations,
        _expectations_for_registered_platforms,
        _left_out_line,
    )

    if content_json is None:
        if seeded:
            return [], (
                "Expectations not checked: the injector contract could not be read; OpenAEV stores the ones it "
                "predefines, if any. Read the inject back before a launch."
            )
        return [], (
            "No expectation stored: the injector contract could not be read, so its predefined ones could not be "
            f"written. This inject carries none: {NO_EXPECTATION_COST}. Pass `expectations` explicitly."
        )

    def stored(expectations: list[dict[str, Any]], lines: list[str]) -> tuple[list[dict[str, Any]], str]:
        names = ", ".join(str(e.get("expectation_type")) for e in expectations)
        return expectations, " ".join([*lines, f"Expectations stored: {names}."])

    def whole_set(lines: list[str]) -> tuple[list[dict[str, Any]], str]:
        return ([], " ".join(lines)) if seeded else stored(predefined, lines)

    defaults = _contract_default_expectations(content_json)
    if defaults:
        return stored(defaults, [])
    predefined = _contract_predefined_expectations(content_json)
    if not predefined:
        return [], (
            f"No expectation stored: this injector contract predefines none. This inject carries none: "
            f"{NO_EXPECTATION_COST}."
        )
    scoped = any(
        e.get("expectation_type") in _PLATFORM_SCOPED_EXPECTATION_TYPES
        and e.get("expectation_expected_security_platform_types")
        for e in predefined
    )
    has_logging = any(e.get("expectation_type") == "LOGGING" for e in predefined)
    if not scoped and not has_logging:
        return whole_set([])
    registered = await read_registered_types(base_url, headers)
    if registered is None:
        return whole_set(
            [
                "The security platforms of this OpenAEV could not be read, so the contract's whole predefined set "
                "is kept; some of it may never be scored."
            ]
        )
    kept, left_out = _expectations_for_registered_platforms(content_json, registered)
    logging_out: list[dict[str, Any]] = []
    if any(e.get("expectation_type") == "LOGGING" for e in kept):
        kept, logging_out = logging_unanswered(kept, await read_tenant_coverage(base_url, headers))
    if not left_out and not logging_out:
        return whole_set([])
    lines = [_left_out_line(left_out, registered, kept=bool(kept))] if left_out else []
    if logging_out:
        lines.append(
            ("LOGGING left out" if kept else "LOGGING cannot be met (kept: nothing else is predefined)")
            + ": no collector of this OpenAEV declares the LOGGING expectation type, so OpenAEV's healthcheck "
            + ("would fail" if kept else "fails")
            + " the scenario on it (security system collector)."
        )
    return stored(kept, lines) if kept else whole_set(lines)


# ── Expectations nothing registered can score (#6665) ──

#: The most injects one results answer names as not measurable.
_MAX_UNMEASURABLE_ROWS = 20


def split_measurable(row: object, registered: Iterable[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(measurable, unmeasurable)`` expectations of one inject row, from its stored content (pure, #6665).

    Unmeasurable: a PREVENTION, DETECTION or LOGGING expectation scoped to security platform types none of
    which is *registered*. It expires as missed whatever the defences do, so it proves nothing. An expectation
    with no scope, or whose platform is registered and its collector silent, is measurable: that one is a fault
    to repair.
    """
    from .core import _unmeetable_platform_types

    content = row.get("inject_content") if isinstance(row, Mapping) else None
    items = content.get("expectations") if isinstance(content, Mapping) else None
    known = {str(t).upper() for t in registered}
    measurable: list[dict[str, Any]] = []
    unmeasurable: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, Mapping):
            e = dict(item)
            (unmeasurable if _unmeetable_platform_types(e, known) else measurable).append(e)
    return measurable, unmeasurable


def reads_findings_only(row: object, registered: Iterable[str]) -> bool:
    """Whether an inject's ONLY expectations are unmeasurable, so its findings are all it answers (pure, #6665).

    False when the tenant registers no security platform at all: the whole security stack is missing then, a
    fault of the run and not of one step (#5302).
    """
    known = list(registered)
    measurable, unmeasurable = split_measurable(row, known)
    return bool(known) and bool(unmeasurable) and not measurable


async def unmeasurable_results_line(api: Any, base_url: str, headers: Any, exercise_id: str) -> str:
    """The line of a simulation's results naming the expectations nothing registered can score, or ``""`` (#6665).

    They are listed by OpenAEV as failed once expired. The reader of the results writes the case's validation
    and its detection gaps, so the answer says to leave them out. *api* is the calling module's ``_api``.
    Never raises: an unreadable inject or platform list adds nothing.
    """
    try:
        resp, err = await api(base_url, headers, "get", f"/api/exercises/{exercise_id}/injects", "inject expectations")
        rows = _inject_rows(resp.json()) if not err and resp is not None else []
        if not any(split_measurable(row, ())[1] for row in rows):
            return ""
        registered = await read_registered_types(base_url, headers, api=api)
    except Exception:
        logger.info("Unmeasurable expectations of simulation %s not read", exercise_id, exc_info=True)
        return ""
    if registered is None:
        return ""
    named: list[str] = []
    for row in rows:
        unmeasurable = split_measurable(row, registered)[1]
        if unmeasurable:
            kinds = "; ".join(
                f"{e['expectation_type']} expects {', '.join(e['expectation_expected_security_platform_types'])}"
                for e in unmeasurable
            )
            named.append(f"{row.get('inject_title') or row.get('inject_id') or 'unnamed inject'} ({kinds})")
    if not named:
        return ""
    more = len(named) - _MAX_UNMEASURABLE_ROWS
    shown = ", ".join(named[:_MAX_UNMEASURABLE_ROWS]) + (f" and {more} more" if more > 0 else "")
    return (
        f"Not measurable on this OpenAEV: {shown}. No security platform of those types is registered (registered: "
        f"{', '.join(sorted(registered)) or 'none'}), so these expectations expire as failed whatever the defences "
        "do. Leave them out of the verdict: never a failed validation, a proven exposure or a detection gap. What "
        "these injects found stays usable (search_openaev_findings with inject_id)."
    )


# ── Why the collector check fails, for the agent that reads it (#6171) ──

#: The healthcheck type OpenAEV raises for an expectation no collector answers.
_COLLECTOR_CHECK = "SECURITY_SYSTEM_COLLECTOR"
#: The most injects, and collectors, one healthcheck answer names.
_MAX_REASON_NAMES = 5
_MAX_REASON_TITLE_CHARS = 80
_REASON_UNREAD = (
    f"Why {_COLLECTOR_CHECK} is in error: not read (the injects, the security platforms or the collectors could "
    "not be read). It does not say that a collector is down."
)
_STATE_WORDS = {RUNNING: "running", STOPPED: "no recent run", UNREAD: "last run not read"}


def _named(injects: Iterable[tuple[str, str]]) -> str:
    """``2 injects: A (id), B (id)``, each inject once, the names capped and the rest counted (pure)."""
    titles: dict[str, str] = {}
    for inject_id, title in injects:
        text = " ".join(str(title or "unnamed inject").split())
        titles.setdefault(
            inject_id, text if len(text) <= _MAX_REASON_TITLE_CHARS else text[: _MAX_REASON_TITLE_CHARS - 3] + "..."
        )
    shown = ", ".join(f"{title} ({inject_id})" for inject_id, title in list(titles.items())[:_MAX_REASON_NAMES])
    more = len(titles) - _MAX_REASON_NAMES
    noun = "inject" if len(titles) == 1 else "injects"
    return f"{len(titles)} {noun}: {shown}" + (f" and {more} more" if more > 0 else "")


def collector_check_reason(rows: object, coverage: TenantCoverage) -> list[str]:
    """The lines saying which expectations fail the collector check and when the collectors last ran (pure, #6171)."""
    lines = [f"Why {_COLLECTOR_CHECK} is in error, on the enabled injects of the whole scenario:"]
    gaps = [u for u in uncovered_expectations(rows, coverage) if u.scored]
    for kind in dict.fromkeys(u.expectation_type for u in gaps):
        found = [(u.inject_id, u.inject_title) for u in gaps if u.expectation_type == kind]
        lines.append(f"- {kind.capitalize()}: no collector answers it on {_named(found)}. It is not scored there.")
    logging_rows = [
        (str(r.get("inject_id") or ""), str(r.get("inject_title") or "")) for r in logging_unscored(rows, coverage)
    ]
    if logging_rows and gaps:
        lines.append(
            f"- Logging: probably unanswered too on {_named(logging_rows)}. OpenAEV does not score it then: it calls "
            "for no repair."
        )
    elif logging_rows:
        lines.append(
            "- Every Detection and Prevention expectation has a collector that answers it. The remaining error comes "
            f"from an expectation OpenAEV does not score here, most likely Logging on {_named(logging_rows)}. It calls "
            "for no repair."
        )
    elif not gaps:
        lines.append("- No unanswered expectation was found on these injects: the cause is not known.")
    lines.append(f"- Registered security platform types: {', '.join(sorted(coverage.registered)) or 'none'}.")
    runs: dict[str, tuple[CollectorRun, list[str]]] = {}
    for platform, held in sorted(coverage.collectors.items()):
        for cid, c in held.items():
            runs.setdefault(cid, (c, []))[1].append(platform)
    told = []
    for c, platforms in list(runs.values())[:_MAX_REASON_NAMES]:
        when = f"last ran {c.last_run.astimezone(UTC):%Y-%m-%d %H:%M} UTC, " if c.last_run else ""
        name = " ".join(c.name.split())[:_MAX_REASON_TITLE_CHARS]
        told.append(f"{name} ({', '.join(platforms)}) {when}{_STATE_WORDS[c.state()]}")
    more = len(runs) - _MAX_REASON_NAMES
    lines.append(f"- Collectors: {'; '.join(told) or 'none'}{f'; and {more} more' if more > 0 else ''}.")
    lines.append("Judge a launch on the injects it plays: the others do not change its score.")
    return lines


async def collector_check_lines(api: Any, base_url: str, headers: Any, checks: object, rows: object) -> list[str]:
    """The reason of a collector check in error, for the healthcheck answer; ``[]`` when it does not fail (#6171).

    *checks* is the healthcheck OpenAEV answered, *rows* the scenario's injects (``None``: not read), *api* the
    calling module's ``_api``. Never raises: what cannot be read is said, never taken for a collector fault.
    """
    failed = any(
        isinstance(c, Mapping)
        and str(c.get("type") or "").upper() == _COLLECTOR_CHECK
        and str(c.get("status") or "").upper() == "ERROR"
        for c in (checks if isinstance(checks, list) else [])
    )
    if not failed:
        return []
    try:
        coverage = None if rows is None else await read_tenant_coverage(base_url, headers, api=api)
        return [_REASON_UNREAD] if coverage is None else collector_check_reason(rows, coverage)
    except Exception:
        logger.info("Collector check reason not read", exc_info=True)
        return [_REASON_UNREAD]


async def read_tenant_coverage(base_url: str, headers: Any, *, api: Any = None) -> TenantCoverage | None:
    """The tenant's :class:`TenantCoverage`, ``None`` when the security platforms cannot be read (never raises).

    The collectors are read too; when they cannot be, each platform's collectors are taken as answering
    every collector type (their declared types are unknown) and their runs as unread. *api* is the caller's own
    ``_api`` when it has one.
    """
    from ._common import _api

    call = api or _api
    try:
        sp_resp, sp_err = await call(base_url, headers, "get", "/api/security_platforms", "security platforms coverage")
        if sp_err or sp_resp is None:
            logger.info("Expectation coverage: security platforms not read (%s)", sp_err or "no response")
            return None
        platforms = sp_resp.json()
        if not isinstance(platforms, list):
            return None
        c_resp, c_err = await call(base_url, headers, "get", "/api/collectors", "collectors coverage")
        collectors = c_resp.json() if not c_err and c_resp is not None else []
        return tenant_coverage(platforms, collectors)
    except Exception:
        logger.info("Expectation coverage: not read", exc_info=True)
        return None
