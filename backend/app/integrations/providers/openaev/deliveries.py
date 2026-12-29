# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV webhook deliveries as CTEM signals: the event of a finding, an asset, a scenario or a simulation.

``ctem_signal_listeners`` holds the table of the events and records; this module reads the payload. The facts of a
finding or an asset are the same whether a delivery, a listing or a resync brings it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.scoping.exposure_read import PORT_FINDING_TYPES, host_key, parse_port_value
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.deliveries import SourceDeliveries

from ._common import aev_ui_url

if TYPE_CHECKING:
    from app.services.ctem.signals.listener import Listener


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


#: #3208: the OpenAEV finding types whose value names a host, an IP or a URL (``ContractOutputType``).
_HOST_FINDING_TYPES = frozenset({"text", "ipv4", "ipv6", "port", "portscan", "computer", "asset"})
#: #3208: the OpenAEV finding types whose value is a secret: never stored, never named in a label.
_SECRET_FINDING_TYPES = frozenset({"credentials"})
#: #4557: the finding types whose value the evidence keeps: a host type, or a weakness described in words.
_VALUE_FINDING_TYPES = _HOST_FINDING_TYPES | frozenset({"vulnerability", "weakness"})
#: #4557: the facts of a finding's class the gate reads (``ctem_scope_gate.finding_class``).
FINDING_CLASS_KEYS: tuple[str, ...] = (
    "finding_observation",
    "finding_tags",
    "finding_severity",
    "finding_location_name",
    "finding_orphan",
    "finding_unlinked",
    "finding_source",
)
#: #6698: the most OpenAEV asset ids the evidence of a port finding keeps.
FINDING_ASSET_IDS_KEPT = 20
#: #3208: a DNS record type prefixing one part of a composite value (``host | A: 10.0.0.1``).
_RECORD_PREFIX = re.compile(r"^(?:a|aaaa|cname|mx|ns|ptr|txt|srv|soa)\s*:\s*", re.IGNORECASE)
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9_](?:[a-z0-9_-]{0,62})(?:\.[a-z0-9_-]{1,63})+$", re.IGNORECASE)


def finding_meta(finding: Any) -> dict[str, Any]:
    """#3208: the structured facts of a parsed OpenAEV finding the normalized event carries.

    Its type, value and the labels of the assets OpenAEV attached it to, so the signal's
    evidence names the hosts, IPs and assets the scope gate matches the inventory on. The
    value is carried for a host, IP or URL type only: a credential's value is the secret.
    """
    meta: dict[str, Any] = {}
    if finding.type:
        meta["finding_type"] = finding.type
    if finding.value and str(finding.type or "").strip().lower() in _VALUE_FINDING_TYPES:
        meta["finding_value"] = finding.value
    # #4557: what the gate classifies the finding on: passive or active, its tags, its own severity,
    # the host its location names, and whether it is linked to nothing (no asset, no inject).
    # A passive-source finding (Censys, Shodan) OpenAEV stamped no observation for is PASSIVE too.
    passive = getattr(finding, "passive", False)
    meta["finding_observation"] = (
        "PASSIVE" if passive is True else str(getattr(finding, "observation", "") or "ACTIVE").upper()
    )
    if getattr(finding, "source", ""):
        meta["finding_source"] = finding.source
    # #6867: what the loop guard reads (``delivery_is_xtm_one_authored``): a finding XTM One pushed comes back with it.
    if getattr(finding, "origin", ""):
        meta["finding_origin"] = finding.origin
    if getattr(finding, "tags", ()):
        meta["finding_tags"] = list(finding.tags)
    if getattr(finding, "severity", ""):
        meta["finding_severity"] = finding.severity
    if getattr(finding, "location_name", ""):
        meta["finding_location_name"] = finding.location_name
    if getattr(finding, "orphan", False):
        meta["finding_orphan"] = True
    elif getattr(finding, "unlinked", False):
        meta["finding_unlinked"] = True
    if finding.asset_labels:
        meta["finding_assets"] = list(finding.asset_labels)
    # #6698: a port finding is matched to a listed asset on OpenAEV's asset id, never on a name or an address.
    ids = [i for i, _n in getattr(finding, "assets", ()) if i]
    if ids and str(finding.type or "").strip().lower() in PORT_FINDING_TYPES:
        meta[listeners.FINDING_ASSET_IDS] = list(dict.fromkeys(ids))[:FINDING_ASSET_IDS_KEPT]
    # #4418: the assets of its location OpenAEV named (a GET answers their ids alone).
    named = [n for _i, n in getattr(finding, "assets", ()) if n]
    if named:
        meta["finding_asset_names"] = list(dict.fromkeys(named))
    # #4292: what a text finding is about (``discovered_hosts``), the first word of its label.
    name = str(getattr(finding, "name", "") or "").strip()
    if name:
        meta["finding_name"] = name[:300]
    return meta


