# SPDX-License-Identifier: Apache-2.0

"""Recording exploitation and attack paths on a case."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services import ctem_case_status as case_status
from app.services import ctem_cases as rules
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events

#: An ATT&CK technique id, alone or leading a label ("T1190 Exploit Public-Facing Application").
TECHNIQUE_ID = re.compile(r"^(T\d{4}(?:\.\d{3})?)\b")


#: The exposure classes OpenCRQ's topology rule reads (CTEM-24); anything else is ``unknown``.
EXPOSURES: tuple[str, ...] = ("internet_facing", "internal", "unknown")


#: Supporting assets one exploitation write keeps (the tool lists 30 a read).
EXPLOITATION_MAX = 30


_TECHNIQUES_MAX = 12


def _exposure(value: object) -> str:
    word = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return word if word in EXPOSURES else "unknown"


def _techniques(value: object) -> list[str]:
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        match = TECHNIQUE_ID.match(str(item or "").strip().upper())
        if match and match.group(1) not in out:
            out.append(match.group(1))
    return out[:_TECHNIQUES_MAX]


def record_exploitation(
    db: AsyncSession,
    case: CtemCase,
    entries: list[dict[str, Any]],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Write how the CVE would be exploited on the scenario's assets (CTEM-24, #936).

    *entries* is the triage step's ``exploitation`` array (from
    ``get_opencrq_cve_exploitation``): per supporting asset, the ATT&CK
    techniques in attack order, the exposure and the reading. The list is
    replaced whole (the newest read is the truth); an entry with no valid
    technique is dropped. One ``exploitation`` event when it changed, its
    evidence the technique ids alone (the history is served to every viewer,
    the asset names are not). A new case moves to ``analyzing`` (#1503). The
    caller commits.
    """
    now = now or datetime.now(UTC)
    kept: list[dict[str, Any]] = []
    for raw in entries if isinstance(entries, list) else []:
        if not isinstance(raw, dict):
            continue
        techniques = _techniques(raw.get("techniques"))
        asset = str(raw.get("asset") or "").strip()[:200]
        if not techniques or not asset:
            continue
        kept.append(
            {
                "risk_scenario_id": str(raw.get("risk_scenario_id") or "").strip()[:100] or None,
                "asset": asset,
                "exposure": _exposure(raw.get("exposure")),
                "techniques": techniques,
                "reading": str(raw.get("reading") or "").strip()[:500],
            }
        )
    if len(kept) > EXPLOITATION_MAX:
        kept = kept[:EXPLOITATION_MAX]
    if not kept:
        raise rules.CaseRuleError("an exploitation reading needs at least one asset with an ATT&CK technique id")
    previous = [{k: v for k, v in e.items() if k != "at"} for e in (case.exploitation or [])]
    if previous == kept:
        return case
    case.exploitation = [{**e, "at": now.isoformat()} for e in kept]
    ids = sorted({t for e in kept for t in e["techniques"]})
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "exploitation",
            now,
            from_value=str(len(previous)) if previous else None,
            to_value=str(len(kept)),
            evidence=", ".join(ids)[:300],
        )
    )
    moved = case_status.after_triage(case, now, actor=actor, what="exploitation reading")
    if moved is not None:
        db.add(moved)
    return case


#: Hops and reached assets one attack-path write keeps (the tool lists 40 a read).
ATTACK_PATH_MAX = 40


#: Primary assets behind one attack-path write keeps.
ATTACK_PATH_PRIMARY_MAX = 20


#: How a hop is known: shown by an OpenAEV execution, or inferred (CTEM-23).
HOP_NATURES: tuple[str, ...] = ("proven", "inferred")


def _asset_name(value: object) -> str:
    return str(value or "").strip()[:200]


#: A simulation page a hop links to: an absolute http(s) URL, nothing else (UX round 1 on #1296, B2).
_HOP_URL = re.compile(r"^https?://[^\s/?#]+[^\s]*$")


def _hop_url(value: object) -> str | None:
    url = str(value or "").strip()[:500]
    return url if _HOP_URL.match(url) else None


