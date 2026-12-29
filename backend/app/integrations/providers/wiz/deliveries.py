# SPDX-License-Identifier: Apache-2.0

"""The Wiz Automation Rule deliveries as CTEM signals (#3925): the fields of an issue or a finding on a cloud resource.

``ctem_signal_listeners`` holds the table of the events and records; this module reads the payload
(:mod:`.webhooks` names the object and the trigger of a delivery).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.deliveries import SourceDeliveries

from .webhooks import is_closing, trigger_type, wiz_object

if TYPE_CHECKING:
    from app.services.ctem.signals.listener import Listener


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


#: #3925: the Wiz resource keys copied to ``evidence.assets``: its graph id (the inventory row's
#: external id, ``organization_context_wiz.asset_row``), its cloud id and its name.
_RESOURCE_ASSET_KEYS = ("id", "providerUniqueId", "externalId", "name")
#: Issue fields saying the resource answers from the internet (a toxic combination with public exposure).
_EXPOSURE_WORDS = ("internet", "public", "exposed", "exposure")


def _resource(payload: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
    for value in (
        payload.get("resource"),
        body.get("resource"),
        body.get("entitySnapshot"),
        body.get("vulnerableAsset"),
    ):
        if isinstance(value, dict) and value:
            return value
    return {}


def object_id(payload: Mapping[str, Any]) -> str:
    """The id of the Wiz issue or finding a delivery is about, empty when it names none."""
    part, body = wiz_object(payload)
    if not part or part == "resource":
        return ""
    return _text(body.get("id"))


def _is_exposure(body: Mapping[str, Any]) -> bool:
    """A Wiz issue that says its resource is reachable from the internet (never a threat detection)."""
    if _text(body.get("type")).upper() == "THREAT_DETECTION":
        return False
    rule = body.get("sourceRule")
    control: Mapping[str, Any] = rule if isinstance(rule, dict) else {}
    text = " ".join(_text(v).lower() for v in (body.get("title"), body.get("name"), control.get("name")))
    return any(word in text for word in _EXPOSURE_WORDS)


def signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal fields of a delivery *row* matches, ``None`` when it does not (pure)."""
    part, body = wiz_object(payload)
    if not part or part == "resource":
        return None
    if "exposure" in row.object_types and not _is_exposure(body):
        return None
    external_id = _text(body.get("id"))
    resource = _resource(payload, body)
    resource_name = _text(resource.get("name"))
    assets = [_text(resource.get(k)) for k in _RESOURCE_ASSET_KEYS if _text(resource.get(k))]
    evidence: dict[str, Any] = {"event": f"{part}.{trigger_type(payload)}"}
    if assets:
        evidence["assets"] = list(dict.fromkeys(assets))
    for key, out in (("severity", "severity"), ("status", "status"), ("type", "type")):
        if _text(body.get(key)):
            evidence[out] = _text(body.get(key))
    for key in ("cloudPlatform", "subscriptionExternalId", "region", "type"):
        if _text(resource.get(key)):
            evidence[f"resource_{key}" if key == "type" else key] = _text(resource.get(key))
    url = _text(body.get("url") or body.get("portalUrl"))
    if url:
        evidence["url"] = url
    label: str | None
    if row.trigger_path == "new_vulnerability":
        cve = listeners.first_cve(body.get("name")) or listeners.first_cve(body.get("CVEDescription"))
        if not cve:
            return None
        evidence["cve_id"] = cve.upper()
        for key, out in (("detailedName", "package"), ("version", "installed_version")):
            if _text(body.get(key)):
                evidence[out] = _text(body.get(key))
        fixed = _text(body.get("fixedVersion"))
        if fixed:
            evidence["fixed_version"] = fixed
        ref = cve.upper()
        label = f"{cve.upper()} on {resource_name}" if resource_name else cve.upper()
    elif row.trigger_path == "credential_leak":
        # The secret is never read: its type, path and the resource only.
        for key, out in (("type", "secret_type"), ("path", "path")):
            if _text(body.get(key)):
                evidence[out] = _text(body.get(key))
        evidence.pop("type", None)
        ref = resource_name or _text(resource.get("id"))
        label = f"{_text(body.get('name')) or 'Secret'} on {ref}" if ref else None
    else:
        rule = next((r for r in (body.get("rule"), body.get("sourceRule")) if isinstance(r, dict)), {})
        # #5228: the rule (control) the issue violates keys its exposure finding, the resource stays its asset.
        if _text(rule.get("id")):
            evidence["rule_id"] = _text(rule.get("id"))[:200]
        title = _text(body.get("title") or body.get("name") or rule.get("name"))
        ref = resource_name or _text(resource.get("id"))
        label = f"{title} on {ref}" if title and ref else (title or None)
    if not ref and not external_id:
        return None
    return {
        "external_id": external_id or None,
        "ref": ref or f"wiz {part} {external_id}",
        "label": label,
        "description": description(body),
        "evidence": evidence,
    }


def description(body: Mapping[str, Any]) -> str:
    """#5951: what a Wiz issue or finding is, in Wiz's words (pure): its own description, else its rule's (or
    control's), else a vulnerability's CVE description; ``""`` when the delivery carries none."""
    rules = [r for r in (body.get("rule"), body.get("sourceRule"), body.get("control")) if isinstance(r, dict)]
    for value in (
        body.get("description"),
        *(r.get("description") for r in rules),
        body.get("CVEDescription"),
        body.get("cveDescription"),
    ):
        if text := _text(value):
            return text
    return ""


async def close(_event_key: str, payload: Mapping[str, Any], _integration_id: str | None, _replay: bool) -> None:
    """A resolved, rejected or deleted finding or issue closes the members it opened (#3925)."""
    await source_events.close_at_source("wiz", object_id(payload))


DELIVERIES = SourceDeliveries(
    signal=signal,
    # The trigger is the rule's own word: a closing one is known by its ending, never by a list.
    acts_when=is_closing,
    act=close,
    queues=lambda event_key: str(event_key or "").startswith("wiz_"),
)