def finding_label(kind: str, value: str, assets: list[str] | tuple[str, ...] = (), name: str = "") -> str:
    """#3208: ``<TYPE> <value> on <assets>``; the type is not repeated when the value starts with it.

    A secret type (a credential) is named by its type alone: its value never reaches the label.
    #4292: a ``text`` finding is named by its ``finding_name`` and the first host of its value
    (``discovered_hosts chat.example.com``), never the whole composite DNS line.
    """
    kind = kind.strip()
    if kind.lower() == "text":
        return _text_finding_label(name, value, assets)
    prefix = kind.upper()
    value = "" if kind.lower() in _SECRET_FINDING_TYPES else value.strip()
    if prefix and value.upper().startswith(prefix):
        prefix = ""
    what = " ".join(p for p in (prefix, value) if p) or "Finding"
    where = ", ".join(a for a in assets if a)
    return f"{what} on {where}" if where else what


#: #4292: the most characters of a text finding's value its label keeps when no host is found in it.
_TEXT_LABEL_VALUE_CHARS = 120


def _text_finding_label(name: str, value: str, assets: list[str] | tuple[str, ...]) -> str:
    """#4292: ``<finding_name> <first host of the value> on <assets>`` (pure).

    The first host, IP or URL of the composite value (``host | A: ip | CNAME: ...``); its first
    part, cut, when none is one; ``TEXT`` when the finding has no name.
    """
    parts = [p.strip() for p in value.split("|") if p.strip()]
    first = next((found[1] for found in map(_host_part, parts) if found), "")
    if not first and parts:
        first = parts[0][:_TEXT_LABEL_VALUE_CHARS]
    what = " ".join(p for p in (name.strip() or "TEXT", first) if p)
    where = ", ".join(a for a in assets if a and a != first)
    return f"{what} on {where}" if where else what


def _host_part(part: str) -> tuple[str, str] | None:
    """One part of a finding value as ``(evidence key, value)``: ``ips``, ``urls`` or ``hostnames``."""
    import ipaddress

    text = _RECORD_PREFIX.sub("", part.strip()).strip().rstrip(".")
    if not text or " " in text:
        return None
    if "://" in text:
        return "urls", text
    candidates = [text]
    if text.count(":") == 1:
        # ``host:port`` or ``10.0.0.1:443`` (an IPv6 address has more than one colon).
        candidates.append(text.split(":", 1)[0])
    for candidate in candidates:
        try:
            return "ips", str(ipaddress.ip_address(candidate.strip("[]")))
        except ValueError:
            pass
        if _HOSTNAME.match(candidate):
            return "hostnames", candidate.lower()
    return None


def finding_evidence(meta: Mapping[str, Any]) -> dict[str, list[str]]:
    """#3208: the scope gate's asset keys of a normalized OpenAEV finding (pure).

    A host, IP or URL value goes to ``hostnames`` / ``ips`` / ``urls`` (a composite
    ``host | A: ip`` value gives both); the attached assets to ``assets``; a ``computer``
    or ``asset`` value that is no host name is an asset name. A CVE, a credential or any
    other type names no asset by its value.
    """
    out: dict[str, list[str]] = {}
    kind = _text(meta.get("finding_type")).lower()
    value = _text(meta.get("finding_value"))
    # #6698: ``203.0.113.7:443 (http)`` names its host, whatever follows the port.
    port = parse_port_value(value) if kind in PORT_FINDING_TYPES else None
    if port is not None:
        if port["host"]:
            out[host_key(port["host"])] = [port["host"]]
    elif value and kind in _HOST_FINDING_TYPES:
        for part in value.split("|"):
            found = _host_part(part)
            if found:
                out.setdefault(found[0], []).append(found[1])
        if not out and kind in {"computer", "asset"}:
            out["assets"] = [value]
    assets = meta.get("finding_assets")
    for name in assets if isinstance(assets, list) else []:
        if _text(name):
            out.setdefault("assets", []).append(_text(name))
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


