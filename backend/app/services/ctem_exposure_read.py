# SPDX-License-Identifier: Apache-2.0

"""What was read open on an asset OpenAEV listed as exposed (#6698). Pure: no database, no remote read.

OpenAEV tells the platform when it creates an asset. That record names an address, never a port: it says the
asset exists, not that something answers on it. This module holds the facts the scope gate decides on:

- :func:`awaits_port`: whether a signal is such a listing with no port or service read yet;
- :func:`parse_port_value`: the host, port and service of an OpenAEV port finding;
- :func:`scan_width` and :func:`trace_result`: how wide a port scan was and what it read on one asset;
- :func:`with_ports` and :func:`with_scan_read`: the evidence once a port or a scan result was read.

``ctem_exposure_hold`` reads the database and OpenAEV and writes these on the signal.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

PROVIDER = "openaev"
#: The OpenAEV event and the trigger path of a listed asset.
LISTED_EVENT = "asset_created"
LISTED_PATH = "surface_drift"
#: How the event of an asset no other inventory source knows ends, after the source that found it.
UNKNOWN_ASSET_EVENT = "_unknown_asset"
#: The trigger path of an OpenAEV finding.
FINDING_PATH = "new_exposure"
#: The evidence keys written on a listed asset's signal once a port or a scan result was read.
PORTS = "ports"
PORTS_WITHOUT_PROTOCOL = "ports_without_protocol"
PORT_SERVICES = "port_services"
SCAN_READS = "port_scan_reads"
SCANS_DUE = "port_scans_due"
SCANS_LOOKED_AT = "port_scans_looked_at"
#: Set when a scan counted open ports on the asset and OpenAEV names none of them.
OPEN_PORT_UNNAMED = "open_port_unnamed"
#: The keys a new delivery of the same asset never carries, so never erases.
CARRIED_KEYS: tuple[str, ...] = (
    PORTS,
    PORTS_WITHOUT_PROTOCOL,
    PORT_SERVICES,
    SCAN_READS,
    SCANS_DUE,
    SCANS_LOOKED_AT,
    OPEN_PORT_UNNAMED,
)
#: Scan results and due scans kept per signal, the newest.
READS_KEPT = 5
DUE_KEPT = 10
#: Ports kept per signal.
PORTS_KEPT = 50
#: The results of a scan on one asset.
NONE_OPEN = "none_open"
OPEN = "open"
NO_ANSWER = "no_answer"
#: The OpenAEV finding types whose value is an open port.
PORT_FINDING_TYPES: frozenset[str] = frozenset({"port", "portscan"})
#: The TCP ports a scan reads at least for "none open" to settle an asset: Nmap's own default selection.
WIDE_TCP_PORTS = 1000
#: Nmap's default selection over UDP in the OpenAEV injector.
DEFAULT_UDP_PORTS = 100
#: The ports a web application answers on by design.
WEB_PORTS: frozenset[int] = frozenset({80, 443})

_PORT_VALUE = re.compile(
    r"^(?:(?P<host>\S+):)?(?P<port>\d{1,5})(?:\s*/\s*(?P<protocol>tcp|udp))?(?:\s*\((?P<service>[^()]*)\))?$",
    re.IGNORECASE,
)
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9_](?:[a-z0-9_-]{0,62})(?:\.[a-z0-9_-]{1,63})*$", re.IGNORECASE)
#: A FIN scan reports a silent port as open or filtered: its "no open port" proves nothing.
_FIN_SCAN = re.compile(r"(?<![a-z0-9])-sf(?![a-z])|\bfin\b", re.IGNORECASE)
_HOST_UP = re.compile(r": host up, (no|\d+) open ports?\s*$", re.IGNORECASE)
#: The OpenAEV trace statuses that say the target answered, and the ones that say nothing of it.
_ANSWERED = frozenset({"EXECUTED", "EXECUTED_WITH_CLEANUP_FAILURE", "SUCCESS"})
_PROGRESS = frozenset({"", "INFO"})


def _list(value: Any) -> list[Any]:
    if isinstance(value, list | tuple):
        return list(value)
    return [] if value is None else [value]


def named_ports(evidence: Any) -> list[str]:
    """The ports *evidence* names, as written."""
    if not isinstance(evidence, Mapping):
        return []
    values = [v for key in (PORTS, "port", "new_port") for v in _list(evidence.get(key))]
    return list(dict.fromkeys(str(v).strip() for v in values if str(v or "").strip()))


def is_unknown_asset(evidence: Any) -> bool:
    """Whether a signal is an asset only its own source knows: its event is ``<source>_unknown_asset``."""
    return isinstance(evidence, Mapping) and str(evidence.get("event") or "").endswith(UNKNOWN_ASSET_EVENT)


def is_listed_asset(provider: Any, trigger_path: Any, evidence: Any) -> bool:
    """Whether a signal is an asset OpenAEV listed as exposed when it created it."""
    return (
        provider == PROVIDER
        and trigger_path == LISTED_PATH
        and isinstance(evidence, Mapping)
        and evidence.get("event") == LISTED_EVENT
    )


def awaits_port(provider: Any, trigger_path: Any, evidence: Any) -> bool:
    """Whether a signal is a listed asset on which no port and no service was read."""
    return (
        is_listed_asset(provider, trigger_path, evidence)
        and evidence.get(OPEN_PORT_UNNAMED) is not True
        and not named_ports(evidence)
        and not any(str(s or "").strip() for s in _list(evidence.get("services")))
    )


def awaits_port_name(evidence: Any) -> bool:
    """Whether a scan counted an open port OpenAEV has not named yet, and is still to be read again."""
    if not isinstance(evidence, Mapping) or evidence.get(OPEN_PORT_UNNAMED) is True or named_ports(evidence):
        return False
    due = due_scans(evidence)
    return any(
        isinstance(read, dict) and read.get("result") == OPEN and read.get("inject_id") in due
        for read in _list(evidence.get(SCAN_READS))
    )


def clean_read(evidence: Any) -> dict[str, Any] | None:
    """The newest scan result that settles a listed asset: wide enough over TCP, and no port open."""
    reads = evidence.get(SCAN_READS) if isinstance(evidence, Mapping) else None
    for read in reversed(reads if isinstance(reads, list) else []):
        if isinstance(read, dict) and read.get("result") == NONE_OPEN and read.get("wide") is True:
            return read
    return None


def web_ports_only(evidence: Any) -> bool:
    """Whether a listed web application answers on 80 or 443 and on nothing else."""
    if not isinstance(evidence, Mapping) or str(evidence.get("asset_category") or "").upper() != "WEB_APPLICATION":
        return False
    heads = [p.split("/", 1)[0].strip() for p in named_ports(evidence)]
    return bool(heads) and all(h.isdigit() and int(h) in WEB_PORTS for h in heads)


def parse_port_value(value: Any) -> dict[str, Any] | None:
    """``host``, ``port``, ``protocol`` and ``service`` of a port finding value; ``None`` when it names no port.

    OpenAEV writes ``<host>:<port> (<service>)`` or the port alone. ``protocol`` is empty when the value
    states none: a bare port is never read as TCP.
    """
    found = _PORT_VALUE.match(str(value or "").strip())
    if found is None or not 1 <= int(found["port"]) <= 65535:
        return None
    host = (found["host"] or "").strip("[]").rstrip(".")
    if host:
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            if not _HOSTNAME.match(host):
                return None
            host = host.lower()
    return {
        "host": host,
        "port": int(found["port"]),
        "protocol": (found["protocol"] or "").lower(),
        "service": (found["service"] or "").strip()[:100],
    }


def host_key(host: str) -> str:
    """The evidence key of a parsed host: ``ips`` or ``hostnames``."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "hostnames"
    return "ips"


