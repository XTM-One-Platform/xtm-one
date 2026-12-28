# SPDX-License-Identifier: Apache-2.0

"""The outside lens, first version (CTEM-26, #1110): the attack surface pass.

An opt-in, scheduled pass reads the outside view of the organization's owned
domains and address ranges from every connected attack-surface provider the
profile declares (``READERS``: Shodan, Censys, Google Threat Intelligence ASM), merges
them into one observation per public host
(``models/ctem_surface_observation.py``) and diffs it, in code, against the
previous pass and against the profile. Each difference is a signal of the
outside lens (``services/ctem_signals.record_signal``, recorded by ``system``):

- path 5, new exposure: a declared asset that is not internet-facing answers,
  or a declared asset answers on a port it did not answer on before;
- path 6, stale or orphaned asset: a name that resolves to nothing, a name of
  an owned domain whose address is outside the owned ranges, or a host unseen
  for ``attack_surface.stale_after_days``;
- path 7, attack-surface drift: a host that is neither declared nor seen by an
  earlier pass (the reconcile leaves it ``to_validate``).

The first pass sets the baseline: it raises paths 5 and 6 (they compare with
the profile) and no path 7. A later pass raises a new host on path 7 only when
both its own read and the previous pass's read of the provider and scope that
saw it were complete, and the provider did not know the host before the
previous pass (#1498): a host a partial read missed joins the baseline
silently. Every committed pass is stored with what it read
(``models/ctem_surface_pass.py``).

The TLS posture a provider states for a port (#3832, ``services/ctem_surface_crypto.py``) is
kept on the port: a later pass raises a crypto change only when it regresses (a lower protocol
version, a weaker key or signature, a new ECDSA P-256 authority, a post-quantum key exchange
gone) or when a new host states a classical-only key exchange. A port's first crypto read
joins the baseline silently; the full inventory is counted on the pass, never a signal.
The model writes nothing here: the spine (scope gate, cases) decides what each signal becomes. No gate. Design:
``dev-docs/ctem-attack-surface.md``.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import Text, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_surface_observation import CtemSurfaceObservation
from app.models.ctem_surface_pass import CtemSurfacePass
from app.services import ctem_surface_crypto as crypto
from app.services.ctem_surface_crypto import TlsPosture

logger = logging.getLogger(__name__)

#: The providers the pass can read today, by integration provider name (``READERS`` builds them).
SUPPORTED_PROVIDERS: tuple[str, ...] = ("shodan", "censys", "gti")
#: Providers XTM One connects that cannot fill an observation, with the reason (``dev-docs/ctem-attack-surface.md``).
NOT_SUPPORTED: dict[str, str] = {
    "securityscorecard": "the API answers scores and findings per issue type, not a host inventory with its open ports",
    "socradar": "the ASM digital asset list carries names, source and monitoring state, no address and no open ports",
    "domaintools": "DNS and WHOIS history only: no open ports, and its view is the registrar's, not the reachable surface",
    "rapid7": "InsightVM assets are the inside scan of managed assets, not the outside view",
}
#: The source label of a pass signal.
SOURCE = "attack_surface"


@dataclass(frozen=True)
class Port:
    port: int
    transport: str = "tcp"
    product: str = ""
    #: The TLS posture the provider states for the service (#3832), ``None`` when it states none.
    tls: TlsPosture | None = None

    @property
    def key(self) -> str:
        return f"{self.port}/{self.transport}"

    def as_row(self) -> dict[str, Any]:
        out: dict[str, Any] = {"port": self.port, "transport": self.transport, "product": self.product}
        if self.tls is not None:
            out["tls"] = self.tls.as_dict()
        return out


def _add_port(ports: list[Port], port: Port) -> None:
    """Add *port* to *ports*, or complete the TLS posture of the port already there (#3832)."""
    for index, known in enumerate(ports):
        if known.key == port.key:
            if port.tls is not None:
                tls = port.tls.merged(known.tls) if known.tls is None else known.tls.merged(port.tls)
                ports[index] = replace(known, product=known.product or port.product, tls=tls)
            return
    ports.append(port)


def _postures(ports: Iterable[Port]) -> dict[str, TlsPosture]:
    return {p.key: p.tls for p in ports if p.tls is not None}


@dataclass
class Observation:
    """What the provider saw of one public host in this pass."""

    host: str
    ip: str = ""
    ports: list[Port] = field(default_factory=list)
    cert_names: list[str] = field(default_factory=list)
    dns_target: str = ""
    #: False for a name the provider lists with no record behind it.
    resolves: bool = True
    #: The providers that saw the host in this pass (set by ``merge_observations``).
    providers: list[str] = field(default_factory=list)
    #: The reads that saw it, ``<provider>|<scope>`` (an owned domain, a range, ``*``).
    reads: list[str] = field(default_factory=list)
    #: The earliest time the provider's own data shows the host existed (a DNS record's
    #: ``last_seen``, a banner's ``timestamp``, an ASM entity's ``first_seen``).
    known_since: datetime | None = None
    #: The reads that reported each port, by port key (set by ``merge_observations``, #3950);
    #: a port absent from it was reported by every read of :attr:`reads`.
    port_reads: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ReadCoverage:
    """What one provider query read in a pass: its scope, pages, records, whether it hit its bound,
    and whether it failed (``error``: the provider's answer), which leaves its scope unread."""

    provider: str
    scope: str
    kind: str
    pages: int
    records: int
    truncated: bool = False
    failed: bool = False
    error: str = ""
    #: The records the provider says the query matches (0: it states none), #3079.
    total: int = 0
    #: What ended the read (#3079): ``provider_end`` (the provider has no more),
    #: ``empty_page`` (a page came back empty before the stated total) or ``bound``
    #: (the page bound stopped it with records left); empty when not stated.
    stop: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "scope": self.scope,
            "kind": self.kind,
            "pages": self.pages,
            "records": self.records,
            "truncated": self.truncated,
        }
        if self.total:
            out["total"] = self.total
        if self.stop:
            out["stop"] = self.stop
        if self.failed:
            out["failed"] = True
            out["error"] = self.error[:300]
        return out


@dataclass(frozen=True)
class PreviousPass:
    """The pass the diff compares with: when it ran and the status of each of its reads."""

    at: datetime
    statuses: dict[str, str]


#: The mark the purge of every signal (#2578) leaves on a host whose new-host signal it
#: deleted: the next pass that sees the host raises it again once, without the provider-date
#: check (the provider saw it before the previous pass by definition), then drops the mark.
REARM_NEW_HOST = "rearm:new_host"
#: The reason of a new-host drift a baseline row raises again (#4026): the host WAS seen by an earlier
#: pass (it is in the baseline), so the wording of a pass's own new host ("nor seen by an earlier pass")
#: would be false; it says only what holds, and names no purge or re-raise (#2815).
REARM_NEW_HOST_REASON = "a host on the attack surface the inventory does not declare"


@dataclass(frozen=True)
class Baseline:
    """What an earlier pass kept of one host (``signalled``: the signal keys still holding;
    ``ip``: the address it was last seen on, so a host in scope only by its address keeps
    its unseen check)."""

    host: str
    ports: tuple[str, ...]
    last_seen_at: datetime
    signalled: tuple[str, ...] = ()
    ip: str = ""
    dns_target: str = ""
    #: The TLS posture each port had at the last sighting (#3832), by port key.
    tls: dict[str, TlsPosture] = field(default_factory=dict)
    #: The providers of the pass that last stored the host (#4180, its ``source_provider`` split on
    #: ``+``); empty when not stated.
    providers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    """One difference the pass records as a signal."""

    trigger_path: str
    host: str
    reason: str
    detail: str
    evidence: dict[str, Any]

    @property
    def dedupe_key(self) -> str:
        return f"{self.trigger_path}:{SOURCE}:{self.host}:{self.detail}"[:200]


class SurfaceReader(Protocol):
    """A provider's outside view of owned domains and ranges."""

    provider: str

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]: ...


def read_key(provider: str, scope: str) -> str:
    return f"{provider}|{scope}"


#: The scope of a coverage entry that stands for a whole provider read (#4180): the provider
#: refused its credential or failed every query, so nothing of it was read in this pass.
WHOLE_PROVIDER_SCOPE = "*"


def unread_scopes(coverage: Iterable[ReadCoverage]) -> list[str]:
    """The scopes (owned domains, ranges) a failed query left unread in this pass."""
    return list(dict.fromkeys(c.scope for c in coverage if c.failed and c.scope != WHOLE_PROVIDER_SCOPE))


def failed_providers(coverage: Iterable[ReadCoverage]) -> dict[str, str]:
    """The providers of a merged pass that could not be read at all (#4180), with their error."""
    return {c.provider: c.error for c in coverage if c.failed and c.scope == WHOLE_PROVIDER_SCOPE}


def read_statuses(coverage: Iterable[ReadCoverage]) -> dict[str, str]:
    """The status of each read of a pass: ``failed`` when a query of its scope failed,
    ``truncated`` when a query hit its page bound, ``empty`` when its queries answered
    nothing, else ``complete``."""
    grouped: dict[str, list[ReadCoverage]] = {}
    for item in coverage:
        grouped.setdefault(read_key(item.provider, item.scope), []).append(item)
    out: dict[str, str] = {}
    for key, items in grouped.items():
        if any(i.failed for i in items):
            out[key] = "failed"
        elif any(i.truncated for i in items):
            out[key] = "truncated"
        elif sum(i.records for i in items) == 0:
            out[key] = "empty"
        else:
            out[key] = "complete"
    return out


