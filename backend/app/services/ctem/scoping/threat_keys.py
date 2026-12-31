# SPDX-License-Identifier: Apache-2.0

"""The keys of OpenCTI threats."""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.scoping import pending_events, scope_gate

#: #5088: a bare threat key on an OpenCTI id (``<kind>:threat/<id>``), never written since: the fold rewrites it.
BARE_OPENCTI_THREAT_KEY = re.compile(
    r"^(?P<kind>[a-z_]+):threat/(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
)


def normalized_threat_key(key: object) -> str:
    """*key* with a bare ``<kind>:threat/<OpenCTI id>`` written ``<kind>:threat/opencti:<id>`` (pure, #5088)."""
    text_ = str(key or "")
    match = BARE_OPENCTI_THREAT_KEY.match(text_.strip().lower())
    return f"{match['kind']}:threat/opencti:{match['id']}" if match else text_


#: #4953: the OpenCTI types of a threat object (the relevant_threat listener's types), keyed on their internal id.
OPENCTI_THREAT_TYPES = frozenset({"intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"})


def opencti_threat_key(signal: Any, kind: str) -> str:
    """#4953: the case key of an OpenCTI threat object on its internal id, ``""`` for any other signal (pure).

    The signal's ``source_external_id`` is the OpenCTI internal id (#2505), which a rename, a
    merge or a delivery under another alias keeps; its name is not. An indicator sighting is
    not a threat object (its external id is the sighting's own) and keeps its subject key.
    """
    if getattr(signal, "subject_kind", None) != "threat":
        return ""
    desk = pir_desk_threat_id(signal)
    # #7522: the hits of a hunt name their threat whatever integration their rows were read in.
    if not desk and str(getattr(signal, "source_provider", "") or "").lower() != "opencti":
        return ""
    evidence = getattr(signal, "evidence", None)
    stix_type = str(evidence.get("stix_type") or "").lower() if isinstance(evidence, dict) else ""
    # #6138: a PIR desk hunt or hits signal keys on the threat it names, whatever its source external id
    # holds (the desk may fill it with the report it read); any other signal keys on its source external id.
    internal = desk or str(getattr(signal, "source_external_id", "") or "").strip()
    if (stix_type not in OPENCTI_THREAT_TYPES and not desk) or not internal:
        return ""
    return pending_events.bounded_key(f"{kind}:threat/opencti:{internal.lower()}")


def pir_desk_threat_id(signal: Any) -> str:
    """The OpenCTI id of the threat a PIR desk hunt or hits signal names, ``""`` for any other signal (pure).

    #4968: a hunt signal names it in its dedupe key (``pir-desk:hunt:`` then the id); #5178: a hits
    signal's dedupe key names the rule and its subject is the threat's id.
    """
    dedupe = str(getattr(signal, "dedupe_key", "") or "").strip()
    provider, subject_kind = getattr(signal, "source_provider", ""), getattr(signal, "subject_kind", None)
    if scope_gate.pir_desk_hunt(provider, subject_kind, dedupe):
        return dedupe[len(scope_gate.PIR_DESK_HUNT_PREFIX) :].strip()
    if scope_gate.pir_desk_hits(subject_kind, dedupe):
        return str(getattr(signal, "subject_ref", "") or "").strip()
    return ""


def opencti_source_aliases(signal: Any, kind: str) -> list[str]:
    """#6138: the threat key a PIR desk signal's source external id spelled before, when it names another object.

    A hunt or hits signal that carried the report it was read from as its source external id opened its
    case on that report's key; the signal now keys on its threat, and the former key is an alias so that
    open case is joined (and gets the threat key) instead of a second case opening.
    """
    desk = pir_desk_threat_id(signal)
    source = str(getattr(signal, "source_external_id", "") or "").strip()
    if not desk or not source or source.lower() == desk.lower():
        return []
    return [pending_events.bounded_key(f"{kind}:threat/opencti:{source.lower()}")]