def _hop_date(value: object) -> str | None:
    """The ISO date of the execution that showed a hop, or None when it is not one."""
    text = str(value or "").strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat() if text else None
    except ValueError:
        return None


def record_attack_path(
    db: AsyncSession,
    case: CtemCase,
    reading: dict[str, Any],
    *,
    actor: str = SYSTEM_ACTOR,
    now: datetime | None = None,
) -> CtemCase:
    """Write what a finding on the affected asset reaches (CTEM-23, #1289).

    *reading* is the triage step's ``attack_path`` object (from
    ``get_opencrq_attack_path_reach``): ``origin`` {asset, exposure}, ``hops``
    [{from, to, nature, simulation, simulation_name, simulation_url, seen_at}]
    nearest first (the simulation id is kept for the trace, never drawn: its
    name, page and date are), ``reached`` [{asset, depth,
    criticality}] and ``primary`` (the primary asset names behind). Replaced
    whole (the newest read is the truth); a hop with no end is dropped, a
    nature other than proven is inferred. An origin with no hop is a reading
    too: no attack path leaves the asset. One ``attack_path`` event when it
    changed, its evidence the counts alone (the history is served to every
    viewer, the asset names are not). Never moves the case state. The caller
    commits.
    """
    now = now or datetime.now(UTC)
    raw: dict[str, Any] = reading if isinstance(reading, dict) else {}

    def _list(key: str) -> list[Any]:
        value = raw.get(key)
        return value if isinstance(value, list) else []

    origin_value = raw.get("origin")
    origin_raw: dict[str, Any] = origin_value if isinstance(origin_value, dict) else {}
    origin = _asset_name(origin_raw.get("asset"))
    if not origin:
        raise rules.CaseRuleError("an attack-path reading needs its origin asset")
    hops: list[dict[str, Any]] = []
    for hop in _list("hops"):
        if not isinstance(hop, dict):
            continue
        source, target = _asset_name(hop.get("from")), _asset_name(hop.get("to"))
        if not source or not target:
            continue
        nature = str(hop.get("nature") or "").strip().lower()
        hops.append(
            {
                "from": source,
                "to": target,
                "nature": nature if nature in HOP_NATURES else "inferred",
                "simulation": str(hop.get("simulation") or "").strip()[:100] or None,
                "simulation_name": str(hop.get("simulation_name") or "").strip()[:200] or None,
                "simulation_url": _hop_url(hop.get("simulation_url")),
                "seen_at": _hop_date(hop.get("seen_at")),
            }
        )
    reached: list[dict[str, Any]] = []
    for asset in _list("reached"):
        if not isinstance(asset, dict) or not _asset_name(asset.get("asset")):
            continue
        depth = asset.get("depth")
        reached.append(
            {
                "asset": _asset_name(asset.get("asset")),
                "depth": depth if isinstance(depth, int) and not isinstance(depth, bool) and depth > 0 else None,
                "criticality": str(asset.get("criticality") or "").strip().lower()[:20] or None,
            }
        )
    primary: list[str] = []
    for name in _list("primary"):
        label = _asset_name(name)
        if label and label not in primary:
            primary.append(label)
    hops, reached, primary = hops[:ATTACK_PATH_MAX], reached[:ATTACK_PATH_MAX], primary[:ATTACK_PATH_PRIMARY_MAX]
    kept: dict[str, Any] = {
        "origin": {"asset": origin, "exposure": _exposure(origin_raw.get("exposure"))},
        "hops": hops,
        "reached": reached,
        "primary": primary,
    }
    previous = {k: v for k, v in (case.attack_path or {}).items() if k != "at"}
    if previous == kept:
        return case
    case.attack_path = {**kept, "at": now.isoformat()}
    proven = sum(1 for h in hops if h["nature"] == "proven")
    db.add(
        case_events.case_event(
            case.id,
            actor,
            "attack_path",
            now,
            from_value=str(len(previous.get("hops") or [])) if previous else None,
            to_value=str(len(hops)),
            evidence=f"{len(hops)} hop(s), {proven} proven, {len(reached)} reached, {len(primary)} primary",
        )
    )
    moved = case_status.after_triage(case, now, actor=actor, what="attack path")
    if moved is not None:
        db.add(moved)
    return case
