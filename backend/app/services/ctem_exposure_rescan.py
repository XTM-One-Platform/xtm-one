# SPDX-License-Identifier: Apache-2.0

"""A ``close_exposure`` case waits on the OpenAEV scan that already covers its asset (#4301).

An exposure case (an unexpected open port or service on a host, opened from a
``surface_drift`` or ``new_exposure`` signal) held only its signal member: the recurring
OpenAEV port scan that runs on the host every day never reached it, so every case needed a
manual recheck.

- :func:`attach_rescan_plans` (a CTEM background pass) reads, for each open
  ``close_exposure`` case with no scenario reference yet, the OpenAEV asset of its host,
  the injects played against it and the scenarios behind them; a recurring scenario whose
  inject is a port or service scan (:func:`is_exposure_scan`) is written on the case as one
  pending validation ``{provider: "openaev", kind: "rescan", ref: "scenario:<id>"}`` and the
  case gets ``validation_plan`` (it then resolves only on a passing reference, never on
  absence at source). The pass runs off the case-opening write phase (#1953: that phase
  reads nothing remote), so a new case takes its plan on the next cycle.
- ``ctem_openaev_events.route`` reads the scenario of a finished simulation and matches the
  ``scenario:<id>`` reference, so every run of the recurring scenario (a new simulation id
  each time) raises ``ctem_case.validation_finished`` on the case; the loop fleet reads the
  result and writes it with ``record_ctem_case_validation`` (not exposed resolves, still
  open keeps or reopens, host unreachable is inconclusive).
- #6699: a case opened from an OpenAEV asset holds its id in the key (``openaev asset <id>``), never a host
  name: the scans of that asset are read by the id (:func:`case_asset_id`), with no search on a name.
- #4623: the protocol of the exposed port (``111/udp`` vs ``443/tcp``, read from the case's
  signal evidence by :func:`case_ports`) is carried: a recurring scan covers a case only when
  it reads every protocol the case's ports carry (:func:`scan_protocols`, a TCP-only scan never
  covers a UDP port), and :func:`protocol_mismatch` names a check that cannot prove the case.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent

logger = logging.getLogger(__name__)

PROVIDER = "openaev"
#: The remediation kind this pass plans.
CLOSE_EXPOSURE = "close_exposure"
#: The prefix of a validation reference that names an OpenAEV scenario (any of its simulations).
SCENARIO_REF_PREFIX = "scenario:"
#: The validation kind of the planned entry (a provider re-scan, as CTEM-25 writes it).
RESCAN_KIND = "rescan"
#: Cases planned at most per pass, and scenarios kept per case.
BATCH = 20
MAX_SCENARIOS = 3
#: OpenAEV rows read per asset (newest first) and parents resolved at most per asset.
INJECT_PAGE = 100
MAX_PARENTS = 20
#: What names a port or service scan in an inject's title or contract (OpenAEV's Nmap and port-scan injectors).
SCAN_MARKERS: tuple[str, ...] = ("nmap", "port scan", "portscan", "port-scan", "service scan", "masscan", "syn scan")
#: The transport protocols a port carries (#4623).
TCP = "tcp"
UDP = "udp"
#: A ``<number>/<protocol>`` port in a signal's evidence or a check's list (#4623).
_PORT = re.compile(r"\b(\d{1,5})\s*/\s*(tcp|udp)\b", re.IGNORECASE)
#: What names a UDP scan in an inject (Nmap ``-sU``, a UDP probe) and a TCP one (#4623).
_UDP_SCAN = re.compile(r"(?<![a-z0-9])-su(?![a-z])|\budp\b")
_TCP_SCAN = re.compile(r"(?<![a-z0-9])-s[st](?![a-z])|\btcp\b|\bsyn\b|\bconnect\b")
#: An OpenAEV object id, as it may enter a request path.
_OBJECT_ID = re.compile(r"[0-9A-Za-z_-]+")
#: The evidence keys of a surface signal that name its ports (``ctem_attack_surface``).
_PORT_KEYS: tuple[str, ...] = ("new_port", "port", "ports")
#: The history reason of the plan's note event.
PLAN_REASON = "validation plan: covering OpenAEV scan (#4301)"
#: Seconds a case found with no covering scan is skipped before it is read again, so the
#: uncovered cases never use up the batch and the older covered ones are reached.
RECHECK_AFTER = 6 * 3600.0

#: ``case id -> monotonic time`` of the last read that found no covering scan (per process:
#: a restart reads each uncovered case once more, then skips it again).
_checked_without_scan: dict[str, float] = {}

#: ``(integration_id, method, path, json) -> body | None``: one OpenAEV read (injected in tests).
Reader = Callable[[str, str, str, Any], Awaitable[Any]]


def scenario_ref(scenario_id: str) -> str:
    """The validation reference of an OpenAEV scenario."""
    return f"{SCENARIO_REF_PREFIX}{scenario_id}"


def scenario_refs(validations: Iterable[Any] | None) -> set[str]:
    """The OpenAEV scenario ids a case's validations already name."""
    found: set[str] = set()
    for entry in validations or []:
        if not isinstance(entry, Mapping) or str(entry.get("provider") or "").lower() != PROVIDER:
            continue
        ref = str(entry.get("ref") or "")
        if ref.startswith(SCENARIO_REF_PREFIX) and ref[len(SCENARIO_REF_PREFIX) :]:
            found.add(ref[len(SCENARIO_REF_PREFIX) :])
    return found


