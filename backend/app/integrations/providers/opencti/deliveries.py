# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI webhook deliveries as CTEM signals: a STIX object, a relationship or a sighting, a PIR playbook event.

``ctem_signal_listeners`` holds the table of the events and records; this module reads the payload.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.deliveries import SourceDeliveries

from .cvss import opencti_cvss

if TYPE_CHECKING:
    from app.services.ctem.signals.listener import Listener


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def stix_object(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return "", {}
    kind = _text(data.get("type")).lower()
    if kind == "relationship":
        kind = f"relationship:{_text(data.get('relationship_type')).lower()}"
    return kind, data


#: The OpenCTI extension of a stream event's STIX object, which carries the platform's internal id.
OPENCTI_EXTENSION = "extension-definition--ea279b3e-5c71-4632-ac08-831c66a786ba"


def opencti_internal_id(data: Mapping[str, Any]) -> str:
    """#2505: the OpenCTI internal id of a delivered object, its STIX ``id`` when the extension is absent.

    The STIX id is the object's current ``standard_id``, which changes when the entity
    is renamed to another spelling or merged; the internal id stays, so a signal keyed
    on it is the same signal across those changes.
    """
    extensions = data.get("extensions")
    extension = extensions.get(OPENCTI_EXTENSION) if isinstance(extensions, Mapping) else None
    internal = _text(extension.get("id")) if isinstance(extension, Mapping) else ""
    return internal or _text(data.get("id"))


def targeting_incident(data: Mapping[str, Any]) -> tuple[str, str] | None:
    """#7464: ``(OpenCTI id, name)`` of the incident a delivered ``targets`` relationship starts from.

    ``None`` when it starts from something else (a campaign, an intrusion set). The extension carries the
    incident's internal id and name; its STIX id stands in for an id the extension lacks.
    """
    extensions = data.get("extensions")
    extension = extensions.get(OPENCTI_EXTENSION) if isinstance(extensions, Mapping) else None
    extension = extension if isinstance(extension, Mapping) else {}
    stix_id = _text(data.get("source_ref"))
    if _text(extension.get("source_type")).lower() != "incident" and not stix_id.startswith("incident--"):
        return None
    found = _text(extension.get("source_ref")) or stix_id
    return (found, _text(extension.get("source_value"))) if found else None


def organization_event(payload: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """#7464: ``(kind, OpenCTI id, name)`` of the report or incident a delivery is about, ``None`` for anything else.

    An incident names an organization through its ``targets`` relationship: the event is the incident.
    """
    kind, data = stix_object(payload)
    if kind == "relationship:targets":
        incident = targeting_incident(data)
        return ("incident", *incident) if incident else None
    if kind not in ("report", "incident"):
        return None
    return kind, opencti_internal_id(data), _text(data.get("name"))


def _target_value(kind: str, data: Mapping[str, Any]) -> str:
    """#2524: the name OpenCTI gives the target of a relationship or sighting, ``""`` when absent.

    The OpenCTI extension names it (``target_value``, ``sighting_of_value`` for a
    sighting), symmetric to the ``source_value`` ``trigger_rules.source_name`` reads.
    """
    field = "sighting_of_value" if kind == "sighting" else "target_value"
    extensions = data.get("extensions")
    found = ""
    if isinstance(extensions, Mapping):
        found = next(
            (_text(v.get(field)) for v in extensions.values() if isinstance(v, Mapping) and _text(v.get(field))), ""
        )
    return found or _text(data.get(field))


def _target_subject(kind: str, data: Mapping[str, Any], payload: Mapping[str, Any], target: str) -> tuple[str, str]:
    """#2524: the subject name of a relationship or sighting to a vulnerability, and its CVE.

    The target's value (its CVE id for a vulnerability), else the CVE id the event
    message names, else the target's STIX id when nothing else exists, so the same
    CVE delivered as an object and as a relationship lands on one subject.
    """
    value = _target_value(kind, data)
    meta = payload.get("_opencti_event")
    message = _text(meta.get("message")) if isinstance(meta, Mapping) else ""
    cve = listeners.first_cve(value) or listeners.first_cve(message)
    return (value or cve or target)[:300], cve


def _stix_ids(data: Mapping[str, Any], evidence: dict[str, Any]) -> None:
    """#2505: the STIX id and the earlier STIX ids of the object into *evidence*, for display only."""
    stix_id = _text(data.get("id"))
    if stix_id:
        evidence["stix_id"] = stix_id
    earlier = [s.strip()[:200] for s in data.get("x_opencti_stix_ids") or [] if isinstance(s, str) and s.strip()]
    if earlier:
        evidence["stix_ids"] = earlier[:20]


#: Where an OpenCTI account or address observable carries the identity, first found wins.
_IDENTITY_KEYS = ("value", "account_login", "user_id", "display_name")


def _identity_signal(kind: str, data: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """CTEM-29: a leaked identity (an email address or a user account) as a path 10 signal.

    Kept only when the identity carries a domain (``name@domain``): the scope gate
    reads it against the profile's owned domains. The account's disabled flag is
    carried so a disabled account is closed "not exposed"; a credential value is
    never read from the delivery.
    """
    ref = next((_text(data.get(k)).lower() for k in _IDENTITY_KEYS if "@" in _text(data.get(k))), "")
    if not ref:
        return None
    evidence: dict[str, Any] = {"event": _text(payload.get("type")), "stix_type": kind}
    if isinstance(data.get("is_disabled"), bool):
        evidence["account_disabled"] = data["is_disabled"]
    meta = payload.get("_opencti_event")
    if isinstance(meta, dict) and _text(meta.get("message")):
        evidence["message"] = _text(meta.get("message"))[:500]
    _stix_ids(data, evidence)
    return {"external_id": opencti_internal_id(data) or None, "ref": ref, "label": ref, "evidence": evidence}


def signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal fields of a delivery *row* matches, ``None`` when it does not (pure)."""
    kind, data = stix_object(payload)
    if kind == "sighting" and _text(data.get("sighting_of_ref")).startswith("indicator--"):
        # #2436: a sighting of an indicator is a threat seen in your data, not a vulnerability's.
        kind = "sighting:indicator"
    if row.object_types and kind not in row.object_types:
        return None
    if row.subject_kind == "identity":
        return _identity_signal(kind, data, payload)
    external_id = opencti_internal_id(data)
    if kind == "sighting:indicator":
        return _indicator_sighting_signal(external_id, data, payload)
    if kind.startswith("relationship:") or kind == "sighting":
        target = _text(data.get("sighting_of_ref" if kind == "sighting" else "target_ref"))
        if not target.startswith("vulnerability--"):
            return None
        ref, cve = _target_subject(kind, data, payload, target)
        label = ref if ref != target else None
    else:
        target, cve = "", ""
        ref = _text(data.get("name")) or external_id
        label = _text(data.get("name")) or None
    if not ref:
        return None
    evidence: dict[str, Any] = {"event": _text(payload.get("type")), "stix_type": kind}
    if target:
        # #2524: the target's STIX id stays in evidence; its CVE goes where signal_cve_ids reads it.
        evidence["target_ref"] = target
        if cve:
            evidence["cve"] = cve
    for key in ("x_opencti_epss_score", "x_opencti_cisa_kev", "source_ref"):
        if data.get(key) not in (None, ""):
            evidence[key.removeprefix("x_opencti_")] = data[key]
    if kind == "vulnerability" and not listeners.first_cve(ref):
        # #7333: a vulnerability another catalogue names carries its CVE ids among its aliases.
        cves = [name.upper() for name in threat_aliases(data) if listeners.first_cve(name) == name.upper()]
        if cves:
            evidence["cves"] = cves
    if row.subject_kind == "threat":
        # #4953: the other names of the threat, so an open case keyed on one of them is still joined.
        names = threat_aliases(data)
        if names:
            evidence[THREAT_ALIASES_EVIDENCE] = names
    # #4442: the effective CVSS of the vulnerability (v4, then v3, then v2; 0 is no score) and its version.
    cvss = opencti_cvss(data)
    if cvss.score is not None:
        evidence["cvss_base_score"] = cvss.score
        evidence["cvss_version"] = cvss.version
    cpes = _cpes_of(data)
    if cpes:
        # #1432: the CPEs a vulnerability names, so the scope gate resolves it to a shipped product.
        evidence["cpe"] = cpes
    if kind.startswith("relationship:"):
        # CTEM-08: the software or asset the relationship starts from, so the scope
        # gate resolves the signal to the software product it names.
        from app.services.ctem.assets.primary_assets import is_placeholder_software
        from app.services.ctem.scoping.trigger_rules import source_name

        source = source_name(payload)
        if source and is_placeholder_software(source):
            # #4514: a Software named ``n/a n/a (n/a)`` (a CVE record with no vendor, product or version)
            # names no product: no software evidence, and one signal per CVE, never grouped through the
            # placeholder Software every such relationship starts from (its STIX id is dropped too).
            evidence.pop("source_ref", None)
            subject = cve.upper() if cve else target
            if subject:
                from app.services.ctem.signals.signals import default_dedupe_key

                dedupe = default_dedupe_key(row.trigger_path, "opencti", subject, "", "")
                # #6301: the placeholder and the real products of one CVE share this key, so the inbox may
                # fold real deliveries into a placeholder one: their versions and products are kept.
                _fold_versions(evidence, payload)
                pirs = pir_matches(data, payload)
                if pirs:
                    evidence["pir"] = pirs
                return _relationship_fields(external_id, ref, label, evidence, data, payload, dedupe)
        elif source:
            evidence["software"] = [source]
            # #3162: OpenCTI relates a CVE to one Software entity per affected version (``google chrome
            # 4.0.249.14 has CVE-...``, 1,900 of them for one CVE): the versions are merged into the
            # signal's evidence and counted, never one signal per relationship.
            # #6301: a vendor listing one Software per hardware SKU made one signal per (CVE, family), 127 for
            # one CVE: the signal is keyed on the CVE alone, every other product is a sighting whose family
            # merge_evidence adds to the ``software`` list the scope gate decides on.
            from app.services.ctem.assets.primary_assets import software_family
            from app.services.ctem.signals.signals import SOFTWARE_VERSIONS_EVIDENCE, default_dedupe_key

            family = software_family(source)
            # #3188: a delivery naming no CVE id (no target_value, a message without it) is keyed on the
            # vulnerability's STIX id, never on the relationship's own id (one signal per version).
            subject = cve.upper() if cve else target
            if family and subject and family != source.strip().lower():
                evidence["software"] = [family]
                evidence[SOFTWARE_VERSIONS_EVIDENCE] = [source[:200]]
            if family and subject:
                dedupe = default_dedupe_key(row.trigger_path, "opencti", subject, "", "")
                # #4888: the versions of the deliveries the signal inbox folded into this one.
                _fold_versions(evidence, payload)
                pirs = pir_matches(data, payload)
                if pirs:
                    evidence["pir"] = pirs
                return _relationship_fields(external_id, ref, label, evidence, data, payload, dedupe)
    pirs = pir_matches(data, payload)
    if pirs:
        evidence["pir"] = pirs
    meta = payload.get("_opencti_event")
    if isinstance(meta, dict) and _text(meta.get("message")):
        evidence["message"] = _text(meta.get("message"))[:500]
    if _text(payload.get("type")).lower() == "update":
        # #4953: what the update changed, read from the whole message (the stored one is cut at 500).
        changes = opencti_changes(meta.get("message") if isinstance(meta, dict) else None)
        if changes:
            evidence[CHANGES_EVIDENCE] = changes
    _stix_ids(data, evidence)
    return {"external_id": external_id or None, "ref": ref, "label": label, "evidence": evidence}


#: #4953: the evidence key of a threat's other names (``aliases``, ``x_opencti_aliases``), at most 20.
THREAT_ALIASES_EVIDENCE = "threat_aliases"


def threat_aliases(data: Mapping[str, Any]) -> list[str]:
    """#4953: the alias names an OpenCTI threat object carries, deduplicated case-insensitively (pure)."""
    names: list[str] = []
    seen: set[str] = set()
    for key in ("aliases", "x_opencti_aliases", "x_mitre_aliases"):
        values = data.get(key)
        for value in values if isinstance(values, list) else ():
            name = _text(value)[:200]
            if name and name.lower() not in seen:
                seen.add(name.lower())
                names.append(name)
    return names[:20]


#: #4953: the evidence key of what an OpenCTI ``update`` delivery changed: ``[{action, field, value}]``.
CHANGES_EVIDENCE = "changes"
#: #4953: at most this many changes are kept, each value cut to :data:`CHANGE_VALUE_MAX` characters.
MAX_CHANGES = 10
CHANGE_VALUE_MAX = 200
#: #4953: one change clause of an OpenCTI update message (``adds `Windows` in `Targets```), the form
#: OpenCTI's ``generateMessageFromChanges`` writes; several are joined by `` - ``.
_CHANGE_CLAUSE = re.compile(r"\b(adds|removes|replaces)\s+`([^`]*)`\s+in\s+`([^`]+)`", re.IGNORECASE)


def opencti_changes(message: object) -> list[dict[str, str]]:
    """#4953: the changes an OpenCTI update message names, ``[]`` when it names none (pure).

    OpenCTI's webhook carries the object after the update and a message; the message of an
    update ends with the change clauses (``replaces `x` in `Description```, ``adds `y` in
    `Uses```). A count-only message (``Update 1 elements``) names no field and yields ``[]``.
    """
    if not isinstance(message, str):
        return []
    changes: list[dict[str, str]] = []
    for action, value, field in _CHANGE_CLAUSE.findall(message):
        change = {"action": action.lower(), "field": field.strip()[:100], "value": value.strip()[:CHANGE_VALUE_MAX]}
        if change not in changes:
            changes.append(change)
        if len(changes) >= MAX_CHANGES:
            break
    return changes


def _relationship_fields(
    external_id: str,
    ref: str,
    label: str | None,
    evidence: dict[str, Any],
    data: Mapping[str, Any],
    payload: Mapping[str, Any],
    dedupe_key: str,
) -> dict[str, Any]:
    """#3162: the fields of a software ``has`` relationship to a CVE, keyed on (CVE, product family)."""
    meta = payload.get("_opencti_event")
    if isinstance(meta, dict) and _text(meta.get("message")):
        evidence["message"] = _text(meta.get("message"))[:500]
    _stix_ids(data, evidence)
    return {
        "external_id": external_id or None,
        "ref": ref,
        "label": label,
        "evidence": evidence,
        "dedupe_key": dedupe_key,
    }


def _fold_versions(evidence: dict[str, Any], payload: Mapping[str, Any]) -> None:
    """#4888: the software versions the inbox folded into this delivery, merged into *evidence*.

    The delivery's own version first, then the folded ones, the first
    :data:`~app.services.ctem.signals.signals.SOFTWARE_VERSIONS_KEPT` kept; ``software_versions_total`` counts
    the delivery's own version and every folded one, so the signal reads as if each had recorded.
    """
    folded = payload.get(listeners.FOLDED_VERSIONS_KEY)
    if not isinstance(folded, Mapping):
        return
    from app.services.ctem.signals.signals import (
        SOFTWARE_VERSIONS_EVIDENCE,
        SOFTWARE_VERSIONS_KEPT,
        SOFTWARE_VERSIONS_TOTAL_EVIDENCE,
    )

    own = [v for v in evidence.get(SOFTWARE_VERSIONS_EVIDENCE) or [] if isinstance(v, str) and v]
    kept = list(own)
    for value in folded.get("versions") or []:
        if isinstance(value, str) and value and value not in kept:
            kept.append(value[:200])
    total = folded.get("total")
    total = total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else 0
    if kept:
        evidence[SOFTWARE_VERSIONS_EVIDENCE] = kept[:SOFTWARE_VERSIONS_KEPT]
        evidence[SOFTWARE_VERSIONS_TOTAL_EVIDENCE] = max(len(own) + total, len(evidence[SOFTWARE_VERSIONS_EVIDENCE]))
    carried = [p for p in folded.get("products") or [] if isinstance(p, str) and p]
    _fold_products(evidence, [*carried, *(listeners.folded_product(v) for v in kept)])


def _fold_products(evidence: dict[str, Any], families: list[str]) -> None:
    """#6301: the product family of every folded delivery added to the ``software`` list of *evidence*.

    The inbox folds every ``has`` delivery of one CVE (one signal per CVE), so the folded deliveries may
    name other products: each family joins the list the scope gate decides on, distinct, own first. The
    inbox carries the families themselves (``products`` of ``FOLDED_VERSIONS_KEY``), so a product
    folded past the versions kept is never lost; the families of the kept versions are added for a
    payload folded before ``products`` existed.
    """
    from app.services.ctem.signals.signals import SOFTWARE_PRODUCTS_KEPT

    products = [v for v in evidence.get("software") or [] if isinstance(v, str) and v]
    seen = {v.casefold() for v in products}
    for family in families:
        if family and family.casefold() not in seen:
            seen.add(family.casefold())
            products.append(family[:200])
    if products:
        evidence["software"] = products[:SOFTWARE_PRODUCTS_KEPT]


def software_fold(event_key: str, payload: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """#4888: the signal key, the own version and the own product of an OpenCTI software ``has`` delivery.

    ``None`` for any other delivery. The product (#6301) is the family the delivery records in its
    ``software`` evidence, lower-cased, ``""`` for a placeholder Software: a Software naming no version
    (one Software per hardware SKU) still brings its product to the fold.

    The key is the dedupe key :func:`signal` records the delivery under (the CVE alone since
    #6301, whatever the product; ``CVE|family`` before), so the signal inbox folds every delivery of one
    signal before the scope gate instead of recording each. The version is ``""`` when the delivery
    names none (a placeholder Software, a family named without a version). Pure: no inventory is
    read, so a delivery is never dropped because the product is not installed today.
    """
    kind, _data = stix_object(payload)
    if not kind.startswith("relationship:") or payload.get("xtm_source") == "pir_playbook":
        return None
    plain = {key: value for key, value in payload.items() if key != listeners.FOLDED_VERSIONS_KEY}
    found = listeners.match("opencti", event_key, plain)
    if found is None:
        return None
    fields = found[1]
    dedupe = fields.get("dedupe_key")
    if not isinstance(dedupe, str) or not dedupe:
        return None
    from app.services.ctem.signals.signals import SOFTWARE_VERSIONS_EVIDENCE

    evidence = fields.get("evidence")
    versions = evidence.get(SOFTWARE_VERSIONS_EVIDENCE) if isinstance(evidence, Mapping) else None
    own = versions[0] if isinstance(versions, list) and versions and isinstance(versions[0], str) else ""
    named = evidence.get("software") if isinstance(evidence, Mapping) else None
    product = named[0] if isinstance(named, list) and named and isinstance(named[0], str) else ""
    return dedupe, own, product.strip().lower()[:200]


def _indicator_sighting_signal(
    external_id: str, data: Mapping[str, Any], payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    """#2436: an indicator sighted in the organization's data as a path 2 signal (inside lens).

    The subject is the sighted indicator (its STIX id); the sighting's own id is the dedupe
    key, so each sighting records once. Where it was seen (``where_sighted_refs``) and how often
    go to the evidence; the scope gate resolves the places to the organization's assets.
    """
    target = _text(data.get("sighting_of_ref"))
    if not target or not external_id:
        return None
    evidence: dict[str, Any] = {"event": _text(payload.get("type")), "stix_type": "sighting", "indicator": target}
    where = [w.strip()[:200] for w in data.get("where_sighted_refs") or [] if isinstance(w, str) and w.strip()]
    if where:
        evidence["where_sighted"] = where[:20]
    count = data.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        evidence["count"] = count
    for key in ("first_seen", "last_seen"):
        if _text(data.get(key)):
            evidence[key] = _text(data.get(key))
    meta = payload.get("_opencti_event")
    label = None
    if isinstance(meta, dict) and _text(meta.get("message")):
        evidence["message"] = _text(meta.get("message"))[:500]
        label = evidence["message"][:300]
    _stix_ids(data, evidence)
    return {"external_id": external_id, "ref": target, "label": label, "evidence": evidence}


#: The fields of an OpenCTI object that may carry CPE strings (#1432), read when present.
_CPE_FIELDS: tuple[str, ...] = ("x_opencti_cpe", "x_opencti_cpes", "cpe", "cpes")


def _cpes_of(data: Mapping[str, Any]) -> list[str]:
    """The CPE strings an object carries in :data:`_CPE_FIELDS`, each once (at most 20)."""
    found: list[str] = []
    for key in _CPE_FIELDS:
        value = data.get(key)
        values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        found += [v.strip()[:300] for v in values if isinstance(v, str) and v.strip().lower().startswith("cpe:")]
    return list(dict.fromkeys(found))[:20]


def pir_matches(data: Mapping[str, Any], payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """CTEM-05: the PIRs an OpenCTI entity is flagged in, as ``[{pir_id, score_at_delivery}]``.

    Read from ``pir_information`` in the entity's OpenCTI extension, which a
    delivery of the provisioned PIR playbook carries (``xtm_source``
    ``pir_playbook``). Ids and score only: the matched criteria and the causing
    relationship stay in OpenCTI, under its own rights model. On a score change
    OpenCTI delivers the entity before its PIR information is rewritten, so the
    score is the one at delivery, possibly the previous one: the fleet reads the
    live score from OpenCTI before acting on it.
    """
    if payload.get("xtm_source") != "pir_playbook":
        return []
    extensions = data.get("extensions")
    found: list[dict[str, Any]] = []
    for ext in extensions.values() if isinstance(extensions, dict) else []:
        info = ext.get("pir_information") if isinstance(ext, dict) else None
        for item in info if isinstance(info, list) else []:
            pir_id = _text(item.get("pir_id")) if isinstance(item, dict) else ""
            score = item.get("pir_score") if isinstance(item, dict) else None
            if pir_id and isinstance(score, int | float) and not isinstance(score, bool):
                found.append({"pir_id": pir_id, "score_at_delivery": score})
    return sorted(found, key=lambda p: p["pir_id"])


DELIVERIES = SourceDeliveries(
    signal=signal,
    delivered_object=lambda payload: payload.get("data"),
    organization_event=organization_event,
)
