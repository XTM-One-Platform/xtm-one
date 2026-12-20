# SPDX-License-Identifier: Apache-2.0

"""One row per asset on a CTEM case (#6307): the case page's single table and the agents' single list.

The case page drew the same facts four times (Issues, Findings, Affected assets, Named in evidence) from
four reads and the angles could contradict each other: every member issue "Closed" while a source still
reported the finding open on three laptops. This module folds them into one view:

- :func:`read` runs a fixed number of statements whatever the number of signals, findings or assets:
  the case's signals (provider and source id, one statement), their findings (one statement per
  :data:`exposure_findings.CASE_MATCH_BATCH` keys) and the names of the inventory assets they sit on
  (one statement). It never reads per signal or per asset.
- :func:`fold` (pure) joins the affected assets the inventory read already built
  (``ctem_case_versions.assets_for_case``) with the findings, per asset: running version and status
  against the fix, the live state per source (open / fixed), last seen, severity, CVSS, EPSS, KEV.
- :func:`provenance` (pure) counts the signals that opened or joined the case per source.

Nothing is hidden: a finding the read could not load is never a "fixed" source; a source the case
read could not reach is named in ``sources_unread``; a case resolved while a source reports an open
finding carries ``state_conflict`` (the close rule itself is owned by #6302, never re-decided here).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The most rows the table answers; the rest are counted in ``more``.
MAX_ROWS = 500
#: The most rows an agent's case read carries (``get_ctem_case``), under its answer budget; the rest in ``more``.
AGENT_ROWS = 50
#: A GUID, or a long hex machine id: an identifier, never a host name a person reads (#5614).
RAW_ID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,})$", re.I)
#: The severities of a finding, highest first.
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
#: Case states that read as closed: an open finding at a source contradicts them.
_CLOSED_STATES = frozenset({"resolved"})


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def is_raw_id(name: Any) -> bool:
    """Is *name* a raw device id (a GUID or a long hex id) rather than a host name a person reads?"""
    return bool(RAW_ID.match(str(name or "").strip()))


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    iso = getattr(value, "isoformat", None)
    return str(iso()) if callable(iso) else str(value)


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def provenance(signals: Iterable[tuple[Any, Any]]) -> dict[str, Any]:
    """The signals of the case counted per source, largest first (pure).

    *signals* are ``(provider, source external id)`` pairs, one per signal.
    """
    counts: dict[str, int] = {}
    for provider, _external in signals:
        name = str(provider or "").strip().lower() or "unknown"
        counts[name] = counts.get(name, 0) + 1
    by_source = [{"provider": p, "count": n} for p, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"by_source": by_source, "total": sum(counts.values())}


def _new_row(name: str, asset_id: str | None) -> dict[str, Any]:
    return {
        "name": name,
        "asset_id": asset_id,
        "in_inventory": asset_id is not None,
        "running_versions": [],
        "fixed_version": None,
        "version_status": "not_read",
        "sources": [],
        "last_seen": None,
        "severity": None,
        "cvss": None,
        "cvss_version": None,
        "epss": None,
        "kev": False,
        "affected": True,
        "apart_reason": None,
    }


def _merge_score(
    row: dict[str, Any], *, severity: Any, cvss: Any, epss: Any, kev: Any, cvss_version: Any = None
) -> None:
    sev = str(severity or "").strip().lower()
    if sev in _SEVERITY_RANK and (
        row["severity"] is None or _SEVERITY_RANK[sev] < _SEVERITY_RANK.get(row["severity"], 99)
    ):
        row["severity"] = sev
    score = _num(cvss)
    if score is not None and (row["cvss"] is None or score > row["cvss"]):
        row["cvss"] = score
        row["cvss_version"] = str(cvss_version) if cvss_version else None
    prob = _num(epss)
    if prob is not None and (row["epss"] is None or prob > row["epss"]):
        row["epss"] = prob
    row["kev"] = bool(row["kev"] or kev)


def _with_source(row: dict[str, Any], finding: Mapping[str, Any]) -> None:
    provider = str(finding.get("source_provider") or "").strip().lower() or "unknown"
    state = "open" if finding.get("state") == "open" else "fixed"
    seen = finding.get("last_seen_at")
    entry = next((s for s in row["sources"] if s["provider"] == provider), None)
    if entry is None:
        entry = {"provider": provider, "state": state, "last_seen": seen, "finding_id": finding.get("id")}
        row["sources"].append(entry)
    else:
        # Open at the source wins: one open finding of the provider on the asset keeps it open.
        if state == "open" and entry["state"] != "open":
            entry["state"], entry["finding_id"] = "open", finding.get("id")
        if seen and (entry["last_seen"] is None or str(seen) > str(entry["last_seen"])):
            entry["last_seen"] = seen
    if seen and (row["last_seen"] is None or str(seen) > str(row["last_seen"])):
        row["last_seen"] = seen
    if finding.get("installed_version") and finding["installed_version"] not in row["running_versions"]:
        row["running_versions"].append(str(finding["installed_version"]))
    if not row["fixed_version"] and finding.get("fixed_version"):
        row["fixed_version"] = str(finding["fixed_version"])
    _merge_score(
        row,
        severity=finding.get("severity"),
        cvss=finding.get("cvss"),
        epss=finding.get("epss"),
        kev=finding.get("kev"),
    )


def fold(
    *,
    affected: Mapping[str, Any] | None,
    findings: Iterable[Mapping[str, Any]],
    case_fixed_version: str | None = None,
    case_state: str | None = None,
    sources_unread: Iterable[str] = (),
) -> dict[str, Any]:
    """The case's assets, one row each (pure).

    *affected* is the inventory read of the case (``ctem_case_versions.assets_for_case`` after its
    patch-case passes); *findings* are the case's findings as :func:`exposure_findings.with_asset`
    renders them. A finding joins the row of its inventory asset, else the row of the affected asset
    of the same name (or alias), else a row of its own named by its asset key. A host known only by a
    raw device id is never a row: it is counted in ``ids_only``.
    """
    rows: dict[str, dict[str, Any]] = {}
    by_name: dict[str, str] = {}
    ids_only: dict[str, set[str]] = {}

    def _index(key: str, names: Iterable[Any]) -> None:
        for name in names:
            if _key(name):
                by_name.setdefault(_key(name), key)

    for asset in (affected or {}).get("assets") or []:
        name = str(asset.get("name") or "").strip()
        if not name:
            continue
        asset_id = str(asset["asset_id"]) if asset.get("asset_id") else None
        if asset_id is None and is_raw_id(name):
            ids_only.setdefault("inventory", set()).add(name)
            continue
        key = f"id:{asset_id}" if asset_id else f"name:{_key(name)}"
        row = rows.setdefault(key, _new_row(name, asset_id))
        row["in_inventory"] = bool(asset.get("in_inventory", asset_id is not None))
        for version in asset.get("versions") or []:
            if str(version) not in row["running_versions"]:
                row["running_versions"].append(str(version))
        status = asset.get("status")
        if status in {"below_fixed", "fixed", "not_comparable", "not_affected"}:
            row["version_status"] = status
        if asset.get("affected") is False:
            row["affected"] = False
            row["apart_reason"] = asset.get("apart_reason") or None
        if asset.get("asset_seen") and not row["last_seen"]:
            row["last_seen"] = (asset["asset_seen"][0] or {}).get("seen_at")
        _merge_score(
            row,
            severity=None,
            cvss=asset.get("max_cvss"),
            epss=None,
            kev=asset.get("kev"),
            cvss_version=asset.get("max_cvss_version"),
        )
        _index(key, [name, *(asset.get("aliases") or [])])

    for finding in findings:
        asset_id = finding.get("asset_id")
        name = str(finding.get("asset_name") or finding.get("asset_key") or "").strip()
        found: str | None = f"id:{asset_id}" if asset_id and f"id:{asset_id}" in rows else by_name.get(_key(name))
        if found is None and asset_id:
            found = f"id:{asset_id}"
        if found is None:
            if not name or is_raw_id(name):
                provider = str(finding.get("source_provider") or "").strip().lower() or "unknown"
                ids_only.setdefault(provider, set()).add(name or str(finding.get("id")))
                continue
            found = f"name:{_key(name)}"
        key = found
        if key not in rows:
            rows[key] = _new_row(name or str(asset_id), str(asset_id) if asset_id else None)
            _index(key, [name])
        _with_source(rows[key], finding)

    for row in rows.values():
        row["fixed_version"] = row["fixed_version"] or case_fixed_version or None
        row["sources"].sort(key=lambda s: (s["state"] != "open", s["provider"]))
        # A source that reports the finding open on the asset keeps it affected, whatever the inventory read.
        if any(s["state"] == "open" for s in row["sources"]):
            row["affected"], row["apart_reason"] = True, None

    ordered = sorted(
        rows.values(),
        key=lambda r: (
            not r["affected"],
            not any(s["state"] == "open" for s in r["sources"]),
            not r["kev"],
            -(r["cvss"] or 0.0),
            _key(r["name"]),
        ),
    )
    open_at_source = sum(1 for r in ordered if any(s["state"] == "open" for s in r["sources"]))
    return {
        "rows": ordered[:MAX_ROWS],
        "total": len(ordered),
        "more": max(0, len(ordered) - MAX_ROWS),
        "affected_count": sum(1 for r in ordered if r["affected"]),
        "not_affected_count": sum(1 for r in ordered if not r["affected"]),
        "ids_only": {
            "count": sum(len(v) for v in ids_only.values()),
            "providers": sorted(p for p in ids_only if p != "inventory"),
        },
        "sources_unread": sorted({str(s) for s in sources_unread if s}),
        "open_at_source": open_at_source,
        # #6307: the page never shows a closed case over an open finding without saying so; #6302 owns the rule.
        "state_conflict": bool(case_state in _CLOSED_STATES and open_at_source > 0),
    }


async def _signals_of(db: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID) -> list[tuple[str, str]]:
    from app.models.ctem_signal import CtemSignal as S

    found = await db.execute(
        select(func.lower(S.source_provider), S.source_external_id).where(
            S.organization_id == organization_id, S.case_id == case_id
        )
    )
    return [(str(p or ""), str(e or "")) for p, e in found.all()]


async def _findings_of(
    db: AsyncSession, organization_id: uuid.UUID, signals: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    from app.models.exposure_finding import ExposureFinding as F
    from app.services import exposure_findings as ef

    keys = list(dict.fromkeys((p, e) for p, e in signals if p and e))
    rows: list[Any] = []
    for start in range(0, len(keys), ef.CASE_MATCH_BATCH):
        batch = keys[start : start + ef.CASE_MATCH_BATCH]
        rows.extend(
            (
                await db.execute(
                    select(F).where(
                        F.organization_id == organization_id,
                        tuple_(func.lower(F.source_provider), F.external_id).in_(batch),
                        ef.on_an_asset(),
                    )
                )
            )
            .scalars()
            .all()
        )
    names = await ef.asset_names(db, organization_id, rows)
    return [ef.with_asset(r, names) for r in rows]


async def read(
    db: AsyncSession, case: Any, affected: Mapping[str, Any] | None, *, sources_unread: Iterable[str] = ()
) -> dict[str, Any]:
    """``{asset_table, provenance}`` of *case* (#6307): see the module docstring for the statement bound.

    A findings store that cannot be read answers the inventory rows with ``findings_unread`` true, never
    rows silently stripped of their sources.
    """
    unread = list(sources_unread)
    signals: list[tuple[str, str]] = []
    findings: list[dict[str, Any]] = []
    findings_unread = False
    try:
        async with db.begin_nested():
            signals = await _signals_of(db, case.organization_id, case.id)
            findings = await _findings_of(db, case.organization_id, signals)
    except Exception:  # the case read answers what it holds and says what it could not read
        logger.warning("CTEM case asset table: findings unread for case %s", getattr(case, "id", None), exc_info=True)
        findings_unread = True
    table = fold(
        affected=affected,
        findings=findings,
        case_fixed_version=getattr(case, "fixed_version", None),
        case_state=getattr(case, "state", None),
        sources_unread=unread,
    )
    table["findings_unread"] = findings_unread
    return {"asset_table": table, "provenance": provenance(signals)}


async def affected_for_case(
    db: AsyncSession, case: Any, rendered: Mapping[str, Any], *, also: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The case's affected assets as the case page reads them (#6307), the input of :func:`read`.

    The case page and the agents' case read build it here, so both tables fold the same inventory
    read. *also* (the page's issue-named asset rows) are enriched in the same lookups as the affected
    rows, never in a second pass.
    """
    from app.services import ctem_case_assets as case_assets
    from app.services import ctem_case_versions as case_versions

    # The assets its visible issues name, with the version each runs from the inventory (#1176 slice 3b).
    # The hosts a validation ran on, with their provenance, after the issues' own (#2395).
    affected = case_assets.with_attached(
        await case_versions.assets_for_case(db, case, rendered.get("issues") or []),
        case_assets.attached_assets(getattr(case, "validations", None)),
    )
    rows = [*(also or []), *(affected.get("assets") or [])]
    # The module ids of each attached host, rows stored before #2448 included: asset_id is the inventory id.
    await case_assets.enrich_source_ids(db, rows)
    # The hosts the issues name, resolved to their inventory id and module ids in one lookup (#2492).
    await case_assets.resolve_named_rows(
        db,
        getattr(case, "organization_id", None),
        rows,
        # #5987: a control member resolves by the source device id it carries, never an ambiguous name.
        device_ids=await case_assets.case_device_ids(db, getattr(case, "id", None)),
    )
    # An affected asset the inventory holds opens it, even when it does not run the case's product (#4039).
    case_assets.mark_inventory_rows(affected.get("assets"))
    if getattr(case, "remediation_kind", None) == "patch":
        # #4331: a member no affected product runs on is set apart, out of the exposed count;
        # a row with no product reading says when each source last saw the asset.
        # #6264: a member whose own signal reports the product running is never set apart.
        await case_versions.set_apart_with_signals(db, case, affected)
        await case_versions.with_asset_last_seen(db, affected.get("assets") or [])
        # #5772: the members still affected, so a header can say "N members, 0 affected".
        affected["affected_count"] = sum(1 for a in affected.get("assets") or [] if a.get("affected"))
    return affected


def for_agents(answer: Mapping[str, Any]) -> dict[str, Any]:
    """*answer* (:func:`read`) with at most :data:`AGENT_ROWS` rows, the rest counted in ``more`` (pure)."""
    table = dict(answer.get("asset_table") or {})
    rows = list(table.get("rows") or [])
    if len(rows) > AGENT_ROWS:
        table["rows"] = rows[:AGENT_ROWS]
        table["more"] = max(0, int(table.get("total") or len(rows)) - AGENT_ROWS)
    return {"asset_table": table, "provenance": answer.get("provenance")}


async def agent_read(db: AsyncSession, case: Any, rendered: Mapping[str, Any]) -> dict[str, Any]:
    """``{asset_table, provenance}`` of *case* for the agents' case read (#6307), the page's own fold.

    A read that fails answers ``asset_table`` null with ``asset_table_unread`` true, never an empty
    table read as "no asset"; the rest of the case read still answers.
    """
    try:
        async with db.begin_nested():
            affected = await affected_for_case(db, case, rendered)
        answer = await read(db, case, affected, sources_unread=rendered.get("details_unavailable") or ())
    except Exception:  # the case read answers what it holds and says what it could not read
        logger.warning("CTEM case asset table unread for case %s", getattr(case, "id", None), exc_info=True)
        return {"asset_table": None, "provenance": None, "asset_table_unread": True}
    return for_agents(answer)