#: #4418: the evidence keys of a finding that name its asset, in the order the subject is taken from
#: after the named assets of its location: the host, IP or URL its value names, then its assets (an
#: OpenAEV asset id when OpenAEV answered no name).
FINDING_SUBJECT_KEYS: tuple[str, ...] = ("hostnames", "ips", "urls", "assets")


def finding_subject(evidence: Mapping[str, Any], named: Any = ()) -> str | None:
    """#4418: the asset an OpenAEV finding signal is about (pure).

    The first *named* asset of the finding's location, else the first host, IP or URL its value
    names, else the first asset of its evidence; ``None`` when it names none (the signal then keeps
    the finding id, which is never an asset).
    """
    for value in named if isinstance(named, list | tuple) else []:
        if _text(value):
            return _text(value)[:300]
    for key in FINDING_SUBJECT_KEYS:
        values = evidence.get(key)
        for value in values if isinstance(values, list) else []:
            text = _text(value)[:300]
            if text:
                return text
    return None


def asset_evidence(meta: Mapping[str, Any]) -> dict[str, list[str]]:
    """#3509: the scope gate's asset keys of a normalized OpenAEV asset delivery (pure).

    ``assets`` its name, ``hostnames`` its hostname, ``macs`` its MAC addresses and
    ``external_references`` its external reference (the EDR or MDM id OpenAEV was fed with).
    The IPs are never carried: an address is shared and recycled, it never names one machine.
    """
    out: dict[str, list[str]] = {}
    name = _text(meta.get("asset_name"))
    if name:
        out["assets"] = [name[:300]]
    hostname = _text(meta.get("asset_hostname"))
    if hostname:
        out["hostnames"] = [hostname.lower()[:255]]
    macs = meta.get("asset_mac_addresses")
    kept = [_text(m)[:64] for m in macs if _text(m)] if isinstance(macs, list) else []
    if kept:
        out["macs"] = list(dict.fromkeys(kept))
    reference = _text(meta.get("asset_external_reference"))
    if reference:
        out["external_references"] = [reference[:300]]
    return out


#: #5318: the evidence flag saying whether a degraded scenario's injects were read for their targets.
SCENARIO_TARGETS_READ = "scenario_targets_read"
#: #5318: the most target keys one scenario signal carries per evidence key.
SCENARIO_TARGET_KEYS_KEPT = 50


def scenario_target_evidence(meta: Mapping[str, Any]) -> dict[str, Any]:
    """#5318: the scope gate's keys of the assets and asset groups a degraded scenario targets (pure).

    Each targeted asset read (``scenario_target_assets``) gives its keys as :func:`asset_evidence`
    does; the OpenAEV asset and asset group ids are ``external_references`` (the id an OpenAEV
    asset sync stores as the row's external id), the group names ``assets``. The IPs are never
    carried. ``scenario_targets_read`` is kept when the receiver tried the read.
    """
    out: dict[str, list[str]] = {}

    def add(key: str, values: list[str]) -> None:
        merged = list(dict.fromkeys([*out.get(key, []), *(v for v in values if v)]))
        if merged:
            out[key] = merged[:SCENARIO_TARGET_KEYS_KEPT]

    targets = meta.get("scenario_target_assets")
    for facts in targets if isinstance(targets, list) else []:
        if isinstance(facts, Mapping):
            for key, values in asset_evidence(facts).items():
                add(key, values)
    for name in ("scenario_target_asset_ids", "scenario_target_group_ids"):
        ids = meta.get(name)
        add("external_references", [_text(v)[:300] for v in ids] if isinstance(ids, list) else [])
    names = meta.get("scenario_target_group_names")
    add("assets", [_text(v)[:300] for v in names] if isinstance(names, list) else [])
    result: dict[str, Any] = dict(out)
    read = meta.get(SCENARIO_TARGETS_READ)
    if isinstance(read, bool):
        result[SCENARIO_TARGETS_READ] = read
    return result


#: #4307: the OpenAEV categories that are never attack-surface drift when created: code-platform
#: objects, identities, SaaS tenants, AI targets, security platforms, container workloads, phones.
ASSET_NOT_SURFACE: frozenset[str] = frozenset(
    {
        "SOURCE_CODE",
        "IDENTITY",
        "SAAS_APPLICATION",
        "AI_TARGET",
        "SECURITY_PLATFORM",
        "CONTAINER_WORKLOAD",
        "MOBILE_DEVICE",
        "GENERIC_ASSET",
    }
)
#: #4307: addresses a label names at most.
ASSET_LABEL_IPS = 3