def case_host(case: CtemCase) -> str | None:
    """The host or IP an exposure case is about, read from its ``close_exposure:asset/<host>`` key.

    ``None`` when the key holds an OpenAEV reference (#6699): :func:`case_asset_id` reads it.
    """
    from app.services.ctem_object_references import object_reference

    named = (s for s in _exposure_subjects(case) if object_reference(s) is None)
    return next((s.split("/", 1)[0].split(":", 1)[0] or None for s in named), None)


def case_asset_id(case: CtemCase) -> str | None:
    """The OpenAEV asset an exposure case was opened from (``close_exposure:asset/openaev asset <id>``, #6699)."""
    from app.services.ctem_object_references import ASSET, object_reference

    found = (object_reference(s) for s in _exposure_subjects(case))
    return next((r[1] for r in found if r and r[0] == ASSET and _OBJECT_ID.fullmatch(r[1])), None)


def _exposure_subjects(case: CtemCase) -> list[str]:
    parts = (str(key).partition(":asset/") for key in getattr(case, "keys", None) or [])
    return [subject.strip() for head, _sep, subject in parts if head == CLOSE_EXPOSURE and subject.strip()]


def _text(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(_text(v) for v in value.values())
    if isinstance(value, list | tuple):
        return " ".join(_text(v) for v in value)
    return str(value) if isinstance(value, str | int) else ""


def _row_text(row: Mapping[str, Any]) -> str:
    parts = [
        row.get("inject_title"),
        row.get("inject_description"),
        row.get("inject_injector_contract"),
        row.get("inject_type"),
    ]
    return " ".join(_text(p) for p in parts).lower()


def is_exposure_scan(row: Mapping[str, Any]) -> bool:
    """Whether an OpenAEV inject row is a port or service scan (pure): its title or contract names one."""
    text = _row_text(row)
    return any(marker in text for marker in SCAN_MARKERS)


def scan_protocols(row: Mapping[str, Any]) -> set[str]:
    """The protocols an OpenAEV scan inject reads (pure, #4623).

    UDP when it names a UDP scan (``-sU``, ``udp``); TCP when it names a TCP one (``-sS``,
    ``-sT``, ``tcp``, SYN, connect) or names no UDP scan at all (Nmap scans TCP by default).
    """
    text = _row_text(row)
    udp = bool(_UDP_SCAN.search(text))
    tcp = bool(_TCP_SCAN.search(text)) or not udp
    return {p for p, on in ((TCP, tcp), (UDP, udp)) if on}


def parse_ports(values: Iterable[Any] | None, *, default: str | None = None) -> set[str]:
    """The ``number/protocol`` ports written in *values* (pure, #4623).

    A bare number takes *default* as its protocol, or is dropped when *default* is ``None``
    (a signal port with no protocol says nothing about it).
    """
    found: set[str] = set()
    for value in values or []:
        if not isinstance(value, str | int) or isinstance(value, bool):
            continue
        text = str(value).strip()
        matches = _PORT.findall(text)
        if matches:
            found.update(f"{int(number)}/{proto.lower()}" for number, proto in matches)
        elif default and text.isdigit():
            found.add(f"{int(text)}/{default}")
    return found


def evidence_ports(evidence: Any) -> set[str]:
    """The ports with their protocol a signal's evidence names (``new_port``, ``port``, ``ports``)."""
    if not isinstance(evidence, Mapping):
        return set()
    values: list[Any] = []
    for key in _PORT_KEYS:
        value = evidence.get(key)
        values.extend(value if isinstance(value, list | tuple) else [value])
    return parse_ports(values)


def protocols_of(ports: Iterable[str]) -> set[str]:
    """The protocols of ``number/protocol`` ports."""
    return {p.rsplit("/", 1)[1] for p in ports if "/" in p}


async def case_ports(db: AsyncSession, case: CtemCase) -> set[str]:
    """The exposed ports, with their protocol, of a case's signals (#4623); empty when unread. Never raises."""
    from app.models.ctem_signal import CtemSignal

    try:
        rows = await db.execute(select(CtemSignal.evidence).where(CtemSignal.case_id == case.id))
        found: set[str] = set()
        for evidence in rows.scalars():
            found |= evidence_ports(evidence)
        return found
    except Exception:
        logger.warning("The exposed ports of case %s were not read", getattr(case, "id", None), exc_info=True)
        return set()


def protocol_mismatch(exposed: set[str], checked: set[str] | None) -> str:
    """Why a check cannot prove an exposure case's ports (pure, #4623), ``""`` when it can.

    *exposed*: the case's ``number/protocol`` ports; *checked*: the ports the check read, or
    ``None`` when the writer did not name them. A check that read none of a port's protocol
    proves nothing about that port; a UDP port needs a check that names its protocol.
    """
    if not protocols_of(exposed):
        return ""
    if not checked:
        udp = sorted(p for p in exposed if p.endswith(f"/{UDP}"))
        if not udp:
            return ""
        return (
            f"protocol not stated: the case's exposed port(s) {', '.join(udp)} are UDP and only a check "
            "that read them over UDP (checked_ports) proves them"
        )
    read = protocols_of(checked)
    unread = sorted(p for p in exposed if p.rsplit("/", 1)[1] not in read)
    if not unread:
        return ""
    return (
        f"protocol mismatch: the check read {', '.join(sorted(checked))}, "
        f"never the case's exposed port(s) {', '.join(unread)} over their protocol"
    )


def _scenario_of(exercise: Any) -> str | None:
    if not isinstance(exercise, Mapping):
        return None
    scenario = exercise.get("exercise_scenario")
    if isinstance(scenario, Mapping):
        scenario = scenario.get("scenario_id")
    return str(scenario) if scenario else None


def plan_case(case: CtemCase, scenario_ids: Iterable[str], now: datetime) -> list[str]:
    """Write one pending ``scenario:<id>`` validation per new covering scenario and turn the plan on (pure).

    The scenarios written, in order; nothing changes when every one is already named.
    """
    known = scenario_refs(case.validations)
    added = [s for s in dict.fromkeys(str(s) for s in scenario_ids if s) if s not in known][:MAX_SCENARIOS]
    if not added:
        return []
    at = now.isoformat()
    entries = [
        {
            "provider": PROVIDER,
            "kind": RESCAN_KIND,
            "ref": scenario_ref(s),
            "result": "pending",
            "at": at,
            "mitigation_only": False,
            "note": "recurring OpenAEV scan covering the case's asset (#4301)",
        }
        for s in added
    ]
    case.validations = [*(case.validations or []), *entries]
    case.validation_plan = True
    return added


async def _assets_of_host(reader: Reader, integration_id: str, host: str) -> list[str]:
    """The OpenAEV assets whose hostname, name or address is *host*."""
    from app.integrations.providers.openaev._common import _multi_contains_filter, _search_body

    body = _search_body(
        size=10, filter_group=_multi_contains_filter(["asset_name", "asset_hostname", "asset_ips"], host)
    )
    found = await reader(integration_id, "post", "/api/endpoints/search", body)
    content = found.get("content", []) if isinstance(found, Mapping) else found
    wanted = host.lower()
    return [
        str(a.get("asset_id"))
        for a in (content if isinstance(content, list) else [])
        if isinstance(a, Mapping)
        and a.get("asset_id")
        and (
            str(a.get("asset_hostname") or "").lower() == wanted
            or str(a.get("asset_name") or "").lower() == wanted
            or wanted in [str(ip).lower() for ip in a.get("asset_ips") or []]
        )
    ]


async def covering_scenarios(
    reader: Reader,
    integration_id: str,
    host: str | None,
    protocols: set[str] | None = None,
    *,
    asset_id: str | None = None,
) -> list[str]:
    """The recurring OpenAEV scenarios whose port or service scan plays on *host*. Never raises.

    *asset_id* (#6699): the OpenAEV asset the case was opened from, read as it is; two assets may share a
    host name, so no name is searched then.

    *protocols* (#4623): the protocols the case's ports carry; a scan counts only when it reads
    every one of them (a TCP-only scan never covers a UDP port). ``None``: any port scan.
    """
    from app.integrations.providers.openaev._common import _search_body

    try:
        assets = [asset_id] if asset_id else await _assets_of_host(reader, integration_id, host or "")
        exercise_ids: list[str] = []
        for held in assets[:3]:
            page = await reader(
                integration_id,
                "post",
                f"/api/assets/{held}/injects/search",
                _search_body(page=0, size=INJECT_PAGE),
            )
            rows = page.get("content", []) if isinstance(page, Mapping) else page
            for row in rows if isinstance(rows, list) else []:
                if (
                    isinstance(row, Mapping)
                    and row.get("inject_exercise")
                    and is_exposure_scan(row)
                    and (not protocols or protocols <= scan_protocols(row))
                ):
                    exercise_ids.append(str(row["inject_exercise"]))
        exercise_ids = list(dict.fromkeys(exercise_ids))[:MAX_PARENTS]
        exercises = await asyncio.gather(
            *(reader(integration_id, "get", f"/api/exercises/{e}", None) for e in exercise_ids)
        )
        scenario_ids = list(dict.fromkeys(s for s in (_scenario_of(e) for e in exercises) if s))[:MAX_PARENTS]
        scenarios = await asyncio.gather(
            *(reader(integration_id, "get", f"/api/scenarios/{s}", None) for s in scenario_ids)
        )
    except Exception:
        logger.warning("OpenAEV coverage of %s not read for its exposure case", asset_id or host, exc_info=True)
        return []
    return [
        sid
        for sid, scenario in zip(scenario_ids, scenarios, strict=True)
        if isinstance(scenario, Mapping) and scenario.get("scenario_recurrence")
    ][:MAX_SCENARIOS]


async def _identity_reader(integration_id: str, method: str, path: str, body: Any) -> Any:
    """One OpenAEV read with the first identity OpenAEV accepts (#4292 reader); ``None`` when unread.

    #4558: it read with the owner's credential through a helper #4292 removed, so every
    coverage read failed on an import error and no case got its covering scan.
    """
    from app.services.ctem_openaev_events import GONE, _read_object

    found = await _read_object(integration_id, path, method=method, body=body)
    return None if found is GONE else found


async def _openaev_integrations(db: AsyncSession) -> list[str]:
    from app.models.integration import Integration

    rows = await db.execute(
        select(Integration.id).where(Integration.provider == PROVIDER, Integration.status == "connected")
    )
    return [str(i) for i in rows.scalars()]


async def attach_rescan_plans(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    batch: int = BATCH,
    reader: Reader | None = None,
    integration_ids: list[str] | None = None,
) -> int:
    """Link the open exposure cases with no scenario reference to the OpenAEV scan covering their host.

    Pages through the open ``close_exposure`` cases (newest first), skips the ones already
    naming a scenario and the ones found uncovered within :data:`RECHECK_AFTER`, reads OpenAEV
    for at most *batch* cases and writes the plan of :func:`plan_case` with one ``note`` event
    each. Stops before the next case past *deadline*. How many cases were planned. The caller
    commits.
    """
    now = now or datetime.now(UTC)
    reader = reader or _identity_reader
    integrations = integration_ids if integration_ids is not None else await _openaev_integrations(db)
    if not integrations:
        return 0
    _forget_aged_checks()
    planned = 0
    tried = 0
    page = batch * 5
    offset = 0
    while tried < batch:
        cases = (
            (
                await db.execute(
                    select(CtemCase)
                    .where(
                        CtemCase.remediation_kind == CLOSE_EXPOSURE,
                        CtemCase.state.in_(OPEN_STATES),
                        CtemCase.demo.is_(False),
                    )
                    .order_by(CtemCase.created_at.desc(), CtemCase.id)
                    .offset(offset)
                    .limit(page)
                )
            )
            .scalars()
            .all()
        )
        for case in cases:
            if tried >= batch or (deadline is not None and time.monotonic() >= deadline):
                return planned
            outcome = await _plan_one(db, case, integrations, reader, now)
            if outcome is None:
                continue
            tried += 1
            planned += int(outcome)
        if len(cases) < page:
            break
        offset += page
    return planned


def _forget_aged_checks() -> None:
    """Drop the uncovered marks older than :data:`RECHECK_AFTER` (the map stays bounded)."""
    limit = time.monotonic() - RECHECK_AFTER
    for case_id in [c for c, at in _checked_without_scan.items() if at <= limit]:
        _checked_without_scan.pop(case_id, None)


async def _plan_one(
    db: AsyncSession, case: CtemCase, integrations: list[str], reader: Reader, now: datetime
) -> bool | None:
    """Read OpenAEV for one case and write its plan.

    ``None`` when the case is skipped without a remote read (already planned, no host, found
    uncovered within :data:`RECHECK_AFTER`), ``False`` when read and uncovered (marked, so the
    next passes reach the older cases), ``True`` when planned.
    """
    from app.services.ctem_cases import SYSTEM_ACTOR

    case_id = str(case.id)
    if scenario_refs(case.validations) or case_id in _checked_without_scan:
        return None
    asset_id = case_asset_id(case)
    host = None if asset_id else case_host(case)
    if not asset_id and not host:
        return None
    protocols = protocols_of(await case_ports(db, case)) or None
    found: list[str] = []
    for integration_id in integrations:
        found += await covering_scenarios(reader, integration_id, host, protocols, asset_id=asset_id)
    added = plan_case(case, found, now)
    if not added:
        _checked_without_scan[case_id] = time.monotonic()
        return False
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=SYSTEM_ACTOR,
            kind="note",
            at=now,
            to_value=", ".join(scenario_ref(s) for s in added)[:300],
            reason=PLAN_REASON,
        )
    )
    return True
