# SPDX-License-Identifier: Apache-2.0

"""Whether two signals on one device are about the same finding (#7007, pure).

A device carries many findings at once: a CVE of its browser, an open port, a silent sensor, a tool someone installed.
Only a signal about the same finding confirms, proves or contradicts another. :func:`marks_of` reads what a signal
names, :func:`same_finding` compares two of them:

1. A signal that names a flaw (a CVE, or an advisory when it has no CVE) is related by a shared flaw and by nothing
   else: two CVEs of one product are two findings.
2. With no flaw on either side, whatever the trigger path: the same finding id
   (``exposure_findings.finding_key``, #6859), then the same port, then the same service.
3. The same product relates them only on the same trigger path.
4. A signal that names none of these is related to nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.services import ctem_exposure_read as exposure_read

#: The evidence keys that name a flaw: read as the flaw, never as another id of the finding.
_FLAW_KEYS: frozenset[str] = frozenset({"cve", "cves", "cve_id", "cve_ids", "advisory_id", "ghsa_id"})
#: The evidence keys that name a product. ``affected_package`` is one: a package holds several flaws (#6859).
_PRODUCT_KEYS: tuple[str, ...] = ("software", "products", "cpe", "affected_package")
#: The start of a finding id that names a check of its source: two checks are two flaws, even on one port.
_CHECK = "check:"
#: The characters JSON writes as they are: what a stored evidence is searched on.
_PLAIN = re.compile(r"[A-Za-z0-9._:/-]+")


@dataclass(frozen=True)
class FindingMarks:
    """What one signal names of its finding."""

    path: str
    source: str
    flaws: frozenset[str] = frozenset()
    #: Its source's id of the finding, ``""`` when it has none. Only compared with an id of the same source.
    key: str = ""
    #: ``(number, protocol)``, the protocol empty when the signal states none.
    ports: frozenset[tuple[int, str]] = frozenset()
    services: frozenset[str] = frozenset()
    products: frozenset[str] = frozenset()
    #: Lower-case texts, one of which is in the stored evidence (or is the source's object id) of any signal that
    #: shares the id, a service or a product: a database read narrows on them, and on the flaws and the port numbers,
    #: before the exact comparison.
    terms: frozenset[str] = frozenset()

    @property
    def named(self) -> bool:
        """Whether the signal names anything another one can share."""
        return bool(self.flaws or self.key or self.ports or self.services or self.products)


def _values(evidence: Mapping[str, Any], *keys: str) -> list[Any]:
    out: list[Any] = []
    for key in keys:
        value = evidence.get(key)
        out.extend(value if isinstance(value, list | tuple) else [value])
    return [v for v in out if v is not None and str(v).strip()]


def _folded(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def _port(value: Any) -> tuple[tuple[int, str] | None, str]:
    """The port and the service name one evidence value gives: ``443/tcp nginx``, ``host:443 (http)``, a mapping."""
    if isinstance(value, Mapping):
        name = value.get("product") or value.get("name") or value.get("service") or ""
        found = exposure_read.parse_port_value(value.get("port"))
        if found is None:
            return None, str(name)
        protocol = value.get("transport") or value.get("protocol") or found["protocol"]
        return (found["port"], str(protocol or "").strip().lower()), str(name)
    text = str(value).strip()
    found = exposure_read.parse_port_value(text)
    name = found["service"] if found else ""
    if found is None:
        head, _, tail = text.partition(" ")
        found = exposure_read.parse_port_value(head)
        name = tail.strip() if found else text
    return ((found["port"], found["protocol"]) if found else None), name


def _ports_and_services(evidence: Mapping[str, Any]) -> tuple[set[tuple[int, str]], list[str]]:
    """The ports a signal is about and the services it names.

    ``new_port`` or ``port`` is the finding; ``ports`` beside it lists what else the host answers on.
    """
    from app.services.ctem_exposure_hold import finding_ports

    read = [_port(v) for v in _values(evidence, "new_port", "port")] or [_port(v) for v in _values(evidence, "ports")]
    if not read:
        read = [((int(p["port"]), str(p["protocol"]).lower()), str(p["service"])) for p in finding_ports(evidence)]
    ports = {port for port, _name in read if port is not None}
    listed = [_port(v) for v in _values(evidence, "services")]
    ports = ports or {port for port, _name in listed if port is not None}
    return ports, [name for port, name in (*read, *listed) if name and (port is None or port in ports)]


def _finding_id(evidence: Mapping[str, Any], subject_ref: str, external_id: str | None) -> str:
    """The id of the finding by the one key rule (``exposure_findings.finding_key``), ``""`` when it names none.

    A signal is not a row of that table, so three answers of the rule are left out: the flaw (compared apart), the
    package alone (a product), and the source's object id, which on a device signal is often the id of the device: it
    counts only for a flaw in a file, where the rule needs it to tell two flaws of one rule apart.
    """
    from app.services.exposure_findings import finding_key

    own = {k: v for k, v in evidence.items() if k not in _FLAW_KEYS and k != "affected_package"}
    key = finding_key(own, ref=subject_ref, external_id=str(external_id or "") if own.get("affected_file") else "")
    return "" if key.casefold() == subject_ref.strip().casefold() else key


def _terms(values: Iterable[str]) -> frozenset[str]:
    """A text of each value found in any stored evidence that holds it: its longest plain run, else the whole value as
    JSON writes it, escaped or not."""
    out: set[str] = set()
    for value in values:
        if runs := _PLAIN.findall(value):
            out.add(max(runs, key=len).lower())
        elif value.strip():
            out |= {value.strip().lower(), json.dumps(value.strip())[1:-1].lower()}
    return frozenset(out)


def marks_of(
    *,
    trigger_path: str,
    source_provider: str,
    subject_ref: str,
    source_external_id: str | None,
    evidence: Mapping[str, Any],
    cves: Iterable[str],
    reads_flaws: bool = True,
) -> FindingMarks:
    """What a signal names of its finding. *cves*: the ones it names; *reads_flaws* false for a signal whose cited
    CVEs are context (a coverage gap, #4815)."""
    from app.services.exposure_findings import advisory_id

    source = source_provider.strip().lower()
    flaws = {c.upper() for c in cves} if reads_flaws else set()
    if reads_flaws and (advisory := advisory_id(evidence)):
        flaws.add(advisory.upper())
    if flaws:
        return FindingMarks(path=trigger_path, source=source, flaws=frozenset(flaws))
    key = _finding_id(evidence, subject_ref, source_external_id)
    ports, services = _ports_and_services(evidence)
    products = [str(v) for v in _values(evidence, *_PRODUCT_KEYS)]
    # The id as its signal writes it: its prefix, and the issue or resource after it, are not beside it there.
    written = [part for part in re.split(r"[#@]", key.partition(":")[2] or key) if part][:1]
    return FindingMarks(
        path=trigger_path,
        source=source,
        key=key,
        ports=frozenset(ports),
        services=frozenset(map(_folded, services)),
        products=frozenset(map(_folded, products)),
        terms=_terms([*written, *services, *products]),
    )


def _share_port(mine: frozenset[tuple[int, str]], other: frozenset[tuple[int, str]]) -> bool:
    """Whether both name one port: the same number, and the same protocol when both state it."""
    return any(a == b and (not p or not q or p == q) for a, p in mine for b, q in other)


def same_finding(mine: FindingMarks, other: FindingMarks) -> bool:
    """Whether two signals on one device are about the same finding (the rules of this module)."""
    if mine.flaws or other.flaws:
        return bool(mine.flaws & other.flaws)
    if mine.key and other.key and mine.source == other.source:
        if mine.key == other.key:
            return True
        if mine.key.startswith(_CHECK) and other.key.startswith(_CHECK):
            return False
    if mine.ports and other.ports:
        return _share_port(mine.ports, other.ports)
    if mine.services & other.services:
        return True
    return mine.path == other.path and bool(mine.products & other.products)