def _when(value: object) -> datetime | None:
    """A provider timestamp (ISO 8601, naive read as UTC), or ``None``."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _earliest(current: datetime | None, value: object) -> datetime | None:
    when = _when(value)
    if when is None:
        return current
    return when if current is None or when < current else current


def new_host_withheld(obs: Observation, previous: PreviousPass | None, statuses: dict[str, str]) -> str:
    """Why a host absent from the baseline is not a new host (path 7), or ``""`` when it is one.

    A host is new only when every read that saw it is complete in this pass and
    was complete in the previous one, and the provider's own data does not date
    it before the previous pass.
    """
    if previous is None:
        return "no_previous_pass"
    if obs.known_since is not None and obs.known_since <= previous.at:
        return "known_to_provider"
    if not obs.reads:
        return "read_unknown"
    for read in obs.reads:
        now_status = statuses.get(read) or "unknown"
        if now_status != "complete":
            return f"read_{now_status}"
        before_status = previous.statuses.get(read) or "missing"
        if before_status != "complete":
            return f"previous_read_{before_status}"
    return ""


def new_port_withheld(obs: Observation, port_key: str, previous: PreviousPass | None) -> str:
    """Why a port absent from a known host's baseline is not a new port (#3950), or ``""``.

    A port is new only when at least one read that reports it was complete in the previous
    pass: that read could have seen the port then and did not. A port only reads that the
    previous pass did not complete report (a provider added to the policy, a scope read for
    the first time) joins the baseline silently, as a first TLS posture does (#3832).
    Without a recorded previous pass the port is compared with the baseline as before.
    """
    if previous is None:
        return ""
    reads = obs.port_reads.get(port_key) or obs.reads
    if not reads:
        return ""
    statuses = [previous.statuses.get(read) or "missing" for read in reads]
    if "complete" in statuses:
        return ""
    return f"previous_read_{statuses[0]}"


def new_ports(
    obs: Observation,
    before: Baseline,
    previous: PreviousPass | None,
    withheld: dict[str, str] | None,
) -> list[Port]:
    """The ports of *obs* not in *before* that count as new (#3950); the others land in
    *withheld* as ``<host> <port>`` with the reason."""
    out: list[Port] = []
    for port in obs.ports:
        if port.key in before.ports:
            continue
        why = new_port_withheld(obs, port.key, previous)
        if why:
            if withheld is not None:
                withheld[f"{host_key(obs.host)} {port.key}"] = why
            continue
        out.append(port)
    return out


# ── the diff, pure ──────────────────────────────────────────────────────


def host_key(value: object) -> str:
    from app.services.ctem_scope_gate import stable_key

    return stable_key(value)


def _in_ranges(ip: str, ranges: Iterable[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for block in ranges:
        try:
            if address in ipaddress.ip_network(block, strict=False):
                return True
        except ValueError:
            continue
    return False


def _owned_domain(host: str, domains: Iterable[str]) -> str:
    for owned in domains:
        if host == owned or host.endswith(f".{owned}"):
            return owned
    return ""


def in_scope(host: str, ip: str, domains: Iterable[str], ranges: Iterable[str]) -> bool:
    """Whether a host a provider returned is the organization's own: a name under an owned
    domain, or an address (the host itself or its IP) inside an owned range.

    A provider answers other names too (the reverse DNS of a shared hosting IP, another
    tenant's name on the same address): those are context, never a host of the surface.
    """
    ranges = list(ranges)
    return bool(_owned_domain(host, domains) or (ip and _in_ranges(ip, ranges)) or _in_ranges(host, ranges))


class _Declared(dict[str, Any]):
    """The profile's assets by every exact key a host can match, plus the bare hostnames (#2840).

    ``by`` names the identity field each exact key came from; ``hostnames`` holds the bare
    ``hostname`` of each asset, matched by :func:`declared_match` only against an observed name
    under one of ``domains`` (the owned domains), never across domains on a first label alone.
    ``ip_holders`` counts the assets holding each address key: the first one keeps the key, the
    count tells a caller an address shared by several assets names none of them (#4371).
    """

    def __init__(self, domains: Iterable[str] = ()) -> None:
        super().__init__()
        self.by: dict[str, str] = {}
        self.hostnames: dict[str, Any] = {}
        self.domains: list[str] = list(domains)
        self.ip_holders: dict[str, int] = {}

    def add(self, key: str, asset: Any, by: str) -> None:
        if key and key not in self:
            self[key] = asset
            self.by[key] = by


def _ip_keys(value: object) -> list[str]:
    from app.services.inventory.asset_identity import normalize_identifier

    keys = [host_key(value), normalize_identifier("ip", value)]
    return [k for i, k in enumerate(keys) if k and k not in keys[:i]]


def _declared(profile: Any) -> _Declared:
    """The profile's assets by every key a host can match: name, external id, FQDN, IP (#2840).

    The first asset holding a key keeps it. A bare ``hostname`` is kept apart (see :class:`_Declared`).
    """
    from app.services.inventory.asset_identity import normalize_identifier

    out = _Declared(getattr(profile, "owned_domains", []) or [])
    for asset in getattr(profile, "assets_exposure", []) or []:
        out.add(host_key(asset.name), asset, "name")
        out.add(host_key(asset.external_id), asset, "external_id")
        out.add(normalize_identifier("fqdn", getattr(asset, "fqdn", "")), asset, "fqdn")
        held: set[str] = set()
        for ip in getattr(asset, "ip", None) or []:
            for key in _ip_keys(ip):
                out.add(key, asset, "ip")
                held.add(key)
        for key in held:
            out.ip_holders[key] = out.ip_holders.get(key, 0) + 1
        raw = getattr(asset, "hostname", "") or ""
        # #2837: a hostname key only from a bare name, never the first label of an FQDN.
        if raw and not normalize_identifier("fqdn", raw):
            bare = normalize_identifier("hostname", raw)
            if bare:
                out.hostnames.setdefault(bare, asset)
    return out


def declared_match(declared: dict[str, Any], host: str, ip: str = "") -> tuple[Any, str]:
    """The declared asset an observed *host* (and its *ip*) is, with the key kind that matched.

    ``(None, "")`` when none. An IP key matches only an observed name under an owned domain of
    the index, or the address itself: another name a provider reports on a declared address
    (reverse DNS of a shared hosting IP, another tenant's name) stays foreign. A bare hostname
    matches only a name whose first label equals it and that lies under an owned domain.
    """
    by = getattr(declared, "by", {})
    domains = getattr(declared, "domains", [])
    key = host_key(host)
    if key and key in declared:
        return declared[key], by.get(key, "name")
    # The address itself, or a name under an owned domain; any other name on the address stays foreign.
    if ip and key and (key in _ip_keys(ip) or _owned_domain(key, domains)):
        for ip_key in _ip_keys(ip):
            if ip_key in declared:
                return declared[ip_key], by.get(ip_key, "ip")
    hostnames = getattr(declared, "hostnames", {})
    if key and "." in key and hostnames and _owned_domain(key, domains):
        asset = hostnames.get(key.split(".", 1)[0])
        if asset is not None:
            return asset, "hostname"
    return None, ""


def diff(
    profile: Any,
    observations: list[Observation],
    baseline: dict[str, Baseline],
    *,
    now: datetime,
    provider: str,
    previous: PreviousPass | None = None,
    statuses: dict[str, str] | None = None,
    withheld: dict[str, str] | None = None,
    out_of_scope: dict[str, str] | None = None,
    unread: Iterable[str] = (),
    withheld_ports: dict[str, str] | None = None,
    unread_providers: Iterable[str] = (),
) -> list[Finding]:
    """The differences between this pass, the previous one and the profile (no I/O).

    *previous* and *statuses* decide whether a host absent from the baseline is
    new (:func:`new_host_withheld`); a host that is not lands in *withheld*
    with the reason and joins the baseline silently.

    A host that is neither declared nor :func:`in_scope` raises nothing on any path: it
    lands in *out_of_scope* (host to IP) and is named as ``shared_ip_names`` in the
    evidence of the owned hosts on the same IP.

    *unread* names the scopes (owned domains, ranges) a failed query left unread: a
    baseline host under one of them is not aged into path 6 ``unseen`` by this pass.

    *unread_providers* names the providers of a merged pass that could not be read at all
    (#4180): a baseline host one of them may have seen (its stored providers name it, or
    name none) is not aged into path 6 ``unseen`` by this pass either.

    A port of a known host that only reads absent or incomplete in the previous pass report
    (a provider just added) is no new port (:func:`new_port_withheld`, #3950): it lands in
    *withheld_ports* and joins the baseline silently.
    """
    surface = getattr(profile, "attack_surface", None)
    stale_days = int(getattr(surface, "stale_after_days", 14) or 14)
    domains = list(getattr(profile, "owned_domains", []) or [])
    ranges = list(getattr(profile, "address_ranges", []) or [])
    declared = _declared(profile)
    first_pass = not baseline
    found: list[Finding] = []
    seen: set[str] = set()
    foreign: dict[str, str] = {}
    for obs in observations:
        name = host_key(obs.host)
        if not name or declared_match(declared, name, obs.ip)[0] is not None:
            continue
        if not in_scope(name, obs.ip, domains, ranges):
            foreign.setdefault(name, obs.ip)
    if out_of_scope is not None:
        out_of_scope.update(foreign)
    names_by_ip: dict[str, list[str]] = {}
    for name, ip in foreign.items():
        if ip:
            names_by_ip.setdefault(ip, []).append(name)
    # #3956: a reading made on an address without SNI is raised once, on the first name behind it.
    owners = endpoint_owners(observations, set(foreign))

    def _evidence(obs: Observation, **extra: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "source": SOURCE,
            "provider": provider,
            "hostnames": [obs.host],
            "ports": [p.key for p in obs.ports],
        }
        if obs.ip:
            data["ips"] = [obs.ip]
        if obs.dns_target:
            data["dns_target"] = obs.dns_target
        if obs.cert_names:
            data["cert_names"] = obs.cert_names[:20]
        if len(obs.providers) > 1:
            data["providers"] = obs.providers
        if obs.ip and names_by_ip.get(obs.ip):
            data["shared_ip_names"] = names_by_ip[obs.ip][:20]
        data.update(extra)
        return data

    for obs in observations:
        host = host_key(obs.host)
        if not host or host in seen:
            continue
        seen.add(host)
        if host in foreign:
            continue
        asset, declared_by = declared_match(declared, host, obs.ip)
        before = baseline.get(host)
        owned = _owned_domain(host, domains)
        # path 6: a name that resolves to nothing, or an owned name pointing outside the owned ranges.
        if not obs.resolves or (not obs.ip and not obs.dns_target and not obs.ports):
            found.append(
                Finding(
                    "stale_asset",
                    host,
                    "the name resolves to nothing",
                    "dangling",
                    _evidence(obs, baseline="resolves", observed="no record"),
                )
            )
            continue
        if owned and ranges and obs.ip and not _in_ranges(obs.ip, ranges):
            found.append(
                Finding(
                    "stale_asset",
                    host,
                    f"a name of {owned} points to {obs.ip}, outside the owned address ranges",
                    f"unowned:{obs.ip}",
                    _evidence(obs, owned_domain=owned, address_ranges=ranges[:20]),
                )
            )
        if asset is not None:
            # path 5: a declared asset that should not answer, or a new port on a declared asset.
            if asset.internet_facing == "no" and obs.ports:
                found.append(
                    Finding(
                        "new_exposure",
                        host,
                        f"{asset.name} is declared not internet-facing and answers",
                        "answers",
                        _evidence(obs, asset=asset.name, declared_by=declared_by, declared_internet_facing="no"),
                    )
                )
            # #3832: a crypto regression on a declared asset that may answer is new exposure (one
            # declared not internet-facing already raised "answers" above).
            if before is not None and asset.internet_facing != "no":
                for port, change in _crypto_changes(obs, before, owners):
                    found.append(
                        _crypto_finding("new_exposure", obs, port, change, _evidence, owners, asset=asset.name)
                    )
            if before is not None:
                for port in new_ports(obs, before, previous, withheld_ports):
                    found.append(
                        Finding(
                            "new_exposure",
                            host,
                            f"{asset.name} answers on {port.key}"
                            + (f" ({port.product})" if port.product else "")
                            + ", not seen by the previous pass",
                            f"port:{port.key}",
                            _evidence(
                                obs,
                                asset=asset.name,
                                declared_by=declared_by,
                                new_port=port.key,
                                previous_ports=list(before.ports),
                                port_reads=list(obs.port_reads.get(port.key) or obs.reads),
                                previous_pass_at=previous.at.isoformat() if previous else None,
                            ),
                        )
                    )
            continue
        # path 7: anything new against the baseline (never on the first pass, which sets it).
        # A host the purge re-armed (#2578) is raised again once, whatever the provider dates.
        rearmed = before is not None and REARM_NEW_HOST in before.signalled
        if rearmed or (before is None and not first_pass):
            why = "" if rearmed else new_host_withheld(obs, previous, statuses or {})
            if why:
                if withheld is not None:
                    withheld[host] = why
            else:
                found.append(
                    Finding(
                        "surface_drift",
                        host,
                        "a host neither declared nor seen by an earlier pass",
                        "new_host",
                        _evidence(
                            obs,
                            baseline="absent",
                            reads=list(obs.reads),
                            previous_pass_at=previous.at.isoformat() if previous else None,
                        ),
                    )
                )
                # #3832: a new host whose source states a classical-only key exchange.
                for port, change in _crypto_changes(obs, None, owners):
                    found.append(_crypto_finding("surface_drift", obs, port, change, _evidence, owners))
        elif before is not None:
            for port, change in _crypto_changes(obs, before, owners):
                found.append(_crypto_finding("surface_drift", obs, port, change, _evidence, owners))
            for port in new_ports(obs, before, previous, withheld_ports):
                found.append(
                    Finding(
                        "surface_drift",
                        host,
                        f"an undeclared host answers on {port.key}, not seen by the previous pass",
                        f"port:{port.key}",
                        _evidence(
                            obs,
                            new_port=port.key,
                            previous_ports=list(before.ports),
                            port_reads=list(obs.port_reads.get(port.key) or obs.reads),
                            previous_pass_at=previous.at.isoformat() if previous else None,
                        ),
                    )
                )

    # path 6: a host an earlier pass saw that no longer appears for N days.
    limit = now - timedelta(days=stale_days)
    unread = list(unread)
    unread_domains = [s for s in unread if "/" not in s]
    unread_ranges = [s for s in unread if "/" in s]
    down = set(unread_providers)
    for host, before in baseline.items():
        if host in seen or before.last_seen_at > limit:
            continue
        if down and (not before.providers or down & set(before.providers)):
            continue  # a provider that may see it was not read by this pass: unseen proves nothing
        if _owned_domain(host, unread_domains) or (
            unread_ranges and (_in_ranges(before.ip, unread_ranges) or _in_ranges(host, unread_ranges))
        ):
            continue  # its scope was not read by this pass: unseen proves nothing
        if declared_match(declared, host, before.ip)[0] is None and not in_scope(host, before.ip, domains, ranges):
            continue
        days = max(stale_days, (now - before.last_seen_at).days)
        found.append(
            Finding(
                "stale_asset",
                host,
                f"unseen for {days} days",
                "unseen",
                {
                    "source": SOURCE,
                    "provider": provider,
                    "hostnames": [host],
                    "last_seen_at": before.last_seen_at.isoformat(),
                    "stale_after_days": stale_days,
                },
            )
        )
    held = {host: set(before.signalled) for host, before in baseline.items()}
    return [f for f in found if f.dedupe_key not in held.get(f.host, set())]


def endpoint_owners(observations: Iterable[Observation], skip: Iterable[str] = ()) -> dict[str, list[str]]:
    """The names behind each endpoint read without SNI (#3956): ``<ip>:<port>`` to its hostnames,
    sorted, so the first one carries the endpoint's crypto signals (no I/O)."""
    out: dict[str, set[str]] = {}
    skipped = set(skip)
    for obs in observations:
        host = host_key(obs.host)
        if not host or host in skipped:
            continue
        for port in obs.ports:
            if port.tls is not None and crypto.ip_level(port.tls):
                out.setdefault(crypto.endpoint_key(host, port.key, port.tls), set()).add(host)
    return {key: sorted(names) for key, names in out.items()}


def _crypto_changes(
    obs: Observation, before: Baseline | None, owners: dict[str, list[str]] | None = None
) -> list[tuple[Port, crypto.CryptoChange]]:
    """The crypto changes of each TLS port of *obs* (#3832, no I/O).

    Against *before*: a port whose previous posture is known raises its regressions; a port
    seen with a posture for the first time joins the baseline silently. Without *before* (a new
    host the caller raises): a classical-only key exchange the source states. A posture read on
    the address without SNI (#3956) is raised only by the first name of *owners* behind it.
    """
    out: list[tuple[Port, crypto.CryptoChange]] = []
    host = host_key(obs.host)
    for port in obs.ports:
        if port.tls is None:
            continue
        if owners and crypto.ip_level(port.tls):
            names = owners.get(crypto.endpoint_key(host, port.key, port.tls)) or [host]
            if names[0] != host:
                continue
        if before is None:
            change = crypto.new_host_change(port.tls)
            if change is not None:
                out.append((port, change))
            continue
        earlier = before.tls.get(port.key)
        if earlier is not None:
            out.extend((port, change) for change in crypto.regressions(earlier, port.tls))
    return out


def _crypto_finding(
    path: str,
    obs: Observation,
    port: Port,
    change: crypto.CryptoChange,
    evidence: Any,
    owners: dict[str, list[str]] | None = None,
    **extra: Any,
) -> Finding:
    """The finding of one crypto change of one port (#3832). Its evidence carries the posture the
    provider states, never a claim the source did not make; a quantum-vulnerable change carries
    ``quantum_vulnerable`` so the case loop files it under the cryptography migration (#3824).
    A posture read on the address without SNI names its endpoint and the names behind it (#3956)."""
    tls = port.tls.as_dict() if port.tls is not None else {}
    if port.tls is not None and crypto.ip_level(port.tls):
        key = crypto.endpoint_key(host_key(obs.host), port.key, port.tls)
        names = (owners or {}).get(key) or [host_key(obs.host)]
        extra = {**extra, "endpoint": key, "endpoint_names": names[:20], "endpoint_names_total": len(names)}
    data = evidence(obs, port=port.key, tls=tls, crypto_change=change.change, passive=True, **extra)
    if change.quantum_vulnerable:
        data["quantum_vulnerable"] = True
    return Finding(
        path, host_key(obs.host), f"{port.key}: {change.reason}", crypto.detail(port.key, change.change), data
    )


# ── the per-pass cap (#3950) ─────────────────────────────────────────────

#: The paths a pass caps: drift and new exposure (stale assets and readiness groups are never capped).
PASS_CAP_PATHS: tuple[str, ...] = ("surface_drift", "new_exposure")
#: Most drift and new-exposure signals one pass sends to the gate when ``CTEM_SURFACE_PASS_SIGNAL_CAP``
#: is not set; the rest are recorded held for review (0 or less: no cap).
PASS_SIGNAL_CAP_DEFAULT = 100
#: The reason code of a signal the cap held: on the watchlist, no gate run, no case opened.
CAP_HELD_REASON_CODE = "pass_cap_held"


def pass_signal_cap() -> int:
    """``CTEM_SURFACE_PASS_SIGNAL_CAP`` (0 or less: no cap), else :data:`PASS_SIGNAL_CAP_DEFAULT`."""
    import os

    try:
        return int(os.environ.get("CTEM_SURFACE_PASS_SIGNAL_CAP") or PASS_SIGNAL_CAP_DEFAULT)
    except ValueError:
        return PASS_SIGNAL_CAP_DEFAULT


def _cap_rank(finding: Finding) -> int:
    """Which capped findings go to the gate first: a declared asset's new exposure, then a new
    host, then a port or crypto change of an undeclared host."""
    if finding.trigger_path == "new_exposure":
        return 0
    return 1 if finding.detail == "new_host" else 2


def cap_findings(findings: list[Finding], cap: int) -> tuple[list[Finding], list[Finding]]:
    """The findings a pass sends to the gate and the ones it holds for review (no I/O, #3950).

    Past *cap* drift and new-exposure findings, the rest are held: a burst (a provider added, a
    scope read for the first time) never opens one case each. The paths outside
    :data:`PASS_CAP_PATHS` are never held. A *cap* of 0 or less holds nothing.
    """
    capped = [f for f in findings if f.trigger_path in PASS_CAP_PATHS]
    if cap <= 0 or len(capped) <= cap:
        return findings, []
    ranked = sorted(capped, key=_cap_rank)
    held_keys = {f.dedupe_key for f in ranked[cap:]}
    return [f for f in findings if f.dedupe_key not in held_keys], [f for f in findings if f.dedupe_key in held_keys]


async def release_pass_held(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Send the signals the per-pass cap held to the gate (#3950); the caller commits.

    Each held signal goes back to ``new``, dated one grace back, so the scheduled drain decides
    it at its next tick; a confirmed one opens its case through the paced opener
    (``CTEM_CASE_OPEN_PER_MINUTE``), and a P1 case near its SLA keeps its own card. *dry_run*
    answers the count by path and writes nothing. A rollback discards held signals instead.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_scope_gate_store import UNDECIDED_GRACE

    at = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.state == "watchlist",
                    CtemSignal.decision["reason_code"].as_string() == CAP_HELD_REASON_CODE,
                )
                .limit(ROLLBACK_BATCH)
            )
        )
        .scalars()
        .all()
    )
    if not dry_run:
        for row in rows:
            row.state = "new"
            row.decision = {"released": {"from": CAP_HELD_REASON_CODE, "at": at.isoformat()}}
            row.updated_at = at - UNDECIDED_GRACE - timedelta(seconds=1)
            row.gate_attempted_at = row.updated_at  # #4972: the recheck clock, past the grace too
        await db.flush()
    return {
        "dry_run": dry_run,
        "signals": len(rows),
        "signals_by_path": dict(Counter(r.trigger_path for r in rows).most_common()),
        "truncated": len(rows) >= ROLLBACK_BATCH,
    }


# ── the pass ────────────────────────────────────────────────────────────


def _still_holding(signalled: list[str], obs: Observation) -> list[str]:
    """The signal keys of a host that still describe it: a closed port, a name that resolves
    again or a host seen again may raise its signal again the next time it happens."""
    open_ports = {f"port:{p.key}" for p in obs.ports}
    postures = _postures(obs.ports)
    marker = f":{SOURCE}:{host_key(obs.host)}:"
    kept: list[str] = []
    for key in signalled:
        if key.startswith(REARM_PREFIX):  # consumed by the pass that saw the host again (#2578, #2634)
            continue
        detail = key.split(marker, 1)[1] if marker in key else ""
        if detail.startswith("port:") and detail not in open_ports:
            continue
        # #3832: a crypto change that no longer describes the port (fixed, or the port closed) may be raised again.
        if detail.startswith(crypto.DETAIL_PREFIX) and not crypto.detail_holds(detail, postures):
            continue
        if detail == "unseen":
            continue
        if detail == "dangling" and obs.resolves and (obs.ip or obs.dns_target or obs.ports):
            continue
        if detail.startswith("unowned:") and detail != f"unowned:{obs.ip}":
            continue
        kept.append(key)
    return kept


async def _baseline(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, CtemSurfaceObservation]:
    rows = (
        (
            await db.execute(
                select(CtemSurfaceObservation).where(CtemSurfaceObservation.organization_id == organization_id)
            )
        )
        .scalars()
        .all()
    )
    return {row.host: row for row in rows}


def _as_baseline(row: CtemSurfaceObservation) -> Baseline:
    ports = tuple(f"{p.get('port')}/{p.get('transport') or 'tcp'}" for p in (row.ports or []) if isinstance(p, dict))
    seen = row.last_seen_at if row.last_seen_at.tzinfo else row.last_seen_at.replace(tzinfo=UTC)
    tls: dict[str, TlsPosture] = {}
    for p in row.ports or []:
        posture = TlsPosture.from_dict(p.get("tls")) if isinstance(p, dict) else None
        if posture is not None:
            tls[f"{p.get('port')}/{p.get('transport') or 'tcp'}"] = posture
    return Baseline(
        host=row.host,
        ports=ports,
        last_seen_at=seen,
        signalled=tuple(row.signalled or []),
        ip=row.ip or "",
        dns_target=row.dns_target or "",
        tls=tls,
        providers=tuple(p for p in (row.source_provider or "").split("+") if p),
    )


async def _previous_pass(db: AsyncSession, organization_id: uuid.UUID) -> PreviousPass | None:
    """The latest committed pass of the organization, or ``None`` before the first recorded one."""
    row = (
        await db.execute(
            select(CtemSurfacePass)
            .where(CtemSurfacePass.organization_id == organization_id)
            .order_by(CtemSurfacePass.at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    at = row.at if row.at.tzinfo else row.at.replace(tzinfo=UTC)
    return PreviousPass(at=at, statuses={str(k): str(v) for k, v in (row.statuses or {}).items()})


def signal_source(saw: Iterable[str], provider: str) -> tuple[str, dict[str, Any]]:
    """The source of a pass signal and its source-key evidence (#4016). Pure.

    The signal names the providers that saw its host, never the pass's joined key: ``censys`` when
    only Censys's read saw it, ``shodan+censys`` only when both did (read as a list, #4013). The
    signal sources view counts it under each provider's own ``<provider>:pass`` key (#2436, #2543)."""
    from app.services import ctem_signals

    named = list(dict.fromkeys(p for p in saw if p)) or pass_providers(provider)
    if not named:
        return provider, {ctem_signals.SOURCE_KEY_EVIDENCE: f"{provider}:pass"}
    keys: dict[str, Any] = {ctem_signals.SOURCE_KEY_EVIDENCE: f"{named[0]}:pass"}
    if len(named) > 1:
        keys[ctem_signals.SOURCES_EVIDENCE] = [f"{p}:pass" for p in named]
    return "+".join(named)[:40], keys


def _kept_for_path(excluded: dict[str, set[tuple[str, ...]]], path: str, providers: Iterable[str]) -> bool:
    """Whether a finding seen by *providers* is recorded on *path*: at least one of them is not excluded
    from it (#1445). A host no provider of the pass is named for keeps the old behaviour."""
    off = excluded.get(path, set())
    named = [p for p in providers if p]
    return not named or any((p, "pass") not in off for p in named)


async def run_pass(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    profile: Any,
    reader: SurfaceReader,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One pass: observe, diff, record the signals, store the new baseline and the pass summary.
    The caller commits.

    Answers the counts and the case events to raise after the commit
    (``ctem_case_loop.publish_pending``) under ``pending``.
    """
    at = now or datetime.now(UTC)
    domains = list(getattr(profile, "owned_domains", []) or [])
    ranges = list(getattr(profile, "address_ranges", []) or [])
    observations = await reader.observe(domains, ranges)
    coverage = reader_coverage(reader)
    statuses = read_statuses(coverage)
    unread = unread_scopes(coverage)
    down = failed_providers(coverage)
    previous = await _previous_pass(db, organization_id)
    rows = await _baseline(db, organization_id)
    withheld: dict[str, str] = {}
    withheld_ports: dict[str, str] = {}
    out_of_scope: dict[str, str] = {}
    findings = diff(
        profile,
        observations,
        {h: _as_baseline(r) for h, r in rows.items()},
        now=at,
        provider=reader.provider,
        previous=previous,
        statuses=statuses,
        withheld=withheld,
        out_of_scope=out_of_scope,
        unread=unread,
        withheld_ports=withheld_ports,
        unread_providers=down,
    )

    for obs in observations:
        host = host_key(obs.host)
        if not host or host in out_of_scope:
            continue
        row = rows.get(host)
        ports = [p.as_row() for p in obs.ports]
        if row is None:
            row = CtemSurfaceObservation(organization_id=organization_id, host=host, first_seen_at=at, signalled=[])
            db.add(row)
            rows[host] = row
        row.ip = obs.ip[:64]
        row.ports = ports
        row.cert_names = obs.cert_names[:50]
        row.dns_target = obs.dns_target[:300]
        # #4180: the providers that saw this host, not the merged reader's joined name, so path 6
        # stays quiet only on the hosts a provider that could not be read may still see.
        row.source_provider = _host_providers(obs, reader.provider)
        row.last_seen_at = at
        row.signalled = _still_holding(row.signalled or [], obs)
    await db.flush()

    from app.services.ctem_signal_sources import excluded_for

    excluded = await excluded_for(db, organization_id, profile)
    seen_by = {host_key(obs.host): list(obs.providers or [reader.provider]) for obs in observations}
    counts: dict[str, Any] = {"observed": len(observations), "recorded": 0}
    # #3950: past the per-pass cap, drift and new-exposure findings are recorded held for review.
    cap = pass_signal_cap()
    gated, capped = cap_findings(findings, cap)
    pending = await _record_findings(
        db,
        organization_id=organization_id,
        findings=gated,
        rows=rows,
        provider=reader.provider,
        at=at,
        excluded=excluded,
        seen_by=seen_by,
        counts=counts,
    )
    if capped:
        await _record_findings(
            db,
            organization_id=organization_id,
            findings=capped,
            rows=rows,
            provider=reader.provider,
            at=at,
            excluded=excluded,
            seen_by=seen_by,
            counts=counts,
            hold=True,
        )
        counts["pass_cap"] = cap
        counts["pass_cap_held_hosts"] = sorted({f.host for f in capped})[:HOST_LIST_CAP]
    counts["new_host_withheld"] = len(withheld)
    if withheld:
        # #2969: why path 7 stayed quiet, per reason (read_truncated, no_previous_pass, ...).
        counts["new_host_withheld_by_reason"] = dict(Counter(withheld.values()).most_common())
    counts["out_of_scope"] = len(out_of_scope)
    # #3950: ports of known hosts first reported by a read the previous pass did not complete
    # (a provider added to the policy) join the baseline silently, counted here.
    counts["new_port_withheld"] = len(withheld_ports)
    if withheld_ports:
        counts["new_port_withheld_by_reason"] = dict(Counter(withheld_ports.values()).most_common())
    # #3832: the crypto inventory of the pass (counts, never signals), for the post-quantum readiness work.
    # #3956: counted per observed endpoint (address and port without SNI), never once per name behind it.
    by_host: dict[str, list[TlsPosture]] = {}
    endpoints: dict[str, TlsPosture] = {}
    endpoint_names: dict[str, list[str]] = {}
    for obs in observations:
        host = host_key(obs.host)
        if not host or host in out_of_scope:
            continue
        by_host[host] = list(_postures(obs.ports).values())
        for port in obs.ports:
            if port.tls is None:
                continue
            key = crypto.endpoint_key(host, port.key, port.tls)
            known = endpoints.get(key)
            endpoints[key] = port.tls if known is None else known.merged(port.tls)
            endpoint_names.setdefault(key, []).append(host)
    if endpoints:
        inventory = crypto.inventory(list(endpoints.values()), by_host)
        hosts = inventory.pop("classical_only_hosts")
        counts["crypto"] = {
            **inventory,
            "hostname_services": sum(len(p) for p in by_host.values()),
            "classical_only_hosts": hosts[:HOST_LIST_CAP],
            "endpoints": crypto.endpoint_rows(endpoints, endpoint_names, ENDPOINT_LIST_CAP),
        }
    # #3939: one post-quantum readiness finding per asset group, from the first crypto reading on.
    readiness = await _readiness_findings(
        db, organization_id, profile, observations, out_of_scope, provider=reader.provider
    )
    if readiness["groups"]:
        counts["pqc_readiness"] = readiness["counts"]
        extra = await _record_findings(
            db,
            organization_id=organization_id,
            findings=readiness["findings"],
            rows={},
            provider=reader.provider,
            at=at,
            excluded=excluded,
            seen_by={},
            counts=counts,
        )
        pending.items.extend(extra.items)
        pending.verticals |= extra.verticals
        pending.frames.extend(extra.frames)
        counts["pqc_readiness"]["closed"] = await _close_ready_groups(
            db, organization_id, readiness["ready"], events=pending, now=at
        )
    if unread:
        counts["unread_scopes"] = len(unread)
    if down:
        # #4180: the providers this pass could not read, with their error; retried at the next pass.
        counts["failed_providers"] = {p: e[:300] for p, e in down.items()}
    # #3079: every withheld host is named with its reason, and every undeclared in-scope baseline
    # host no drift holds is listed (baseline_unraised): the re-raise brings those back, a quiet
    # pass never hides them.
    if withheld:
        counts["new_host_withheld_hosts"] = dict(sorted(withheld.items())[:HOST_LIST_CAP])
    unraised = sorted(
        f.host
        for f in _unraised_baseline(
            rows,
            profile,
            at=at,
            domains=domains,
            ranges=ranges,
            found={f.host for f in findings},
            skip=set(withheld),
        )
    )
    counts["baseline_unraised"] = len(unraised)
    if unraised:
        counts["baseline_unraised_hosts"] = unraised[:HOST_LIST_CAP]
    db.add(
        CtemSurfacePass(
            organization_id=organization_id,
            at=at,
            provider=reader.provider[:40],
            observed=len(observations),
            coverage=[c.as_dict() for c in coverage][:200],
            statuses=statuses,
            counts=counts,
            previous_at=previous.at if previous else None,
        )
    )
    await db.flush()
    return {"counts": counts, "pending": pending, "statuses": statuses}


async def _record_findings(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    findings: list[Finding],
    rows: dict[str, CtemSurfaceObservation],
    provider: str,
    at: datetime,
    excluded: dict[str, set[tuple[str, ...]]],
    seen_by: dict[str, list[str]],
    counts: dict[str, Any],
    hold: bool = False,
) -> Any:
    """Record each finding as an outside-lens signal and hold its key on the host row; the case
    events to publish after the commit. *counts* gains ``recorded``, ``excluded`` and one count per path.

    *hold* (#3950, the per-pass cap): a new signal is put on the watchlist with the reason code
    :data:`CAP_HELD_REASON_CODE`, no gate run and no case opened, counted under ``pass_cap_held`` and
    ``pass_cap_held_by_path``; :func:`release_pass_held` sends them to the gate."""
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals

    pending = ctem_case_loop.PendingEvents()
    counts.setdefault("recorded", 0)
    for finding in findings:
        # The providers an administrator took off a path (#1445): a finding only they saw records nothing there.
        saw = seen_by.get(finding.host) or pass_providers(provider)
        if not _kept_for_path(excluded, finding.trigger_path, saw):
            counts["excluded"] = counts.get("excluded", 0) + 1
            continue
        source, source_keys = signal_source(saw, provider)
        signal, created = await ctem_signals.record_signal(
            db,
            organization_id=organization_id,
            signal=ctem_signals.SignalInput(
                trigger_path=finding.trigger_path,
                source_provider=source,
                subject_kind="asset",
                subject_ref=finding.host,
                lens="outside",
                subject_label=f"{finding.host}: {finding.reason}",
                observed_at=at,
                # #2436: the pass that recorded it, counted apart on the signal sources view.
                evidence={
                    **finding.evidence,
                    "reason": finding.reason,
                    **source_keys,
                },
                dedupe_key=finding.dedupe_key,
                # #6855: a finding that stops holding and comes back may be seen by another provider then.
                joins_sources=True,
            ),
            recorded_via="listener",
            recorded_by=ctem_signals.SYSTEM_ACTOR,
            now=at,
        )
        if hold:
            if created:
                signal.state = "watchlist"
                signal.decision = {
                    "outcome": "watchlist",
                    "state": "watchlist",
                    "reason": "held by the per-pass cap of the attack surface pass, for review",
                    "reason_code": CAP_HELD_REASON_CODE,
                    "decided_at": at.isoformat(),
                }
                counts["pass_cap_held"] = counts.get("pass_cap_held", 0) + 1
                by_path = counts.setdefault("pass_cap_held_by_path", {})
                by_path[finding.trigger_path] = by_path.get(finding.trigger_path, 0) + 1
            events = None
        else:
            events = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
        if events:
            pending.items.extend(events.items)
            pending.verticals |= events.verticals
            pending.frames.extend(events.frames)
        row = rows.get(finding.host)
        if row is not None:
            row.signalled = list(dict.fromkeys([*(row.signalled or []), finding.dedupe_key]))
        counts["recorded"] += 1
        counts[finding.trigger_path] = counts.get(finding.trigger_path, 0) + 1
    return pending


# ── post-quantum readiness (#3939) ──────────────────────────────────────────

#: Measured ``tls-pqc`` verdicts read per pass (the latest first).
MEASURED_READ_CAP = 2000


async def _measured_verdicts(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, str]:
    """Endpoint key to the key exchange class an OpenAEV ``tls-pqc`` result measured (latest wins)."""
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_pqc_readiness as readiness

    rows = (
        await db.execute(
            select(CtemSignal.evidence)
            .where(
                CtemSignal.organization_id == organization_id,
                cast(CtemSignal.evidence, Text).contains(f'"{readiness.MEASURED_EVIDENCE}"'),
            )
            .order_by(CtemSignal.last_seen_at.asc())
            .limit(MEASURED_READ_CAP)
        )
    ).scalars()
    out: dict[str, str] = {}
    for evidence in rows:
        found = readiness.measured_of(evidence)
        if found is not None:
            out[found[0]] = found[1]
    return out


async def _stored_components(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[Any]]:
    """The stored cryptographic inventories by host key (#3976); none when they cannot be read."""
    from app.services import ctem_crypto_store

    try:
        return await ctem_crypto_store.load_components(db, organization_id)
    except Exception:  # an unreadable inventory leaves the readiness as the TLS reading states it
        logger.warning("CTEM crypto inventories unread", exc_info=True)
        return {}


async def _readiness_findings(
    db: AsyncSession,
    organization_id: uuid.UUID,
    profile: Any,
    observations: list[Observation],
    out_of_scope: dict[str, str],
    *,
    provider: str,
) -> dict[str, Any]:
    """The readiness findings of a pass (one per group with debt) and the groups with none."""
    from app.services import ctem_pqc_readiness as readiness

    domains = list(getattr(profile, "owned_domains", []) or [])
    declared = _declared(profile)
    postures: dict[str, dict[str, TlsPosture]] = {}
    groups: dict[str, str] = {}
    # #3956: an endpoint read on the address without SNI counts once per group, never per name.
    counted: set[tuple[str, str]] = set()
    for obs in sorted(observations, key=lambda o: host_key(o.host)):
        host = host_key(obs.host)
        found = _postures(obs.ports) if host and host not in out_of_scope else {}
        if not found:
            continue
        group = readiness.group_of(host, declared_match(declared, host, obs.ip)[0], domains)
        kept: dict[str, TlsPosture] = {}
        for port_key, posture in found.items():
            if crypto.ip_level(posture):
                endpoint = (group, crypto.endpoint_key(host, port_key, posture))
                if endpoint in counted:
                    continue
                counted.add(endpoint)
            kept[port_key] = posture
        if not kept:
            continue
        postures[host] = kept
        groups[host] = group
    # #3976: the cryptographic components the inventories stored join their asset's group.
    components = await _stored_components(db, organization_id)
    for host in components:
        if host in out_of_scope:
            continue
        groups.setdefault(host, readiness.group_of(host, declared_match(declared, host)[0], domains))
    components = {h: c for h, c in components.items() if h not in out_of_scope}
    rolled = readiness.rollup(
        postures, groups, await _measured_verdicts(db, organization_id) if postures else {}, components
    )
    candidates: list[Finding] = []
    ready: list[str] = []
    for name, group in sorted(rolled.items()):
        if group.severity is None:
            # Closed only when every endpoint reads hybrid: an unknown key exchange proves nothing.
            if group.endpoints and all(not e.issues for e in group.endpoints):
                ready.append(name)
            continue
        evidence = {"source": SOURCE, "provider": provider, "passive": True, **group.evidence()}
        candidates.append(Finding("new_exposure", name, group.title(), readiness.DETAIL, evidence))
    stored = await _stored_fingerprints(db, organization_id, [f.dedupe_key for f in candidates])
    # The same debt set as the stored signal records nothing: a second pass changes nothing.
    findings = [f for f in candidates if stored.get(f.dedupe_key) != f.evidence["pqc_readiness"]["fingerprint"]]
    counts = {
        "groups": len(rolled),
        "with_debt": len(candidates),
        "unchanged": len(candidates) - len(findings),
        "ready": len(ready),
        "endpoints": sum(len(g.endpoints) for g in rolled.values()),
    }
    return {"groups": rolled, "findings": findings, "ready": ready, "counts": counts}


async def _stored_fingerprints(db: AsyncSession, organization_id: uuid.UUID, keys: list[str]) -> dict[str, str]:
    """The debt fingerprint each stored readiness signal carries, by dedupe key."""
    if not keys:
        return {}
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_signals

    rows = await db.execute(
        select(CtemSignal.dedupe_key, CtemSignal.evidence).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == ctem_signals.SYSTEM_ACTOR,
            CtemSignal.dedupe_key.in_(keys),
        )
    )
    out: dict[str, str] = {}
    for key, evidence in rows:
        data = evidence.get("pqc_readiness") if isinstance(evidence, dict) else None
        if isinstance(data, dict) and data.get("fingerprint"):
            out[key] = str(data["fingerprint"])
    return out


async def _close_ready_groups(
    db: AsyncSession, organization_id: uuid.UUID, ready: list[str], *, events: Any, now: datetime
) -> int:
    """A group whose every endpoint now reads hybrid closes its open readiness case on a passing retest."""
    if not ready:
        return 0
    from app.services import ctem_case_loop
    from app.services import ctem_pqc_readiness as readiness

    closed = 0
    for name in ready:
        case = await ctem_case_loop._open_case_for_key(db, organization_id, "cyber", readiness.case_key(name))
        if case is None:
            continue
        await ctem_case_loop.record_validation(
            db,
            case,
            provider=SOURCE,
            kind=ctem_case_loop.RESCAN_KIND,
            ref=f"pqc_readiness:{readiness.case_key(name)}@{now.isoformat()}",
            result="passed",
            conclusive=True,
            note=f"every TLS endpoint of {name} reads a post-quantum hybrid key exchange",
            events=events,
            now=now,
        )
        closed += 1
    return closed


# ── the purge re-raise (#2634) ──────────────────────────────────────────────

#: The prefix of a re-arm mark: ``rearm:`` and the key of the signal the purge deleted
#: (``REARM_NEW_HOST`` is the older, host-level form of the new-host mark).
REARM_PREFIX = "rearm:"
#: The paths whose held keys the purge re-arms and a resync may re-raise from the baseline.
REARMED_PATHS: tuple[str, ...] = ("surface_drift", "new_exposure")
#: The ``origin`` evidence of a finding raised again from the baseline (#2815): machine provenance
#: for the audit, never a word of the subject.
REARM_ORIGIN = "baseline_reraise"


def rearm_mark(dedupe_key: str) -> str:
    """The mark the purge leaves for one deleted pass signal (#2634)."""
    return f"{REARM_PREFIX}{dedupe_key}"[:240]


def held_findings(row: Baseline, declared: dict[str, Any]) -> list[Finding]:
    """The findings the last committed pass held on *row* and the purge re-armed (no I/O, #2634).

    A new-host mark raises the drift again unless the host is declared now; a port mark raises
    its path's port finding again (a declared host's port is ``new_exposure``, an undeclared
    host's ``surface_drift``). Keys of other paths are recomputed by every pass, never re-raised here.

    #2815: each reason is worded exactly as a normal pass words the same finding; where it came
    from is machine evidence only (``origin`` and ``baseline_pass_at``, never drawn on screen).
    """
    asset, declared_by = declared_match(declared, row.host, row.ip)
    base: dict[str, Any] = {
        "source": SOURCE,
        "hostnames": [row.host],
        "ports": list(row.ports),
        "origin": REARM_ORIGIN,
        "baseline_pass_at": row.last_seen_at.isoformat(),
    }
    if row.ip:
        base["ips"] = [row.ip]
    out: list[Finding] = []
    marker = f":{SOURCE}:{row.host}:"
    for mark in row.signalled:
        if not mark.startswith(REARM_PREFIX):
            continue
        key = mark.removeprefix(REARM_PREFIX)
        if mark == REARM_NEW_HOST or (key.startswith("surface_drift:") and key.endswith(":new_host")):
            if asset is None:
                out.append(
                    Finding(
                        "surface_drift",
                        row.host,
                        REARM_NEW_HOST_REASON,
                        "new_host",
                        {**base, "baseline": "absent"},
                    )
                )
            continue
        path = key.split(":", 1)[0]
        detail = key.split(marker, 1)[1] if marker in key else ""
        if path not in REARMED_PATHS or not detail.startswith("port:"):
            continue
        port = detail.removeprefix("port:")
        if asset is not None and path == "new_exposure":
            reason = f"{asset.name} answers on {port}, not seen by the previous pass"
            evidence = {**base, "asset": asset.name, "declared_by": declared_by, "new_port": port}
            out.append(Finding(path, row.host, reason, detail, evidence))
        elif asset is None and path == "surface_drift":
            reason = f"an undeclared host answers on {port}, not seen by the previous pass"
            out.append(Finding(path, row.host, reason, detail, {**base, "new_port": port}))
    return list({f.dedupe_key: f for f in out}.values())


async def reraise_held(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Raise again, from the stored baseline, what the last committed pass held when a purge
    deleted it (#2634); the caller commits. Run by the purge resync after its own pass, for the
    marks that pass left (it did not complete: a provider read failed, no credential; or it did
    not see the host this time): the outside paths are not left empty while the undeclared hosts
    the last pass saw still exist. Each re-raised key replaces its mark, so the next pass that
    sees the host dedupes on it. ``None`` when the pass is off.
    """
    from app.services.ctem_signal_sources import excluded_for
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    _row, profile = await org_context.current_profile(db, primary.id)
    if not profile.attack_surface.enabled:
        return None
    at = now or datetime.now(UTC)
    rows = await _baseline(db, primary.id)
    declared = _declared(profile)
    # #2969: every undeclared, in-scope host the latest pass saw comes back too, not only the held keys.
    from_baseline = await baseline_findings(db, primary.id, profile, rows=rows)
    findings: list[Finding] = list(from_baseline)
    for row in rows.values():
        marks = [k for k in row.signalled or [] if k.startswith(REARM_PREFIX)]
        if not marks:
            continue
        found = held_findings(_as_baseline(row), declared)
        findings.extend(found)
        restored = {f.detail.removeprefix("port:") for f in found if f.detail.startswith("port:")}
        known = {f"{p.get('port')}/{p.get('transport') or 'tcp'}" for p in row.ports or [] if isinstance(p, dict)}
        extra = []
        for key in sorted(restored - known):
            number, _, transport = key.partition("/")
            extra.append(
                {"port": int(number) if number.isdigit() else number, "transport": transport or "tcp", "product": ""}
            )
        if extra:
            row.ports = [*(row.ports or []), *extra]
        row.signalled = [k for k in row.signalled or [] if not k.startswith(REARM_PREFIX)]
    findings = list({f.dedupe_key: f for f in findings}.values())
    counts: dict[str, Any] = {"recorded": 0, "held": len(findings), "baseline": len(from_baseline)}
    pending = await _record_findings(
        db,
        organization_id=primary.id,
        findings=findings,
        rows=rows,
        provider=_baseline_provider(rows),
        at=at,
        excluded=await excluded_for(db, primary.id, profile),
        seen_by={},
        counts=counts,
    )
    await db.flush()
    return {"counts": counts, "pending": pending}


def _baseline_provider(rows: dict[str, CtemSurfaceObservation]) -> str:
    """The providers the stored rows name, joined (rows store each host's own providers since #4180)."""
    named = dict.fromkeys(p for r in rows.values() for p in pass_providers(r.source_provider or ""))
    return "+".join(named)[:40] or "attack_surface"


def _host_providers(obs: Observation, provider: str) -> str:
    """The ``source_provider`` stored for one host (#4180): the providers that returned it, else the
    pass's own label. Pure."""
    named = list(dict.fromkeys(p for p in obs.providers or [] if p)) or pass_providers(provider)
    return "+".join(named)[:40] or provider[:40]


def baseline_drift(row: Baseline, declared: dict[str, Any], domains: list[str], ranges: list[str]) -> Finding | None:
    """The path 7 drift of one baseline host that holds no new-host key (no I/O, #2969).

    A host joins the baseline silently when its new-host signal is withheld (no previous pass,
    a partial read, a provider date) or when a purge deleted its signal before re-arm marks
    existed: ``diff`` then treats it as known forever. Raised again only when it is in scope,
    undeclared, resolves (a dangling name is path 6) and holds neither its key nor a mark; the
    reason is worded as a normal pass words it (#2815), its origin is machine evidence only.
    A host that holds any drift key or mark already is on path 7 and is left as it is.
    """
    # A host already on path 7 (a held drift key, a new-host mark, a port mark of a drift the
    # purge deleted) is left to the pass and to ``held_findings``: one drift per host, never two.
    if REARM_NEW_HOST in row.signalled or any(
        k.removeprefix(REARM_PREFIX).startswith("surface_drift:") for k in row.signalled
    ):
        return None
    if not (row.ip or row.dns_target or row.ports):
        return None
    if not in_scope(row.host, row.ip, domains, ranges) or declared_match(declared, row.host, row.ip)[0] is not None:
        return None
    evidence: dict[str, Any] = {
        "source": SOURCE,
        "hostnames": [row.host],
        "ports": list(row.ports),
        "baseline": "absent",
        "origin": REARM_ORIGIN,
        "baseline_pass_at": row.last_seen_at.isoformat(),
    }
    if row.ip:
        evidence["ips"] = [row.ip]
    if row.dns_target:
        evidence["dns_target"] = row.dns_target
    return Finding("surface_drift", row.host, REARM_NEW_HOST_REASON, "new_host", evidence)


#: Hosts a pass record names per list (#3079): the counts stay whole, the names are capped.
HOST_LIST_CAP = 200
#: Endpoint postures listed on a pass outcome (#3956), so ``counts.crypto`` can be traced.
ENDPOINT_LIST_CAP = 100


def _unraised_baseline(
    rows: dict[str, CtemSurfaceObservation],
    profile: Any,
    *,
    at: datetime,
    domains: list[str],
    ranges: list[str],
    found: set[str],
    skip: set[str] | None = None,
) -> list[Finding]:
    """The baseline hosts this pass saw that hold no drift although undeclared and in scope (#3079).

    What :func:`reraise_baseline` would raise now: a host absorbed into the baseline silently
    (withheld by an earlier pass, or its signal purged). Hosts raised by this pass (*found*) and
    *skip* are left out. No I/O.
    """
    declared = _declared(profile)
    out: list[Finding] = []
    for host, row in rows.items():
        if host in found or (skip and host in skip):
            continue
        base = _as_baseline(row)
        if base.last_seen_at < at:
            continue
        drift = baseline_drift(base, declared, domains, ranges)
        if drift is not None:
            out.append(drift)
    return out


async def baseline_findings(
    db: AsyncSession,
    organization_id: uuid.UUID,
    profile: Any,
    *,
    rows: dict[str, CtemSurfaceObservation] | None = None,
) -> list[Finding]:
    """The drifts of the baseline hosts the latest committed pass saw (:func:`baseline_drift`).
    Empty before the first committed pass. Pure reads."""
    latest = await _previous_pass(db, organization_id)
    if latest is None:
        return []
    rows = rows if rows is not None else await _baseline(db, organization_id)
    declared = _declared(profile)
    domains = list(getattr(profile, "owned_domains", []) or [])
    ranges = list(getattr(profile, "address_ranges", []) or [])
    out: list[Finding] = []
    for row in rows.values():
        base = _as_baseline(row)
        if base.last_seen_at < latest.at:
            continue  # not seen by the latest pass: path 6 ages it, it is not raised as present
        found = baseline_drift(base, declared, domains, ranges)
        if found is not None:
            out.append(found)
    return out


def excluded_by(host: str, patterns: Iterable[str]) -> str:
    """The first pattern of *patterns* (shell wildcards, whole lower-case name) *host* matches, or ``""`` (#3097)."""
    from fnmatch import fnmatchcase

    name = str(host or "").strip().lower().rstrip(".")
    for pattern in patterns:
        wanted = str(pattern or "").strip().lower()
        if wanted and fnmatchcase(name, wanted):
            return wanted
    return ""


async def _first_pass_at(db: AsyncSession, organization_id: uuid.UUID) -> datetime | None:
    """When the first committed pass ran: the hosts it saw seeded the baseline (#3097)."""
    at = await db.scalar(select(func.min(CtemSurfacePass.at)).where(CtemSurfacePass.organization_id == organization_id))
    if at is None:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _withheld_reasons(passes: Iterable[CtemSurfacePass]) -> dict[str, str]:
    """The reason each host was withheld by a pass, the newest pass first (#3079 names them)."""
    out: dict[str, str] = {}
    for row in passes:
        named: Any = (row.counts or {}).get("new_host_withheld_hosts") or {}
        if isinstance(named, dict):
            for host, why in named.items():
                out.setdefault(str(host), str(why))
    return out


#: Hosts one re-raise answer names per page (#3097); ``offset`` reads the next page.
RERAISE_PAGE = 200


async def reraise_baseline(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Raise the baseline delta as drifts, dated now (#2969, scoped by #3097). The caller commits
    and publishes ``pending``; *dry_run* answers the decision of every candidate and writes nothing.

    A candidate is an undeclared, in-scope baseline host the latest pass saw that holds no drift
    key (:func:`baseline_findings`). It is raised only when it joined the baseline after the first
    committed pass (withheld by a later pass, or absorbed): a host the first pass seeded is the
    known baseline. A host matching ``attack_surface.excluded_hosts`` is excluded with its pattern.
    The answer pages the whole decision list by *offset* (``RERAISE_PAGE`` per page).
    """
    from app.services.ctem_signal_sources import excluded_for
    from app.services.organization import profile as org_context

    _profile_row, profile = await org_context.current_profile(db, organization_id)
    surface = getattr(profile, "attack_surface", None)
    patterns = list(getattr(surface, "excluded_hosts", None) or [])
    rows = await _baseline(db, organization_id)
    candidates = await baseline_findings(db, organization_id, profile, rows=rows)
    seeded_at = await _first_pass_at(db, organization_id)
    passes = await list_passes(db, organization_id, limit=MAX_PASSES)
    withheld = _withheld_reasons(passes)
    findings: list[Finding] = []
    decisions: list[dict[str, str]] = []
    excluded_by_reason: Counter[str] = Counter()
    withheld_by_reason: Counter[str] = Counter()
    known = 0
    for finding in sorted(candidates, key=lambda f: f.host):
        row = rows.get(finding.host)
        first = getattr(row, "first_seen_at", None)
        if first is not None and first.tzinfo is None:
            first = first.replace(tzinfo=UTC)
        pattern = excluded_by(finding.host, patterns)
        if pattern:
            excluded_by_reason[pattern] += 1
            decisions.append({"host": finding.host, "decision": "excluded", "reason": pattern})
        elif seeded_at is not None and first is not None and first <= seeded_at:
            known += 1
            decisions.append({"host": finding.host, "decision": "known", "reason": "seeded_by_first_pass"})
        else:
            why = withheld.get(finding.host) or "absorbed"
            withheld_by_reason[why] += 1
            findings.append(finding)
            decisions.append({"host": finding.host, "decision": "raise", "reason": why})
    start = max(int(offset or 0), 0)
    page = decisions[start : start + RERAISE_PAGE]
    following = start + len(page)
    reads: list[dict[str, Any]] = []
    if passes:
        for c in passes[0].coverage or []:
            if isinstance(c, dict):
                reads.append(
                    {k: c[k] for k in ("provider", "scope", "total", "records", "stop", "truncated") if k in c}
                )
    answer: dict[str, Any] = {
        "dry_run": dry_run,
        "hosts_found": len(findings),
        "hosts": [d["host"] for d in decisions if d["decision"] == "raise"][:RERAISE_PAGE],
        "totals": {
            "candidates": len(candidates),
            "raise": len(findings),
            "known": known,
            "excluded": sum(excluded_by_reason.values()),
            "excluded_by_reason": dict(excluded_by_reason.most_common()),
            "raise_by_reason": dict(withheld_by_reason.most_common()),
        },
        "excluded_hosts": patterns,
        "latest_pass_reads": reads,
        "decisions": page,
        "offset": start,
        "next_offset": following if following < len(decisions) else None,
    }
    if dry_run:
        return answer
    counts: dict[str, Any] = {"recorded": 0}
    pending = await _record_findings(
        db,
        organization_id=organization_id,
        findings=findings,
        rows=rows,
        provider=_baseline_provider(rows),
        at=now or datetime.now(UTC),
        excluded=await excluded_for(db, organization_id, profile),
        seen_by={},
        counts=counts,
    )
    await db.flush()
    return {**answer, "recorded": counts["recorded"], "excluded": counts.get("excluded", 0), "pending": pending}


def empty_reads(statuses: dict[str, str]) -> list[str]:
    """The scopes a pass read ``empty`` (the provider answered no host at all for them), from its
    ``provider|scope`` statuses (#2634: an owned domain the provider knows nothing of)."""
    return sorted({key.split("|", 1)[-1] for key, state in (statuses or {}).items() if state == "empty"})


async def quiet_reasons(
    db: AsyncSession, organization_id: uuid.UUID, *, resync_running: bool = False
) -> dict[str, dict[str, Any]]:
    """Why the attack-surface pass raised nothing on each of its paths (#2634): read from the latest
    committed pass and the baseline, for the source rows of an empty path. Pure reads.

    Each reason is data the screen words in the reader's language (UX round 1 on #2654): ``code``
    (resync_queued, a ``no_pass_reason`` code, empty_read, rearmed, baseline, withheld,
    no_undeclared_host or nothing_new; frontend quiet-reason.ts words each one), ``at`` (the
    last pass, ISO 8601), ``count`` and ``scopes`` when the code needs them, and ``empty_scopes``:
    the scopes the provider answered nothing for on a pass that still read hosts.
    *resync_running*: a purge resync is replaying its routes; its pass runs after them.
    """
    paths = ("new_exposure", "stale_asset", "surface_drift")
    if resync_running:
        return {p: {"code": "resync_queued"} for p in paths}
    latest = await list_passes(db, organization_id, limit=1)
    if not latest:
        code, _sentence = await no_pass_reason(db, organization_id)
        return {p: {"code": code} for p in paths}
    last = latest[0]
    counts = dict(last.counts or {})
    if all(counts.get(path) for path in paths):
        return {}
    when = last.at.isoformat() if last.at else None
    # Counted in SQL: the baseline rows (ports, signalled) are never loaded for a count (review on #2654).
    armed = int(
        await db.scalar(
            select(func.count())
            .select_from(CtemSurfaceObservation)
            .where(
                CtemSurfaceObservation.organization_id == organization_id,
                cast(CtemSurfaceObservation.signalled, Text).like(f'%"{REARM_PREFIX}%'),
            )
        )
        or 0
    )
    empty = empty_reads(dict(last.statuses or {}))
    out: dict[str, dict[str, Any]] = {}
    for path in paths:
        if counts.get(path):
            continue
        reason: dict[str, Any] = {"at": when}
        if empty and not counts.get("observed"):
            reason.update(code="empty_read", scopes=list(empty))
        elif armed:
            reason.update(code="rearmed", count=armed)
        elif path == "surface_drift" and last.previous_at is None:
            reason["code"] = "baseline"
        elif path == "surface_drift" and counts.get("new_host_withheld"):
            reason.update(code="withheld", count=int(counts["new_host_withheld"]))
            by_reason = counts.get("new_host_withheld_by_reason")
            if isinstance(by_reason, dict) and by_reason:
                reason["reasons"] = {str(k): int(v) for k, v in by_reason.items()}
        elif path == "surface_drift":
            reason["code"] = "no_undeclared_host"
        else:
            reason["code"] = "nothing_new"
        if empty and counts.get("observed"):
            reason["empty_scopes"] = list(empty)
        out[path] = reason
    return out


# ── the pass summaries and the one-off repair (#1498) ───────────────────────

#: Pass summaries one read answers at most.
MAX_PASSES = 50


def pass_to_dict(row: CtemSurfacePass) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "at": row.at.isoformat() if row.at else None,
        "provider": row.provider,
        "observed": row.observed,
        "coverage": list(row.coverage or []),
        "statuses": dict(row.statuses or {}),
        "truncated": any(v == "truncated" for v in (row.statuses or {}).values()),
        "counts": dict(row.counts or {}),
        "previous_at": row.previous_at.isoformat() if row.previous_at else None,
    }


async def list_passes(db: AsyncSession, organization_id: uuid.UUID, *, limit: int = 10) -> list[CtemSurfacePass]:
    """The latest committed passes of the organization, newest first."""
    rows = await db.execute(
        select(CtemSurfacePass)
        .where(CtemSurfacePass.organization_id == organization_id)
        .order_by(CtemSurfacePass.at.desc())
        .limit(max(1, min(int(limit), MAX_PASSES)))
    )
    return list(rows.scalars().all())


async def why_no_pass(db: AsyncSession, organization_id: uuid.UUID) -> str:
    """Why the organization has no pass record, read from the profile as the scheduled pass reads it.

    A pass record is written only by a pass that completes (#1512); nothing deletes one. The
    reason names the first step the schedule stops at (off, no scope, no provider, no reader),
    else says that no pass has completed yet, with what makes one write nothing (#2331).
    """
    _code, sentence = await no_pass_reason(db, organization_id)
    return sentence


async def no_pass_reason(db: AsyncSession, organization_id: uuid.UUID) -> tuple[str, str]:
    """``why_no_pass`` as a code the screen words (pass_off, no_scope, no_provider,
    provider_unreadable, no_pass_completed) and the sentence agents and the API read (#2634)."""
    from app.services.organization import profile as org_context

    _row, profile = await org_context.current_profile(db, organization_id)
    surface = profile.attack_surface
    if not surface.enabled:
        return "pass_off", "the attack surface pass is turned off in the organization profile (attack_surface.enabled)"
    if not (profile.owned_domains or profile.address_ranges):
        return "no_scope", "the organization profile declares no owned domains and no address ranges to read"
    reader = await reader_for(db, profile)
    if isinstance(reader, str):
        return ("provider_unreadable" if declared_integrations(surface) else "no_provider"), reader
    return "no_pass_completed", (
        "no pass has completed yet: a pass is recorded only when it completes (records exist since #1512, "
        "none is deleted); a pass whose provider read failed records nothing and is retried after a backoff"
    )


def _signal_dates(row: Any) -> dict[str, Any]:
    """One repaired signal with the dates an operator checks it against (#2331)."""

    def _iso(value: Any) -> str | None:
        return value.isoformat() if value else None

    return {
        "id": str(row.id),
        "host": row.subject_ref,
        "first_seen_at": _iso(getattr(row, "first_seen_at", None)),
        "observed_at": _iso(getattr(row, "observed_at", None)),
        "state": row.state,
    }


#: The states a repaired signal may be in: the gate's open states, never a case.
_REPAIRABLE_STATES: tuple[str, ...] = ("new", "confirmed", "to_validate", "watchlist")
#: The verdict a repair writes: the scope gate reads it as contradicting (``CONTRADICTING_VERDICTS``).
REPAIR_VERDICT = "false_positive"


async def repair_partial_read_new_hosts(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True, now: datetime | None = None
) -> dict[str, Any]:
    """Discard the path 7 ``new_host`` signals of the outside lens raised without a complete
    previous read (#1498): every one raised before a pass summary recorded complete reads on
    both sides carries no ``previous_pass_at`` in its evidence. The hosts stay in the baseline
    (their observation rows are kept). A signal that opened a case is left to the case step.
    The caller commits; *dry_run* answers what it would discard and writes nothing.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_signals import SYSTEM_ACTOR

    at = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(CtemSignal).where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == SYSTEM_ACTOR,
                    CtemSignal.trigger_path == "surface_drift",
                    CtemSignal.state.in_(_REPAIRABLE_STATES),
                    CtemSignal.dedupe_key.like(f"%:{SOURCE}:%:new_host"),
                )
            )
        )
        .scalars()
        .all()
    )
    chosen = [r for r in rows if not (r.evidence or {}).get("previous_pass_at")]
    hosts = sorted({r.subject_ref for r in chosen})
    if not dry_run:
        for row in chosen:
            row.evidence = {**(row.evidence or {}), "verdict": REPAIR_VERDICT, "repaired": "partial_previous_read"}
            row.state = "discarded"
            row.decision = {
                **(row.decision or {}),
                "outcome": "discarded",
                "reason": "raised without a complete previous read of the attack surface (#1498)",
                "reason_code": "partial_previous_read",
                "decided_at": at.isoformat(),
            }
            row.updated_at = at
        await db.flush()
    signals = [_signal_dates(r) for r in sorted(chosen, key=lambda r: (r.first_seen_at or at, str(r.id)))]
    return {"dry_run": dry_run, "discarded": len(chosen), "hosts": hosts[:200], "signals": signals[:200]}


# ── rollback of a provider-added pass (#3950) ─────────────────────────────

#: The paths a provider-added pass floods: drift and new exposure (never the post-quantum readiness group).
ROLLBACK_PATHS: tuple[str, ...] = ("surface_drift", "new_exposure")
#: The reason code a rollback writes on each signal it discards and each case it closes.
ROLLBACK_REASON_CODE = "provider_added_pass"
#: The evidence written on the case members and the cases a rollback closes.
ROLLBACK_EVIDENCE = "attack-surface provider added"
#: Most signals one rollback reads.
ROLLBACK_BATCH = 5000


def pass_providers(provider: str) -> list[str]:
    """The providers of a pass, from its ``provider`` label (``shodan+censys``)."""
    return [p for p in (provider or "").split("+") if p]


async def _passes(db: AsyncSession, organization_id: uuid.UUID) -> list[CtemSurfacePass]:
    return list(
        (
            await db.execute(
                select(CtemSurfacePass)
                .where(CtemSurfacePass.organization_id == organization_id)
                .order_by(CtemSurfacePass.at.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def provider_added_pass(passes: list[Any], at: datetime | None = None) -> tuple[Any, list[str]] | None:
    """The latest pass (or the one at *at*) whose provider set grew against the pass before it,
    with the providers it added; ``None`` when no such pass is recorded (no I/O, *passes* newest first)."""
    for index, row in enumerate(passes):
        if at is not None and _utc(row.at) != _utc(at):
            continue
        before = passes[index + 1] if index + 1 < len(passes) else None
        if before is None:
            return None
        added = [p for p in pass_providers(row.provider) if p not in pass_providers(before.provider)]
        if added:
            return row, added
        if at is not None:
            return None
    return None


async def rollback_provider_added_pass(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    pass_at: datetime | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Roll back what a pass that added an attack-surface provider raised (#3950).

    The pass is the latest one whose provider set grew against the pass before it, or the
    one at *pass_at* (refused when that pass added no provider). Every drift and new-exposure
    signal it first raised (``first_seen_at`` at the pass time) is discarded with the reason
    code ``provider_added_pass``, a ``confirmed`` one the paced opener had not opened yet
    included; every case such a signal opened is closed as not relevant once no other open
    member holds it, its pending gates and timers cancelled (decision groups pruned) and its
    open evidence requests answered; its signals end ``discarded`` with their ``case_id`` kept,
    and only the signals of a case another member keeps open stay ``case_opened`` (#4204).
    The hosts and ports stay in the baseline, their keys held,
    so the next pass does not raise them again. The caller commits and publishes ``pending``;
    *dry_run* answers what it would do and writes nothing.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem_case_delete import cancel_case_work
    from app.services.ctem_cases_store import answer_open_evidence_requests
    from app.services.ctem_signals import SYSTEM_ACTOR

    at = now or datetime.now(UTC)
    found = provider_added_pass(await _passes(db, organization_id), pass_at)
    if found is None:
        why = "no recorded pass added a provider" if pass_at is None else "that pass added no provider"
        return {"dry_run": dry_run, "refused": why, "signals": 0, "cases": 0}
    row, added = found
    pass_at_utc = _utc(row.at)
    signals = list(
        (
            await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.recorded_by == SYSTEM_ACTOR,
                    CtemSignal.lens == "outside",
                    CtemSignal.trigger_path.in_(ROLLBACK_PATHS),
                    CtemSignal.first_seen_at == pass_at_utc,
                    CtemSignal.dedupe_key.like(f"%:{SOURCE}:%"),
                    CtemSignal.state != "discarded",
                )
                .limit(ROLLBACK_BATCH)
            )
        )
        .scalars()
        .all()
    )
    signals = [s for s in signals if not s.dedupe_key.endswith(":pqc_readiness")]
    rolled = {str(s.id) for s in signals}
    by_state = dict(Counter(s.state for s in signals).most_common())
    case_ids = list(dict.fromkeys(s.case_id for s in signals if s.case_id))
    pending = loop.PendingEvents()
    closed: list[str] = []
    kept_open: list[str] = []
    cancelled_items = 0
    reason = f"raised by the pass of {pass_at_utc.isoformat()} that added {', '.join(added)} (#3950)"[:300]
    for case_id in case_ids:
        members = list(
            (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                )
            )
            .scalars()
            .all()
        )
        ours = [m for m in members if m.source == loop.SIGNAL_SOURCE and m.external_id in rolled]
        others = [m for m in members if m not in ours]
        if dry_run:
            (kept_open if others else closed).append(str(case_id))
            continue
        case = await loop.locked_case(db, case_id)
        if case is None or case.state not in OPEN_STATES:
            continue
        for member in ours:
            member.open = False
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_closed",
                    at,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=ROLLBACK_EVIDENCE,
                    reason=reason,
                )
            )
        if others:
            kept_open.append(str(case.id))
            continue
        db.add(loop._transition(case, "resolved", at, reason=reason, evidence=ROLLBACK_EVIDENCE))
        case.resolution_kind = rules.NOT_RELEVANT
        items, _ = await cancel_case_work(
            db,
            case,
            item_result=f"Cancelled: CTEM case {case.id} closed as not relevant, {reason}.",
            timer_outcome=f"cancelled: CTEM case {case.id} closed as not relevant ({ROLLBACK_REASON_CODE})",
            now=at,
        )
        cancelled_items += len(items)
        await answer_open_evidence_requests(db, case, now=at)
        closed.append(str(case.id))
        pending.add(
            loop.CASE_RESOLVED,
            loop.case_data(case),
            loop._event_id(loop.CASE_RESOLVED, case, f"rollback:{at.isoformat()}"),
        )
        pending.verticals.add(case.vertical)
        pending.frame(case, "state", at)
    if not dry_run:
        # A signal leaves ``case_opened`` with its case: only a case another open member still
        # holds keeps its rolled-back signals there (#4204). The ``case_id`` stays as the trace.
        held = set(kept_open)
        for signal in signals:
            signal.evidence = {**(signal.evidence or {}), "rolled_back": ROLLBACK_REASON_CODE}
            if signal.state != "case_opened" or str(signal.case_id) not in held:
                signal.state = "discarded"
            signal.decision = {
                **(signal.decision or {}),
                "outcome": "discarded",
                "reason": reason,
                "reason_code": ROLLBACK_REASON_CODE,
                "decided_at": at.isoformat(),
            }
            signal.updated_at = at
        await db.flush()
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "pass_at": pass_at_utc.isoformat(),
        "providers_added": added,
        "signals": len(signals),
        "signals_by_state": by_state,
        "signals_by_path": dict(Counter(s.trigger_path for s in signals).most_common()),
        "cases": len(closed),
        "cases_closed" if not dry_run else "cases_to_close": closed[:HOST_LIST_CAP],
        "cases_kept_open": kept_open[:HOST_LIST_CAP],
        "gates_cancelled": cancelled_items,
        "truncated": len(signals) >= ROLLBACK_BATCH,
    }
    if not dry_run:
        out["pending"] = pending
    return out


async def repair_rolled_back_case_opened(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True, now: datetime | None = None
) -> dict[str, Any]:
    """Discard the signals a provider-added rollback left in ``case_opened`` on a closed case (#4204).

    One-off repair, before the rollback moved them: a signal whose evidence says
    ``rolled_back = provider_added_pass``, still ``case_opened``, on a case no longer open,
    goes to ``discarded`` with its ``case_id`` kept. A signal of a case still open is left.
    The caller commits; *dry_run* answers the signals it would move and writes nothing.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.ctem_signal import CtemSignal

    at = now or datetime.now(UTC)
    rows = list(
        (
            await db.execute(
                select(CtemSignal)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.state == "case_opened",
                    CtemSignal.evidence["rolled_back"].as_string() == ROLLBACK_REASON_CODE,
                    CtemCase.state.not_in(OPEN_STATES),
                )
                .order_by(CtemSignal.first_seen_at, CtemSignal.id)
            )
        )
        .scalars()
        .all()
    )
    if not dry_run:
        for row in rows:
            row.state = "discarded"
            row.updated_at = at
        await db.flush()
    return {
        "dry_run": dry_run,
        "discarded": len(rows),
        "cases": len({r.case_id for r in rows}),
        "signals": [_signal_dates(r) for r in rows[:HOST_LIST_CAP]],
    }


# ── the provider reader: Shodan ─────────────────────────────────────────

_SHODAN_URL = "https://api.shodan.io"
#: Pages read per query (#1498): ``/dns/domain`` answers ``more`` while records remain, the host
#: search answers ``total`` at 100 matches a page. A pass costs at most
#: ``_SHODAN_DNS_PAGES + _SHODAN_SEARCH_PAGES`` query credits per owned domain and
#: ``_SHODAN_SEARCH_PAGES`` per range; a query that hits its bound is a truncated read.
_SHODAN_DNS_PAGES = 5
_SHODAN_SEARCH_PAGES = 3


class ShodanSurfaceReader:
    """The outside view from Shodan: DNS records of each owned domain, banners of each range and domain.

    Each query is paged up to its bound and recorded in ``coverage`` (pages, records,
    truncated), so the pass knows what it read.
    """

    provider = "shodan"

    def __init__(self, api_key: str):
        self._key = api_key
        self.coverage: list[ReadCoverage] = []

    async def _get(self, path: str, action: str, params: dict[str, Any] | None = None) -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, safe_request

        query = {**(params or {}), "key": self._key}
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            # 404 expected: Shodan answers it for a domain it holds no DNS data for.
            resp, err = await safe_request(
                client, "get", f"{_SHODAN_URL}{path}", "Shodan", action, params=query, expected_statuses={404}
            )
        if resp is not None and resp.status_code == 404:
            return None  # "No information available for that domain": an empty read, not a failure
        if resp is not None and resp.status_code in (401, 403):
            raise SurfaceCredentialError(err or f"Shodan refused the credential to {action}")
        if err or resp is None or not resp.is_success:
            raise SurfaceReadError(err or f"Shodan did not answer to {action}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Shodan answered a non-JSON body to {action}") from exc

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        hosts: dict[str, Observation] = {}
        self.coverage = []

        def _host(name: str, scope: str) -> Observation:
            key = host_key(name)
            if key not in hosts:
                hosts[key] = Observation(host=key)
            read = read_key(self.provider, scope)
            if read not in hosts[key].reads:
                hosts[key].reads.append(read)
            return hosts[key]

        # Each query fails alone (#2613): a 5xx or a rate limit on one domain or range leaves
        # that scope unread (``failed`` coverage) and the others are still read. A refused
        # credential stops the read, and a read where every query failed fails the pass.
        for domain in domains:
            try:
                await self._dns(domain, _host)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(domain, "dns", exc)
            try:
                matches = await self._search(f"hostname:{domain}", domain)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(domain, "search", exc)
                matches = []
            self._banners(matches, lambda name, d=domain: _host(name, d))
        for block in ranges:
            try:
                matches = await self._search(f"net:{block}", block)
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                self._failed(block, "search", exc)
                matches = []
            self._banners(matches, lambda name, b=block: _host(name, b))
        if self.coverage and all(c.failed for c in self.coverage):
            raise SurfaceReadError(self.coverage[0].error or "every Shodan query of the pass failed")
        return list(hosts.values())

    def _failed(self, scope: str, kind: str, exc: Exception) -> None:
        logger.warning("CTEM attack surface pass: the Shodan %s read of %s failed: %s", kind, scope, exc)
        self.coverage.append(ReadCoverage(self.provider, scope, kind, 0, 0, failed=True, error=str(exc)))

    async def _dns(self, domain: str, host: Any) -> None:
        """Every page of ``/dns/domain`` up to the bound: records and listed subdomains."""
        from urllib.parse import quote

        records: list[dict[str, Any]] = []
        subdomains: list[str] = []
        pages = 0
        more = False
        for page in range(1, _SHODAN_DNS_PAGES + 1):
            data = (
                await self._get(
                    f"/dns/domain/{quote(domain, safe='')}",
                    f"read the DNS records of {domain}",
                    {"page": page} if page > 1 else None,
                )
                or {}
            )
            pages += 1
            records.extend(r for r in data.get("data") or [] if isinstance(r, dict))
            subdomains.extend(str(s) for s in data.get("subdomains") or [])
            more = bool(data.get("more"))
            if not more:
                break
        self.coverage.append(
            ReadCoverage(
                self.provider,
                domain,
                "dns",
                pages,
                len(records) + len(set(subdomains)),
                truncated=more,
                stop="bound" if more else "provider_end",
            )
        )
        named: set[str] = set()
        for record in records:
            sub = str(record.get("subdomain") or "").strip()
            name = f"{sub}.{domain}" if sub else domain
            kind = str(record.get("type") or "").upper()
            value = str(record.get("value") or "").strip().rstrip(".").lower()
            # A record of any type (MX, TXT, NS included) backs the name: only a
            # listed name that no record backs resolves to nothing (path 6).
            named.add(host_key(name))
            if kind in {"A", "AAAA", "CNAME"}:
                obs = host(name, domain)
                obs.known_since = _earliest(obs.known_since, record.get("last_seen"))
                if value:
                    obs.dns_target = obs.dns_target or value
                    if kind in {"A", "AAAA"}:
                        obs.ip = obs.ip or value
                else:
                    obs.resolves = False
        for sub in dict.fromkeys(subdomains):
            name = f"{sub}.{domain}"
            if host_key(name) not in named:
                host(name, domain).resolves = False

    async def _search(self, query: str, scope: str) -> list[dict[str, Any]]:
        """Every page of the host search while matches remain, up to the bound (#2969).

        A short page does not end the read: Shodan answers fewer than a full page while its
        ``total`` says more remain, so the next page is read until ``total`` is reached, a page
        comes back empty or the bound stops it. Only a read the bound stopped with matches left
        is truncated.
        """
        matches: list[dict[str, Any]] = []
        total = 0
        pages = 0
        stopped_by_bound = False
        for page in range(1, _SHODAN_SEARCH_PAGES + 1):
            params: dict[str, Any] = {"query": query, "minify": "false"}
            if page > 1:
                params["page"] = page
            data = await self._get("/shodan/host/search", f"search {query}", params) or {}
            pages += 1
            batch = [m for m in data.get("matches") or [] if isinstance(m, dict)]
            matches.extend(batch)
            try:
                total = max(total, int(data.get("total") or 0))
            except (TypeError, ValueError):
                total = max(total, len(matches))
            if not batch or len(matches) >= total:
                break
        else:
            stopped_by_bound = True
        truncated = stopped_by_bound and len(matches) < total
        # #3079: what ended the read is named, so a short read says whether Shodan or the bound stopped it.
        if len(matches) >= total:
            stop = "provider_end"
        elif truncated:
            stop = "bound"
        else:
            stop = "empty_page"
        self.coverage.append(
            ReadCoverage(
                self.provider, scope, "search", pages, len(matches), truncated=truncated, total=total, stop=stop
            )
        )
        return matches

    @staticmethod
    def _banners(matches: list[dict[str, Any]], host: Any) -> None:
        from app.integrations.providers.shodan.crypto import from_shodan

        for match in matches:
            ip = str(match.get("ip_str") or "")
            names = [str(h) for h in match.get("hostnames") or []] or ([ip] if ip else [])
            cert = ((match.get("ssl") or {}).get("cert") or {}) if isinstance(match.get("ssl"), dict) else {}
            cert_names = [str(cert.get("subject", {}).get("CN") or "")] if isinstance(cert.get("subject"), dict) else []
            try:
                port = Port(
                    int(str(match.get("port"))),
                    str(match.get("transport") or "tcp"),
                    str(match.get("product") or ""),
                    # #3832: the TLS posture the banner states (versions, leaf key, signature, chain),
                    # #3956: read on the address, so counted once per address and port.
                    _located(from_shodan(match.get("ssl")), ip, "shodan", names, cert),
                )
            except (TypeError, ValueError):
                continue
            for name in names:
                obs = host(name)
                obs.ip = obs.ip or ip
                obs.resolves = True
                obs.known_since = _earliest(obs.known_since, match.get("timestamp"))
                _add_port(obs.ports, port)
                obs.cert_names = list(dict.fromkeys([*obs.cert_names, *[c for c in cert_names if c]]))


# ── the provider reader: Censys ──────────────────────────────────────────────

#: Pages read per query (#3832): the Platform search answers ``total_hits`` and a
#: ``next_page_token`` at 100 hosts a page. A pass costs at most this many searches per owned
#: domain and per range; a query the bound stops with hosts left is a truncated read.
_CENSYS_SEARCH_PAGES = 3
_CENSYS_PAGE_SIZE = 100
#: Certificates of the presented chains read per pass, in one bulk call (the API's own cap).
_CENSYS_CHAIN_MAX = 1000


def _located(
    posture: TlsPosture | None, ip: str, provider: str, names: list[str], cert: dict[str, Any]
) -> TlsPosture | None:
    """*posture* stamped with where it was read (#3956): the provider scans the address without
    SNI, so the reading is the address's; a default certificate it presented is never lent to the
    names behind the address (its key exchange and versions stay, the terminator's)."""
    if posture is None:
        return None
    posture = replace(posture, ip=ip, provider=provider, sni=False)
    subject = crypto.obj(cert.get("subject")) or crypto.obj(crypto.obj(cert.get("parsed")).get("subject"))
    common = subject.get("CN") or subject.get("common_name") or []
    commons = common if isinstance(common, list) else [common]
    # Shodan's ssl.cert carries subject.CN and no names list: the CN is then the name to cover.
    listed = cert.get("names") or commons
    if crypto.is_default_certificate(commons, listed if isinstance(listed, list) else [], names):
        posture = crypto.without_certificate(posture)
    return None if posture.empty else posture


def _censys_port(
    service: dict[str, Any], chain_keys: dict[str, str], ip: str = "", names: list[str] | None = None
) -> Port | None:
    from app.integrations.providers.censys.crypto import from_censys

    try:
        number = int(str(service.get("port")))
    except (TypeError, ValueError):
        return None
    transport = str(service.get("transport_protocol") or "tcp").lower()
    raw_software = service.get("software")
    software: list[Any] = raw_software if isinstance(raw_software, list) else []
    product = next(
        (str(s.get("product")) for s in software if isinstance(s, dict) and s.get("product")),
        str(service.get("protocol") or ""),
    )
    posture = _located(from_censys(service, chain_keys), ip, "censys", names or [], crypto.obj(service.get("cert")))
    return Port(number, transport, product[:100], posture)


class CensysSurfaceReader:
    """The outside view from the Censys Platform API v3 (#3832): the hosts a CenQL search finds
    under each owned domain (DNS and certificate names) and in each range, with their services
    and the TLS posture each one presents.

    Same completeness rules as :class:`ShodanSurfaceReader`: each query is paged up to its bound
    and recorded in ``coverage``; a failed query leaves its scope unread and the others are still
    read; a refused credential stops the read; a read where every query failed fails the pass.
    Censys lists no unresolved name, so path 6 "resolves to nothing" comes from DNS-reading
    providers only. The chain authorities' keys come from one bulk certificate read; when it
    fails the chains stay unknown (no change is raised on an unknown).
    """

    provider = "censys"

    def __init__(self, token: str):
        from app.integrations.providers.censys import parse_censys_token

        self._organization, self._secret = parse_censys_token(token)
        self.coverage: list[ReadCoverage] = []

    async def _call(self, method: str, path: str, action: str, body: Any = None, accept: str = "") -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, TRANSIENT_RETRY_STATUSES, safe_request
        from app.integrations.providers.censys import CENSYS_API, build_censys_headers, censys_params

        kwargs: dict[str, Any] = {
            "headers": build_censys_headers(self._secret, accept or "application/json"),
            "params": censys_params(self._organization),
        }
        if body is not None:
            kwargs["json"] = body
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                method,
                f"{CENSYS_API}{path}",
                "Censys",
                action,
                expected_statuses={401, 403},
                retry_statuses=TRANSIENT_RETRY_STATUSES,
                **kwargs,
            )
        if resp is not None and resp.status_code in (401, 403):
            raise SurfaceCredentialError(err or f"Censys refused the credential to {action}")
        if err or resp is None or not resp.is_success:
            raise SurfaceReadError(err or f"Censys did not answer to {action}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Censys answered a non-JSON body to {action}") from exc
        return data.get("result") if isinstance(data, dict) else None

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        self.coverage = []
        found: list[tuple[str, dict[str, Any]]] = []
        queries = [(d, f'host.dns.names: "{d}" or host.services.cert.names: "{d}"') for d in domains]
        queries += [(b, f'host.ip: "{b}"') for b in ranges]
        for scope, query in queries:
            try:
                found.extend((scope, host) for host in await self._search(query, scope))
            except SurfaceCredentialError:
                raise
            except SurfaceReadError as exc:
                logger.warning("CTEM attack surface pass: the Censys read of %s failed: %s", scope, exc)
                self.coverage.append(ReadCoverage(self.provider, scope, "search", 0, 0, failed=True, error=str(exc)))
        if self.coverage and all(c.failed for c in self.coverage):
            raise SurfaceReadError(self.coverage[0].error or "every Censys query of the pass failed")
        chain_keys = await self._chain_keys([s for _, h in found for s in h.get("services") or []])
        hosts: dict[str, Observation] = {}
        for scope, host in found:
            self._host(host, scope, domains, ranges, chain_keys, hosts)
        return list(hosts.values())

    async def _search(self, query: str, scope: str) -> list[dict[str, Any]]:
        """Every page of the search while hosts remain, up to the bound."""
        hosts: list[dict[str, Any]] = []
        total = 0
        pages = 0
        token = ""
        stopped_by_bound = False
        for _ in range(_CENSYS_SEARCH_PAGES):
            body: dict[str, Any] = {"query": query, "page_size": _CENSYS_PAGE_SIZE}
            if token:
                body["page_token"] = token
            result = await self._call("post", "/v3/global/search/query", f"search {query}", body) or {}
            pages += 1
            batch = [
                h["host_v1"]["resource"]
                for h in result.get("hits") or []
                if isinstance(h, dict)
                and isinstance(h.get("host_v1"), dict)
                and isinstance(h["host_v1"].get("resource"), dict)
            ]
            hosts.extend(batch)
            try:
                total = max(total, int(float(result.get("total_hits") or 0)))
            except (TypeError, ValueError):
                total = max(total, len(hosts))
            token = str(result.get("next_page_token") or "")
            if not batch or not token or len(hosts) >= total:
                break
        else:
            stopped_by_bound = True
        truncated = stopped_by_bound and len(hosts) < total
        if len(hosts) >= total:
            stop = "provider_end"
        elif truncated:
            stop = "bound"
        else:
            stop = "empty_page"
        self.coverage.append(
            ReadCoverage(self.provider, scope, "search", pages, len(hosts), truncated=truncated, total=total, stop=stop)
        )
        return hosts

    async def _chain_keys(self, services: list[Any]) -> dict[str, str]:
        """The key label of every CA certificate the services presented, in one bulk read."""
        from app.integrations.providers.censys import ACCEPT_CERTIFICATE
        from app.integrations.providers.censys.crypto import censys_chain_fingerprints, censys_key

        fingerprints = list(dict.fromkeys(f for s in services for f in censys_chain_fingerprints(s)))
        if not fingerprints:
            return {}
        try:
            result = await self._call(
                "post",
                "/v3/global/asset/certificate",
                "read the presented chains",
                {"certificate_ids": fingerprints[:_CENSYS_CHAIN_MAX]},
                ACCEPT_CERTIFICATE,
            )
        except SurfaceReadError as exc:  # a refused credential included: the hosts are read, the chains stay unknown
            logger.warning("CTEM attack surface pass: the Censys chain read failed: %s", exc)
            return {}
        out: dict[str, str] = {}
        for asset in result or []:
            cert = asset.get("resource") if isinstance(asset, dict) else None
            if isinstance(cert, dict):
                label = censys_key(cert)
                if label and cert.get("fingerprint_sha256"):
                    out[str(cert["fingerprint_sha256"]).lower()] = label
        return out

    def _host(
        self,
        host: dict[str, Any],
        scope: str,
        domains: list[str],
        ranges: list[str],
        chain_keys: dict[str, str],
        hosts: dict[str, Observation],
    ) -> None:
        ip = str(host.get("ip") or "").strip()
        dns = crypto.obj(host.get("dns"))
        services = [s for s in host.get("services") or [] if isinstance(s, dict)]
        cert_names = [str(n) for s in services for n in crypto.obj(s.get("cert")).get("names") or []]
        names = [host_key(n) for n in [*(dns.get("names") or []), *cert_names] if isinstance(n, str)]
        names = list(dict.fromkeys(n for n in names if n and "*" not in n and _owned_domain(n, domains)))
        if not names:
            if not ip or not _in_ranges(ip, ranges):
                return
            names = [ip]
        ports = [p for p in (_censys_port(s, chain_keys, ip, names) for s in services) if p is not None]
        read = read_key(self.provider, scope)
        for name in names:
            obs = hosts.setdefault(name, Observation(host=name))
            obs.ip = obs.ip or ip
            obs.resolves = True
            if read not in obs.reads:
                obs.reads.append(read)
            for service in services:
                obs.known_since = _earliest(obs.known_since, service.get("scan_time"))
            for port in ports:
                _add_port(obs.ports, port)
            obs.cert_names = list(dict.fromkeys([*obs.cert_names, *[c for c in cert_names if c]]))[:50]


# ── the provider reader: Google Threat Intelligence ASM ────────────────

#: Pages read per project and projects read per pass: a bounded cost per pass.
_GTI_MAX_PAGES = 10
_GTI_MAX_PROJECTS = 5
_GTI_IP_ENTITY = "Intrigue::Entity::IpAddress"


def _gti_ports(summary: dict[str, Any]) -> list[Port]:
    """The open ports of an ASM IP entity (``summary.ports.tcp`` / ``udp``: a list, or null)."""
    raw_ports = summary.get("ports")
    ports: dict[str, Any] = raw_ports if isinstance(raw_ports, dict) else {}
    out: list[Port] = []
    for transport in ("tcp", "udp"):
        for item in ports.get(transport) or []:
            raw = item.get("port") if isinstance(item, dict) else item
            try:
                port = Port(int(str(raw)), transport)
            except (TypeError, ValueError):
                continue
            if port.key not in {p.key for p in out}:
                out.append(port)
    return out


class GtiAsmSurfaceReader:
    """The outside view from Google Threat Intelligence ASM: the in-scope IP entities of the
    account's ASM projects, each with its open ports and the names that resolve to it.

    ASM discovers the surface from its own seeds; the reader keeps what falls under the
    profile's owned domains or address ranges. ASM lists no unresolved name, so path 6
    "resolves to nothing" comes from DNS-reading providers only.
    """

    provider = "gti"

    def __init__(self, api_key: str):
        from app.integrations.providers.gti._common import build_gti_headers

        self._headers = build_gti_headers(api_key)
        self.coverage: list[ReadCoverage] = []

    async def _get(self, path: str, action: str, params: dict[str, Any] | None = None, project: str = "") -> Any:
        from app.core.egress import egress_client
        from app.integrations.http import DEFAULT_TIMEOUT, safe_request
        from app.integrations.providers.gti._common import GTI_ASM_API

        headers = {**self._headers, "PROJECT-ID": project} if project else self._headers
        async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{GTI_ASM_API}{path}",
                "Google Threat Intelligence",
                action,
                headers=headers,
                params=params,
            )
        if err or resp is None:
            raise SurfaceReadError(err or f"Google Threat Intelligence did not answer to {action}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SurfaceReadError(f"Google Threat Intelligence answered a non-JSON body to {action}") from exc

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        from urllib.parse import quote

        from app.integrations.providers.gti.asm import _next_token, _result_list

        projects = _result_list(await self._get("/projects", "list the ASM projects"))
        hosts: dict[str, Observation] = {}
        self.coverage = []
        path = f"/search/entities/{quote(f'type:{_GTI_IP_ENTITY}', safe=':')}"
        # ASM is read per project, not per owned domain: its one read covers every
        # scope of the pass (``*``), truncated when a bound left entities unread.
        pages = records = 0
        truncated = len(projects) > _GTI_MAX_PROJECTS
        for project in projects[:_GTI_MAX_PROJECTS]:
            project_id = str(project.get("id") or "").strip()
            if not project_id.isdigit():
                continue
            token = ""
            for _ in range(_GTI_MAX_PAGES):
                params: dict[str, Any] = {"page_size": 100}
                if token:
                    params["page_token"] = token
                payload = await self._get(
                    path, f"search the IP entities of ASM project {project_id}", params, project_id
                )
                pages += 1
                for entity in _result_list(payload):
                    records += 1
                    self._entity(entity, domains, ranges, hosts)
                token = _next_token(payload) or ""
                if not token:
                    break
            if token:
                truncated = True
        self.coverage.append(ReadCoverage(self.provider, "*", "asm", pages, records, truncated=truncated))
        return list(hosts.values())

    @staticmethod
    def _entity(entity: dict[str, Any], domains: list[str], ranges: list[str], hosts: dict[str, Observation]) -> None:
        raw_summary = entity.get("summary")
        summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
        if summary.get("scoped") is False:
            return
        ip = str(entity.get("name") or "").strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return
        names = [host_key(n) for n in summary.get("resolutions") or [] if _owned_domain(host_key(n), domains)]
        if not names:
            if not _in_ranges(ip, ranges):
                return
            names = [ip]
        ports = _gti_ports(summary)
        read = read_key(GtiAsmSurfaceReader.provider, "*")
        for name in names:
            obs = hosts.setdefault(name, Observation(host=name))
            obs.ip = obs.ip or ip
            obs.known_since = _earliest(obs.known_since, entity.get("first_seen") or summary.get("first_seen"))
            if read not in obs.reads:
                obs.reads.append(read)
            for port in ports:
                if port.key not in {p.key for p in obs.ports}:
                    obs.ports.append(port)


class SurfaceReadError(RuntimeError):
    """The provider could not be read; the pass records nothing and keeps the baseline."""


class SurfaceCredentialError(SurfaceReadError):
    """The provider refused the credential (401, 403): no other query of the pass can succeed."""


#: The reader of each supported provider, built from the integration's credential.
READERS: dict[str, Any] = {
    "shodan": ShodanSurfaceReader,
    "censys": CensysSurfaceReader,
    "gti": GtiAsmSurfaceReader,
}


def merge_observations(per_reader: list[tuple[str, list[Observation]]]) -> list[Observation]:
    """One observation per host across providers: ports and certificate names joined, the
    first address and DNS target kept, resolving when any provider saw it resolve."""
    merged: dict[str, Observation] = {}
    for provider, observations in per_reader:
        for obs in observations:
            host = host_key(obs.host)
            if not host:
                continue
            into = merged.get(host)
            if into is None:
                into = merged[host] = Observation(host=host, resolves=obs.resolves)
            elif obs.resolves:
                into.resolves = True
            into.ip = into.ip or obs.ip
            into.dns_target = into.dns_target or obs.dns_target
            into.reads = list(dict.fromkeys([*into.reads, *obs.reads]))
            if obs.known_since is not None and (into.known_since is None or obs.known_since < into.known_since):
                into.known_since = obs.known_since
            for port in obs.ports:
                _add_port(into.ports, port)
                # #3950: which reads reported the port, so a port only a new provider reports is told apart.
                reported = obs.port_reads.get(port.key) or obs.reads
                into.port_reads[port.key] = list(dict.fromkeys([*into.port_reads.get(port.key, []), *reported]))
            into.cert_names = list(dict.fromkeys([*into.cert_names, *obs.cert_names]))
            if provider not in into.providers:
                into.providers.append(provider)
    return list(merged.values())


class MergedSurfaceReader:
    """Several providers read as one. A provider that cannot be read (#4180: a refused
    credential, every query failed) is reported as a failed whole-provider read
    (:data:`WHOLE_PROVIDER_SCOPE`) and the pass runs on the others; the hosts it may see
    are not aged into path 6 by that pass (:func:`diff` ``unread_providers``). The read
    fails only when every provider failed."""

    def __init__(self, readers: list[SurfaceReader]):
        self.readers = readers
        self.provider = "+".join(r.provider for r in readers)[:40]
        self.coverage: list[ReadCoverage] = []

    async def observe(self, domains: list[str], ranges: list[str]) -> list[Observation]:
        per_reader: list[tuple[str, list[Observation]]] = []
        coverage: list[ReadCoverage] = []
        errors: list[SurfaceReadError] = []
        for reader in self.readers:
            try:
                observed = await reader.observe(domains, ranges)
            except SurfaceReadError as exc:
                errors.append(exc)
                logger.warning("CTEM attack surface pass: %s could not be read: %s", reader.provider, exc)
                kind = "credential" if isinstance(exc, SurfaceCredentialError) else "provider"
                coverage.append(
                    ReadCoverage(reader.provider, WHOLE_PROVIDER_SCOPE, kind, 0, 0, failed=True, error=str(exc))
                )
                continue
            per_reader.append((reader.provider, observed))
            coverage.extend(reader_coverage(reader))
        self.coverage = coverage
        if not per_reader:
            raise errors[0]
        return merge_observations(per_reader)


def reader_coverage(reader: Any) -> list[ReadCoverage]:
    """What *reader* says it read in its last ``observe`` (none for a reader that does not say)."""
    return [c for c in getattr(reader, "coverage", None) or [] if isinstance(c, ReadCoverage)]


def declared_integrations(surface: Any) -> list[str]:
    """The integration ids of the pass, each once: ``integration`` then ``integrations``."""
    ids = [getattr(surface, "integration", "") or "", *(getattr(surface, "integrations", None) or [])]
    return list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))


async def _reader_of(db: AsyncSession, integration_id: str) -> SurfaceReader | str:
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return f"the attack surface provider {integration_id!r} is not an integration id"
    if integration is None:
        return f"the attack surface integration {integration_id} no longer exists"
    build = READERS.get(integration.provider)
    if build is None:
        why = NOT_SUPPORTED.get(integration.provider)
        return f"{integration.provider} has no attack surface pass" + (f": {why}" if why else " yet")
    owner = str(integration.user_id) if integration.user_id else None
    token = await _get_token(db, integration_id, integration.provider, user_id=owner, integ=integration)
    if not token:
        return f"no credential could be resolved for the {integration.provider} attack surface integration"
    reader: SurfaceReader = build(str(token).strip())
    return reader


async def reader_for(db: AsyncSession, profile: Any) -> SurfaceReader | str:
    """The reader of the declared provider integrations, or the reason there is none.

    The credential is each integration owner's, as the CTEM ticketing sync does:
    the integration was declared by someone holding the profile edit right, and
    the token only reads the outside view of the owned domains and ranges. A
    declared integration that cannot be read is skipped with its reason logged;
    the pass runs on the others.
    """
    ids = declared_integrations(getattr(profile, "attack_surface", None))
    if not ids:
        return "no attack surface provider is declared in the profile"
    readers: list[SurfaceReader] = []
    reasons: list[str] = []
    for integration_id in ids:
        reader = await _reader_of(db, integration_id)
        if isinstance(reader, str):
            reasons.append(reader)
        else:
            readers.append(reader)
    if not readers:
        return "; ".join(reasons)
    for reason in reasons:
        logger.warning("CTEM attack surface pass: an integration is skipped: %s", reason)
    return readers[0] if len(readers) == 1 else MergedSurfaceReader(readers)


# ── the schedule ────────────────────────────────────────────────────────


_CADENCE_SLOT_KEY = "ctem:attack-surface:pass"


async def pass_due(cadence_hours: int) -> bool:
    """Take the pass slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_CADENCE_SLOT_KEY, "1", nx=True, ex=max(1, cadence_hours) * 3600))
    except Exception:  # no Redis: the pass runs; it is idempotent (signals dedupe on their key)
        return True


async def release_pass_slot() -> None:
    """Give the slot back at once (the purge resync runs the pass now, whatever the backoff)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(_CADENCE_SLOT_KEY)
    except Exception:  # no Redis: there is no slot to give back
        logger.debug("CTEM attack surface pass slot not released: Redis unavailable")


#: The consecutive passes that did not complete, and the retry backoff they set (#2613):
#: 5 minutes after the first, doubling, never past the cadence window.
_FAILURES_KEY = "ctem:attack-surface:failures"
_BACKOFF_FIRST_SECONDS = 300


def backoff_seconds(failures: int, cadence_hours: int) -> int:
    """The wait before the next try after *failures* passes in a row did not complete."""
    step: int = _BACKOFF_FIRST_SECONDS * (1 << max(0, min(failures, 20) - 1))
    return max(1, min(step, max(1, cadence_hours) * 3600))


async def back_off_pass_slot(cadence_hours: int) -> int:
    """Keep the slot for a backoff after a pass that did not complete, so the next ticks do
    not retry it every minute (and spend provider credits on the same failure). Answers the
    seconds kept (0 when Redis is unavailable: the next tick retries)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        failures = int(await client.incr(_FAILURES_KEY) or 1)
        await client.expire(_FAILURES_KEY, max(1, cadence_hours) * 3600 * 2)
        wait = backoff_seconds(failures, cadence_hours)
        await client.set(_CADENCE_SLOT_KEY, "1", ex=wait)
        return wait
    except Exception:  # no Redis: nothing to keep, the next tick retries
        logger.debug("CTEM attack surface pass backoff not kept: Redis unavailable")
        return 0


async def _clear_failures() -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(_FAILURES_KEY)
    except Exception:  # no Redis: no count to clear
        logger.debug("CTEM attack surface pass failure count not cleared: Redis unavailable")


async def scheduled_pass(db: AsyncSession) -> dict[str, Any] | None:
    """The tick's pass on the primary organization when its profile turned it on; ``None`` when off."""
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    primary = await get_primary(db)
    if primary is None:
        return None
    _row, profile = await org_context.current_profile(db, primary.id)  # assets from the records (#1543)
    surface = profile.attack_surface
    if not surface.enabled or not (profile.owned_domains or profile.address_ranges):
        return None
    if not await pass_due(surface.cadence_hours):
        return None
    from app.services import ctem_pass_runs

    # #3059: a start marker, then the end outcome with its timing and these settings.
    return await ctem_pass_runs.track(
        "attack_surface",
        ctem_pass_runs.attack_surface_settings(profile),
        _run_due_pass(db, primary.id, profile),
    )


async def _run_due_pass(db: AsyncSession, organization_id: uuid.UUID, profile: Any) -> dict[str, Any]:
    """The pass once its slot is taken: read, diff, record, commit (:func:`scheduled_pass`)."""
    from app.services import ctem_case_loop

    surface = profile.attack_surface
    completed = False
    try:
        reader = await reader_for(db, profile)
        if isinstance(reader, str):
            logger.info("CTEM attack surface pass skipped: %s", reader)
            return {"skipped": reader}
        try:
            result = await run_pass(db, organization_id=organization_id, profile=profile, reader=reader)
        except SurfaceReadError as exc:
            await db.rollback()
            logger.warning("CTEM attack surface pass: provider read failed: %s", exc)
            return {"skipped": str(exc)}
        await db.commit()
        completed = True
    finally:
        # A committed pass keeps the slot for the cadence window; a skipped or failed
        # pass (no credential yet, a provider 5xx or rate limit) keeps it for a growing
        # backoff instead, so it is retried in minutes, not at every tick (#2613).
        if not completed:
            wait = await back_off_pass_slot(surface.cadence_hours)
            logger.info("CTEM attack surface pass did not complete: next try in %s s", wait)
    await _clear_failures()
    await ctem_case_loop.publish_pending(result["pending"])
    counts: dict[str, Any] = result["counts"]
    return counts