def _public_ips(values: object) -> list[str]:
    import ipaddress

    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        try:
            address = ipaddress.ip_address(_text(value).strip("[]"))
        except ValueError:
            continue
        if address.is_global:
            out.append(str(address))
    return list(dict.fromkeys(out))


def asset_exposure(meta: Mapping[str, Any]) -> dict[str, Any] | None:
    """#4307: the exposure facts of a created OpenAEV asset, ``None`` when it is no attack-surface drift (pure).

    Drift needs a network-reachable asset with an exposure fact: OpenAEV's internet-facing flag,
    or (an asset no agent enrolled, of a reachable category) a public address of its own. The
    address an agent reported from (``asset_seen_ip``) is its egress, never an exposure. A
    delivery whose kind was not read (no category) is not drift: no case on missing evidence.
    """
    category = _text(meta.get("asset_category")).upper()
    if not category or category in ASSET_NOT_SURFACE:
        return None
    facing = meta.get("asset_internet_facing") is True
    ips = _public_ips(meta.get("asset_ips"))
    if not facing:
        if meta.get("asset_internet_facing") is False or meta.get("asset_agent_enrolled") is True:
            return None
        if category not in listeners.ASSET_REACHABLE or not ips:
            return None
    out: dict[str, Any] = {"asset_category": category, "internet_facing": facing}
    if ips:
        out["ips"] = ips
    url = _text(meta.get("asset_url"))
    if url:
        out["urls"] = [url[:300]]
    source = _text(meta.get("asset_last_seen_source"))
    if source:
        out["seen_by"] = source[:100]
    created = _text(meta.get("asset_created_at"))
    if created:
        out["created_at"] = created[:40]
    return out


def asset_drift_label(meta: Mapping[str, Any], exposure: Mapping[str, Any]) -> str:
    """#4307: the label of an exposed created asset, composed from what was observed (pure).

    ``New internet-facing host <hostname> (<ip>) seen by OpenAEV <source>, <date>``; never
    OpenAEV's ``[asset] <name> created`` line, which the evidence keeps as ``openaev_message``.
    """
    noun = listeners.ASSET_REACHABLE.get(str(exposure.get("asset_category") or ""), "asset")
    lead = "New internet-facing" if exposure.get("internet_facing") else "New publicly addressed"
    name = _text(meta.get("asset_hostname")) or _text(meta.get("asset_name")) or _text(meta.get("resource_id"))
    label = f"{lead} {noun} {name}"
    ips = list(exposure.get("ips") or [])
    where = ", ".join(ips[:ASSET_LABEL_IPS]) or ", ".join(exposure.get("urls") or [])
    if where:
        label += f" ({where})"
    label += " seen by OpenAEV"
    if exposure.get("seen_by"):
        label += f" {exposure['seen_by']}"
    created = str(exposure.get("created_at") or "")[:10]
    if created:
        label += f", {created}"
    return label[:300]


#: #4566: an OpenAEV delivery's ``resource_type`` (lower case) as the entity type of its UI route.
_OPENAEV_UI_ENTITY = {"simulation": "exercise"}


def openaev_object_url(base_url: object, kind: object, resource_id: object) -> str:
    """#4566: the OpenAEV page of the object a delivery names, ``""`` when it has none (pure).

    OpenAEV posts its instance base as ``platform_url``, never the object: the object's page is
    built from the resource type and id (``aev_ui_url``, the legacy route without a tenant
    segment, which OpenAEV serves on the caller's default tenant). A type with no verified detail
    route has no link, never the home. A base that already names an object is kept as it is.
    """
    base = _text(base_url).rstrip("/")
    if not base.lower().startswith(("https://", "http://")):
        return ""
    if "/admin/" in base:
        return base
    entity = _text(kind).lower()
    return aev_ui_url(base, _OPENAEV_UI_ENTITY.get(entity, entity), _text(resource_id))


def signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """A provisioned OpenAEV delivery, normalized by the route into ``_openaev_event``."""
    meta = payload.get("_openaev_event")
    if not isinstance(meta, dict):
        return None
    kind = _text(meta.get("resource_type")).lower()
    assertion = kind == "scenario" and meta.get("reachability_assertion") is True
    if row.object_types and (f"{kind}:assertion" if assertion else kind) not in row.object_types:
        return None
    external_id = _text(meta.get("resource_id"))
    if not external_id:
        return None
    message = _text(meta.get("message"))[:300]
    evidence: dict[str, Any] = {"event": _text(meta.get("event_type")), "resource_type": kind}
    if assertion:
        evidence["reachability_assertion"] = True
    if message:
        evidence["message"] = message
    # #4566: the delivery's ``platform_url`` is OpenAEV's base; the link is the object's own page.
    url = openaev_object_url(meta.get("platform_url"), kind, external_id)
    if url:
        evidence["platform_url"] = url
    ref = f"openaev {kind or 'object'} {external_id}"
    if kind == "finding":
        # #3208: the finding's host, IP and assets are the keys the scope gate resolves it on.
        # #4418: the subject is the asset the finding is on, the dedupe key stays the finding id.
        finding_type = _text(meta.get("finding_type"))
        if finding_type:
            evidence["finding_type"] = finding_type[:300]
        # The value only for a host, IP or URL type (#4557: or a weakness in words): never a secret.
        if finding_type.lower() in _VALUE_FINDING_TYPES and _text(meta.get("finding_value")):
            evidence["finding_value"] = _text(meta.get("finding_value"))[:300]
        # #4557: the class facts the gate reads (observation, tags, severity, location, orphan).
        for key in FINDING_CLASS_KEYS:
            value = meta.get(key)
            if isinstance(value, list):
                kept = [_text(v)[:100] for v in value if _text(v)][:20]
                if kept:
                    evidence[key] = kept
            elif isinstance(value, bool):
                if value:
                    evidence[key] = True
            elif _text(value):
                evidence[key] = _text(value)[:300]
        # #4211: OpenAEV's generic event line, kept for the evidence; the label is composed.
        if _text(meta.get("openaev_message")):
            evidence["openaev_message"] = _text(meta.get("openaev_message"))[:300]
        # #4292: what a text finding is about (``discovered_hosts``).
        if _text(meta.get("finding_name")):
            evidence["finding_name"] = _text(meta.get("finding_name"))[:300]
        evidence.update(finding_evidence(meta))
        if finding_type.lower() in PORT_FINDING_TYPES:
            ids = meta.get(listeners.FINDING_ASSET_IDS)
            if isinstance(ids, list) and ids:
                evidence[listeners.FINDING_ASSET_IDS] = [_text(i)[:300] for i in ids if _text(i)][
                    :FINDING_ASSET_IDS_KEPT
                ]
            if _text(meta.get(listeners.FINDING_PROTOCOL)):
                evidence[listeners.FINDING_PROTOCOL] = _text(meta.get(listeners.FINDING_PROTOCOL))
        # #5242: the finding's own id keys its exposure finding row: the subject below is its asset, and two
        # ports of one host would otherwise fold into one row keyed on the host.
        evidence["source_finding_id"] = external_id[:280]
        ref = finding_subject(evidence, meta.get("finding_asset_names")) or ref
    if kind == "scenario" and not assertion:
        # #5318: a mitigation regression is about the assets the scenario's injects target, written by
        # ctem_openaev_events.stamp_scenario_targets; the dedupe key stays the scenario id.
        evidence.update(scenario_target_evidence(meta))
    if kind == "asset":
        # #3509: the asset's name, hostname, MACs and external reference, so the scope gate matches
        # the inventory row another source holds for the same machine; the dedupe key stays the id.
        evidence.update(asset_evidence(meta))
    if kind == "asset" and row.trigger_path == "surface_drift":
        # #4307: a created asset is attack-surface drift only when it is exposed; any other new
        # record (a repository, a workflow, an agent-enrolled laptop, an image) records nothing:
        # the next OpenAEV asset sync brings it into the inventory.
        exposure = asset_exposure(meta)
        if exposure is None:
            return None
        evidence.update(exposure)
        message = asset_drift_label(meta, exposure)
        if _text(meta.get("message")):
            evidence["openaev_message"] = _text(meta.get("message"))[:300]
        evidence["message"] = message
        evidence[listeners.DISPLAY_LABEL] = True
    return {
        "external_id": external_id,
        "ref": ref,
        "label": message or None,
        "evidence": evidence,
    }


DELIVERIES = SourceDeliveries(signal=signal, delivered_object=lambda payload: payload.get("_openaev_event"))