def with_ports(evidence: Mapping[str, Any], found: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """*evidence* with the ports of *found* (:func:`parse_port_value`) written, ``None`` when it knew them all.

    A port whose protocol is not known is written as its number and named in ``ports_without_protocol``.
    """
    ports = named_ports(evidence)
    unknown = [str(p) for p in _list(evidence.get(PORTS_WITHOUT_PROTOCOL))]
    services = dict(evidence.get(PORT_SERVICES) or {})
    added = False
    for entry in found:
        number = str(entry["port"])
        protocol = str(entry.get("protocol") or "")
        name = f"{number}/{protocol}" if protocol else number
        if name in ports or (not protocol and any(p.split("/", 1)[0] == number for p in ports)):
            continue
        if len(ports) >= PORTS_KEPT:
            break
        if protocol and number in ports:
            # The same port, its protocol known at last.
            ports.remove(number)
            unknown = [p for p in unknown if p != number]
            services.pop(number, None)
        ports.append(name)
        if not protocol:
            unknown.append(number)
        if entry.get("service"):
            services[name] = str(entry["service"])
        added = True
    if not added:
        return None
    out = {k: v for k, v in evidence.items() if k not in (PORTS_WITHOUT_PROTOCOL, PORT_SERVICES, SCANS_DUE)}
    out[PORTS] = ports
    if unknown:
        out[PORTS_WITHOUT_PROTOCOL] = unknown
    if services:
        out[PORT_SERVICES] = services
    return out


def _content(row: Mapping[str, Any], key: str) -> str:
    content = row.get("inject_content")
    value = content.get(key) if isinstance(content, Mapping) else None
    if isinstance(value, list):
        value = value[0] if value else None
    return "" if value is None else str(value).replace(" ", "")


def _port_count(spec: str) -> int:
    ports: set[int] = set()
    for part in spec.split(","):
        first, _, last = part.split(":", 1)[-1].partition("-")
        if first.isdigit() and (not last or last.isdigit()):
            ports.update(range(int(first), min(int(last or first), 65535) + 1))
    return len(ports)


def scan_width(row: Mapping[str, Any]) -> dict[str, Any]:
    """The protocols and ports a scan inject reads, and whether "none open" there settles an asset.

    ``ports`` is the list asked for, ``top N`` or empty when the inject does not say; ``wide`` needs at
    least :data:`WIDE_TCP_PORTS` ports over TCP and a scan type that tells an open port from a silent one.
    """
    from app.services.ctem_exposure_rescan import TCP, row_text, scan_protocols

    text = row_text(row)
    protocols = sorted(scan_protocols(row))
    listed, top = _content(row, "ports"), _content(row, "top_ports")
    if listed:
        ports, count = listed[:200], _port_count(listed)
    elif top.isdigit():
        ports, count = f"top {int(top)}", int(top)
    elif "nmap" in text:
        count = WIDE_TCP_PORTS if TCP in protocols else DEFAULT_UDP_PORTS
        ports = f"top {count}"
    else:
        ports, count = "", 0
    return {
        "protocols": protocols,
        "ports": ports,
        "count": count,
        "wide": TCP in protocols and count >= WIDE_TCP_PORTS and not _FIN_SCAN.search(text),
    }


def trace_result(traces: Any) -> str | None:
    """What a finished scan read on one asset, from the traces scoped to it; ``None`` when it has none.

    :data:`OPEN` when a target of the asset has an open port; :data:`NONE_OPEN` when every target answered
    and none has one; :data:`NO_ANSWER` for anything else (host down, cut by a timeout, not scanned, error).
    """
    results: set[str] = set()
    for trace in traces if isinstance(traces, list) else []:
        if not isinstance(trace, Mapping):
            continue
        status = str(trace.get("execution_status") or "").strip().upper()
        if status in _PROGRESS:
            continue
        up = _HOST_UP.search(str(trace.get("execution_message") or "").strip())
        if up is None or status not in _ANSWERED:
            results.add(NO_ANSWER)
        else:
            results.add(NONE_OPEN if up[1].lower() == "no" or int(up[1]) == 0 else OPEN)
    for result in (OPEN, NO_ANSWER, NONE_OPEN):
        if result in results:
            return result
    return None


def with_scan_read(
    evidence: Mapping[str, Any], inject_id: str, result: str, width: Mapping[str, Any], at: datetime
) -> dict[str, Any]:
    """*evidence* with the result of one scan recorded, its width beside it, and the scan no longer due."""
    reads = [r for r in _list(evidence.get(SCAN_READS)) if isinstance(r, dict) and r.get("inject_id") != inject_id]
    reads.append({"inject_id": inject_id, "result": result, "read_at": at.isoformat(), **width})
    kept = reads[-READS_KEPT:]
    clean = clean_read({SCAN_READS: reads})
    if clean is not None and clean not in kept:
        # The result that settled the asset stays, whatever number of scans got no answer since.
        kept = [clean, *kept[1:]]
    return {**without_due(evidence, inject_id), SCAN_READS: kept}


def due_scans(evidence: Any) -> list[str]:
    """The finished scans whose result on the asset is still to be read."""
    return [str(i) for i in _list(evidence.get(SCANS_DUE)) if i] if isinstance(evidence, Mapping) else []


def read_scans(evidence: Any) -> set[str]:
    """The scans whose result on the asset is already recorded."""
    reads = _list(evidence.get(SCAN_READS)) if isinstance(evidence, Mapping) else []
    return {str(r.get("inject_id")) for r in reads if isinstance(r, dict)}


def with_due(evidence: Mapping[str, Any], inject_ids: Iterable[str]) -> dict[str, Any] | None:
    """*evidence* with the scans to read added, ``None`` when each one is already due or read."""
    known = due_scans(evidence)
    done = read_scans(evidence)
    added = [i for i in dict.fromkeys(inject_ids) if i and i not in known and i not in done]
    if not added:
        return None
    out = {k: v for k, v in evidence.items() if k != SCANS_LOOKED_AT}
    out[SCANS_DUE] = [*known, *added][-DUE_KEPT:]
    return out


def without_due(evidence: Mapping[str, Any], inject_id: str) -> dict[str, Any]:
    """*evidence* with one scan no longer due."""
    left = [i for i in due_scans(evidence) if i != inject_id]
    out = {k: v for k, v in evidence.items() if k != SCANS_DUE}
    if left:
        out[SCANS_DUE] = left
    return out


def carry(before: Mapping[str, Any], merged: dict[str, Any]) -> None:
    """Keep on *merged*, a new delivery of a listed asset, what was read on it since the first one."""
    if merged.get("event") != LISTED_EVENT or before.get("event") != LISTED_EVENT:
        return
    for key in CARRIED_KEYS:
        if key in before and key not in merged:
            merged[key] = before[key]
