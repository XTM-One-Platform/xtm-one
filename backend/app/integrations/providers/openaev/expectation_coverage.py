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
uncovered (the validation card, :mod:`app.services.ctem_validation_healthcheck`) and leave out, when an
inject is created, a LOGGING expectation no collector of the tenant declares (the inject tools). Pure
helpers first, then the reads, which never raise.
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
#: What a collector that declared no type answers (OpenAEV ``LEGACY_SUPPORTED_EXPECTATION_TYPES``).
LEGACY_SUPPORTED = frozenset({"DETECTION", "PREVENTION"})
#: How recent a collector's last execution must be for the card to say it is not in error.
RECENT_RUN = timedelta(hours=2)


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


@dataclass
class TenantCoverage:
    """What the tenant's collectors answer, per security platform type (``answers``), and when they ran."""

    #: ``{platform type: expectation types a collector managing a platform of that type answers}``.
    answers: dict[str, set[str]] = field(default_factory=dict)
    #: Every registered security platform type, with or without a collector.
    registered: set[str] = field(default_factory=set)
    #: The newest ``collector_last_execution`` of a collector managing a platform, when read.
    last_run: datetime | None = None

    def covers(self, expectation_type: str, scope: Iterable[str]) -> bool:
        """Whether some collector answers *expectation_type* on a platform of *scope* (empty: any)."""
        wanted = {str(t).strip().upper() for t in scope if str(t or "").strip()}
        return any(
            expectation_type in types for platform, types in self.answers.items() if not wanted or platform in wanted
        )

    def ran_recently(self, *, now: datetime | None = None) -> bool:
        return self.last_run is not None and (now or datetime.now(UTC)) - self.last_run <= RECENT_RUN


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
            ran = _parse_time((collector or {}).get("collector_last_execution"))
            if ran is not None and (out.last_run is None or ran > out.last_run):
                out.last_run = ran
    return out


@dataclass(frozen=True)
class Uncovered:
    """One expectation of one inject that no collector of the tenant can answer."""

    inject_id: str
    inject_title: str
    expectation_type: str
    scope: tuple[str, ...]


def _inject_rows(rows: object) -> list[Mapping[str, Any]]:
    items = rows.get("content") if isinstance(rows, Mapping) else rows
    return [r for r in items if isinstance(r, Mapping)] if isinstance(items, list) else []


def uncovered_expectations(rows: object, coverage: TenantCoverage) -> list[Uncovered]:
    """The expectations of the ENABLED injects of *rows* that *coverage* cannot answer, in order (pure).

    *rows* is a ``GET /api/scenarios/{id}/injects`` answer (list or page). A disabled inject is never
    played, so OpenAEV's healthcheck skips it and so does this.
    """
    out: list[Uncovered] = []
    for row in _inject_rows(rows):
        if row.get("inject_enabled") is False:
            continue
        content = row.get("inject_content")
        expectations = content.get("expectations") if isinstance(content, Mapping) else None
        seen: set[str] = set()
        for e in expectations if isinstance(expectations, list) else []:
            if not isinstance(e, Mapping):
                continue
            kind = str(e.get("expectation_type") or "").strip().upper()
            if kind not in COLLECTOR_TYPES or kind in seen:
                continue
            scope = tuple(
                str(t).strip().upper()
                for t in e.get("expectation_expected_security_platform_types") or []
                if str(t or "").strip()
            )
            if not coverage.covers(kind, scope):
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


async def read_registered_types(base_url: str, headers: Any) -> set[str] | None:
    """The security platform types registered in the tenant, ``None`` when they cannot be read (logged)."""
    from ._common import _api, _search_body

    try:
        resp, err = await _api(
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


async def scoped_default_expectations(
    base_url: str, headers: Any, content_json: str | None
) -> tuple[list[dict[str, Any]], str]:
    """The expectations an inject of this contract is created with when its caller names none, and a line.

    One rule for every inject creation path (#2378, #5163, #6171): the contract's default
    (``_contract_default_expectations``) when it has one; else its predefined set minus the PREVENTION,
    DETECTION and LOGGING expectations scoped to platform types the tenant has not registered, and minus a
    LOGGING expectation no collector of the tenant declares (empty scope included). ``([], "")`` keeps
    OpenAEV's own seeding: nothing to leave out, or the platforms could not be read. Nothing measurable left
    keeps the set too (an empty list makes OpenAEV seed it again), and the line says why.
    """
    from .core import (
        _PLATFORM_SCOPED_EXPECTATION_TYPES,
        _contract_default_expectations,
        _contract_predefined_expectations,
        _expectations_for_registered_platforms,
        _left_out_line,
    )

    if content_json is None:
        return [], ""
    defaults = _contract_default_expectations(content_json)
    if defaults:
        return defaults, ""
    predefined = _contract_predefined_expectations(content_json)
    scoped = any(
        e.get("expectation_type") in _PLATFORM_SCOPED_EXPECTATION_TYPES
        and e.get("expectation_expected_security_platform_types")
        for e in predefined
    )
    has_logging = any(e.get("expectation_type") == "LOGGING" for e in predefined)
    if not scoped and not has_logging:
        return [], ""
    registered = await read_registered_types(base_url, headers)
    if registered is None:
        return [], ""
    kept, left_out = _expectations_for_registered_platforms(content_json, registered)
    logging_out: list[dict[str, Any]] = []
    if any(e.get("expectation_type") == "LOGGING" for e in kept):
        kept, logging_out = logging_unanswered(kept, await read_tenant_coverage(base_url, headers))
    if not left_out and not logging_out:
        return [], ""
    lines = [_left_out_line(left_out, registered, kept=bool(kept))] if left_out else []
    if logging_out:
        lines.append(
            "LOGGING left out"
            + (" (kept: nothing else is predefined)" if not kept else "")
            + ": no collector of this OpenAEV declares the LOGGING expectation type, so OpenAEV's healthcheck "
            "would fail the scenario on it (security system collector)."
        )
    if not kept:
        return [], " ".join(lines)
    return kept, " ".join(lines)


async def read_tenant_coverage(base_url: str, headers: Any) -> TenantCoverage | None:
    """The tenant's :class:`TenantCoverage`, ``None`` when the security platforms cannot be read (never raises).

    The collectors are read too; when they cannot be, each platform's collectors are taken as answering
    every collector type (their declared types are unknown).
    """
    from ._common import _api

    try:
        sp_resp, sp_err = await _api(base_url, headers, "get", "/api/security_platforms", "security platforms coverage")
        if sp_err or sp_resp is None:
            logger.info("Expectation coverage: security platforms not read (%s)", sp_err or "no response")
            return None
        platforms = sp_resp.json()
        if not isinstance(platforms, list):
            return None
        c_resp, c_err = await _api(base_url, headers, "get", "/api/collectors", "collectors coverage")
        collectors = c_resp.json() if not c_err and c_resp is not None else []
        return tenant_coverage(platforms, collectors)
    except Exception:
        logger.info("Expectation coverage: not read", exc_info=True)
        return None
