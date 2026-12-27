# SPDX-License-Identifier: Apache-2.0

"""CTEM signal listeners (#826): integration events mapped to a trigger path by a table.

:data:`LISTENERS` is the declarative table: one row per (provider, event key,
object type) that is a change in exposure, naming its trigger path, lens and
subject kind. The webhook routes hand every delivery to :func:`note_event`
after its signature check, saying whether it was verified against a
configured webhook secret; an unverified delivery records nothing (a forged
payload never plants a signal, and an unsigned storm writes no row). A
delivery no row matches is ignored, one that
matches records a signal through ``services/ctem_signals.record_signal``
(recorded by ``system``, idempotent on the source object). No model call, no
run, no quota: a signal is data the reconcile and scope gate read next.

Paths with a listener today: 1 (new vulnerability: an OpenCTI Vulnerability,
or a ``has`` relationship to one), 2 (relevant threat: an OpenCTI Intrusion
Set, Threat Actor, Campaign or Malware), 3 (code flaw: a new open Aikido
issue, an SLA breach on one, a failed CI gate, a container image scan with
issues; CTEM-25; a GitHub Dependabot alert on a repository, #1331; a GitHub
repository security advisory the organization published, path 1, #1410), 8
(mitigation regression: an OpenAEV scenario whose score degraded, CTEM-15),
10 (credential leak: an Aikido ``leaked_secret`` issue, CTEM-25; the secret
itself is never stored). The other paths enter through the agent tool and
the API until their products emit an event (design ``dev-docs/ctem-signals.md`` section 4).

An Aikido ``issue.closed`` records no signal: it closes the member of the
signals that issue opened on their case, and the last member closed resolves
the case on a provider re-scan (``ctem_case_loop.close_signal_members``). A
Dependabot alert fixed or dismissed closes its members the same way.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.integrations.providers.opencti.cvss import opencti_cvss
from app.services.ctem_case_issue_fold import SOURCE_ENTRY_EVIDENCE
from app.services.ctem_exposure_read import PORT_FINDING_TYPES, host_key, parse_port_value

if TYPE_CHECKING:
    from app.services.exposure_findings import FindingRow

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Listener:
    """One event that is a change in exposure."""

    provider: str
    #: The delivery's event key (``create``, ``issue_open_created``...); ``*`` matches any.
    event_keys: tuple[str, ...]
    #: The object type the event is about (OpenCTI STIX type); empty matches any.
    object_types: tuple[str, ...]
    trigger_path: str
    lens: str
    subject_kind: str
    #: The ``name`` of the source this row feeds when its provider has several on the path (#2436).
    source: str = ""


#: The Aikido deliveries about one issue that record (or re-sight) its signal.
#: An SLA breach re-sights the signal of the same issue: same dedupe key, ``seen_count`` + 1.
AIKIDO_ISSUE_EVENTS: tuple[str, ...] = (
    "issue_open_created",
    "issue_open_created_open_source",
    "issue_open_created_sast",
    "issue_sla_breached",
)
#: The Aikido deliveries that close the members an issue's signals hold on their case.
AIKIDO_CLOSING_EVENTS: tuple[str, ...] = ("issue_closed",)
#: #6858: an issue ignored there, and one that is no longer.
AIKIDO_IGNORING_EVENTS: tuple[str, ...] = ("issue_ignored_manual",)
AIKIDO_REOPENING_EVENTS: tuple[str, ...] = ("issue_unignored", "issue_unignored_manual")

#: The GitHub Dependabot alert deliveries that record (or re-sight) the alert's signal (#1331, slice 2).
DEPENDABOT_OPEN_EVENTS: tuple[str, ...] = (
    "dependabot_alert.created",
    "dependabot_alert.reopened",
    "dependabot_alert.auto_reopened",
    "dependabot_alert.reintroduced",
)
#: The Dependabot alert deliveries that close the members the alert's signal holds on its case.
DEPENDABOT_CLOSING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.fixed",
    "dependabot_alert.dismissed",
    "dependabot_alert.auto_dismissed",
)

#: The GitHub repository advisory deliveries that record a published advisory's signal (#1410).
#: A ``reported`` advisory (a private report still in triage) is never one: the extractor
#: also reads the advisory's own state and keeps ``published`` only.
REPOSITORY_ADVISORY_EVENTS: tuple[str, ...] = ("repository_advisory.published",)

#: The GitHub secret scanning alert deliveries that record a leaked secret's signal (#2436, path 10).
SECRET_SCANNING_OPEN_EVENTS: tuple[str, ...] = ("secret_scanning_alert.created", "secret_scanning_alert.reopened")
SECRET_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("secret_scanning_alert.resolved",)
#: The GitHub code scanning alert deliveries that record a code flaw's signal (#2436, path 3).
CODE_SCANNING_OPEN_EVENTS: tuple[str, ...] = (
    "code_scanning_alert.created",
    "code_scanning_alert.reopened",
    "code_scanning_alert.reopened_by_user",
)
CODE_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("code_scanning_alert.fixed", "code_scanning_alert.closed_by_user")
#: #4363: the GitHub deliveries that reopen an alert a closing delivery closed: its closed members reopen.
DEPENDABOT_REOPENING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.reopened",
    "dependabot_alert.auto_reopened",
    "dependabot_alert.reintroduced",
)
SCANNING_REOPENING_EVENTS: tuple[str, ...] = (
    "secret_scanning_alert.reopened",
    "code_scanning_alert.reopened",
    "code_scanning_alert.reopened_by_user",
)

#: #3925: the Wiz Automation Rule deliveries that record (or re-sight) a signal, by object
#: (``integrations/providers/wiz_webhooks.event_key``). A resolved, rejected or deleted one closes.
_WIZ_OPENING = ("created", "reopened", "updated")
WIZ_VULNERABILITY_EVENTS: tuple[str, ...] = tuple(f"wiz_vulnerability_finding_{t}" for t in _WIZ_OPENING)
WIZ_SECRET_EVENTS: tuple[str, ...] = tuple(f"wiz_secret_finding_{t}" for t in _WIZ_OPENING)
WIZ_ISSUE_EVENTS: tuple[str, ...] = tuple(f"wiz_issue_{t}" for t in _WIZ_OPENING)
WIZ_CONFIGURATION_EVENTS: tuple[str, ...] = tuple(f"wiz_configuration_finding_{t}" for t in _WIZ_OPENING)

#: The declarative table. Event keys are the ones the webhook routes compute.
LISTENERS: tuple[Listener, ...] = (
    Listener("opencti", ("create", "update"), ("vulnerability",), "new_vulnerability", "world", "vulnerability"),
    Listener("opencti", ("create",), ("relationship:has",), "new_vulnerability", "inside", "vulnerability"),
    # #2434: a sighting of a vulnerability in the organization's data (the former "Vulnerability
    # sighted" trigger); the evidence says ``stix_type: sighting``, which the fleet routes on.
    Listener("opencti", ("create",), ("sighting",), "new_vulnerability", "inside", "vulnerability"),
    Listener(
        "opencti",
        ("create", "update"),
        ("intrusion-set", "threat-actor", "threat-actor-group", "campaign", "malware"),
        "relevant_threat",
        "world",
        "threat",
    ),
    # CTEM-25: a leaked secret is a way in with no vulnerability (path 10); the row
    # comes first so an Aikido ``leaked_secret`` issue never lands on path 3.
    Listener("aikido", AIKIDO_ISSUE_EVENTS, ("leaked_secret",), "credential_leak", "world", "code"),
    Listener("aikido", AIKIDO_ISSUE_EVENTS, (), "code_flaw", "inside", "code"),
    Listener("aikido", ("ci_gate_failed", "scan_image_finished"), ("scan",), "code_flaw", "inside", "code"),
    # #1331 slice 2: a Dependabot alert on a repository synced as an asset (path 3, a
    # dependency flaw before production); the repository is the asset the case opens on.
    Listener("github", DEPENDABOT_OPEN_EVENTS, (), "code_flaw", "inside", "code"),
    # #1410: an advisory the organization published on one of its repositories is a new
    # vulnerability in a product it ships (path 1); the repository is the asset it names.
    Listener("github", REPOSITORY_ADVISORY_EVENTS, (), "new_vulnerability", "inside", "vulnerability"),
    # #2436: a secret GitHub found in a repository (path 10; the secret itself is never read) and
    # a code scanning alert (path 3), each off until an administrator switches its source on.
    Listener(
        "github",
        SECRET_SCANNING_OPEN_EVENTS,
        ("secret_scanning",),
        "credential_leak",
        "world",
        "code",
        "secret_scanning",
    ),
    Listener("github", CODE_SCANNING_OPEN_EVENTS, ("code_scanning",), "code_flaw", "inside", "code", "code_scanning"),
    # #2436: a sighting of an indicator in the organization's data is a threat seen inside.
    Listener(
        "opencti", ("create",), ("sighting:indicator",), "relevant_threat", "inside", "threat", "indicator_sighting"
    ),
    # CTEM-26: OpenAEV reports a failed reachability assertion (a target that should not answer
    # answers) as the scenario's SCORE_DEGRADATION; the receiver stamps the assertion flag
    # (ctem_openaev_events.stamp_reachability_assertion), so it is an outside-lens exposure (path 5).
    Listener("openaev", ("scenario_score_degraded",), ("scenario:assertion",), "new_exposure", "outside", "asset"),
    Listener("openaev", ("scenario_score_degraded",), ("scenario",), "mitigation_regression", "inside", "asset"),
    # CTEM-13: a finished simulation whose attack path reached a high or very high criticality
    # asset (path 4). OpenAEV names the simulation only, never the asset: the subject is the run.
    Listener("openaev", ("critical_asset_reached",), ("simulation",), "proven_exploitable", "inside", "asset"),
    # CTEM-27: OpenAEV's freshness job turned an asset STALE (unseen past the tenant's
    # threshold); the provisioned trigger filters on asset_status, so only that transition arrives.
    Listener("openaev", ("asset_stale",), ("asset",), "stale_asset", "outside", "asset"),
    # #2436: a finding OpenAEV created on an asset (path 5) and an asset an OpenAEV scan found
    # (path 7), each off until an administrator switches its source on.
    Listener("openaev", ("finding_created",), ("finding",), "new_exposure", "outside", "asset", "finding_created"),
    Listener("openaev", ("asset_created",), ("asset",), "surface_drift", "outside", "asset", "asset_created"),
    # CTEM-29: an account or an address a leak source wrote into OpenCTI (path 10, the identity
    # as subject). Only the login or address and the disabled flag are kept, never a secret.
    Listener("opencti", ("create", "update"), ("user-account", "email-addr"), "credential_leak", "world", "identity"),
    # #3925: Wiz Automation Rule deliveries, off until an administrator switches each source on.
    # An open vulnerability finding on a workload (path 1, the CVE joins OpenCTI's subject; the
    # fixed version keys an upgrade case), a secret finding (path 10, never the secret), a toxic
    # combination with internet exposure (path 5), a cloud configuration finding (path 3). A threat
    # detection issue is an incident, never an exposure: no row records it.
    Listener("wiz", WIZ_VULNERABILITY_EVENTS, (), "new_vulnerability", "inside", "vulnerability", "vulnerability"),
    Listener("wiz", WIZ_SECRET_EVENTS, (), "credential_leak", "world", "asset", "secret"),
    Listener("wiz", WIZ_ISSUE_EVENTS, ("exposure",), "new_exposure", "outside", "asset", "exposure"),
    Listener("wiz", WIZ_CONFIGURATION_EVENTS, (), "code_flaw", "inside", "asset", "configuration"),
)


def paths_with_listener() -> frozenset[str]:
    """The trigger paths at least one listener records."""
    return frozenset(row.trigger_path for row in LISTENERS)


def webhook_events(provider: str, trigger_path: str | None = None, source: str = "") -> list[str]:
    """#6860: the webhook events the listeners of *provider* read, or those of its one *source* on *trigger_path* (pure).

    The one list behind the webhook XTM One creates, the manual steps and the check of an existing one. A delivery key
    is ``<event>.<action>`` when the provider subscribes a webhook event by event; any other key names no such event.
    """
    return sorted(
        {
            key.split(".", 1)[0]
            for row in LISTENERS
            if row.provider == provider
            and (trigger_path is None or (row.trigger_path == trigger_path and row.source == source))
            for key in row.event_keys
            if "." in key
        }
    )


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _opencti_object(payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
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


#: A CVE id anywhere in a text (#2524).
_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)


def first_cve(text: object) -> str:
    """#2524: the first CVE id *text* names, upper case, ``""`` when none."""
    found = _CVE.search(text) if isinstance(text, str) else None
    return found.group(0).upper() if found else ""


def _target_value(kind: str, data: Mapping[str, Any]) -> str:
    """#2524: the name OpenCTI gives the target of a relationship or sighting, ``""`` when absent.

    The OpenCTI extension names it (``target_value``, ``sighting_of_value`` for a
    sighting), symmetric to the ``source_value`` ``ctem_trigger_rules.source_name`` reads.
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
    cve = first_cve(value) or first_cve(message)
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


def _opencti_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    kind, data = _opencti_object(payload)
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
        from app.services.ctem_primary_assets import is_placeholder_software
        from app.services.ctem_trigger_rules import source_name

        source = source_name(payload)
        if source and is_placeholder_software(source):
            # #4514: a Software named ``n/a n/a (n/a)`` (a CVE record with no vendor, product or version)
            # names no product: no software evidence, and one signal per CVE, never grouped through the
            # placeholder Software every such relationship starts from (its STIX id is dropped too).
            evidence.pop("source_ref", None)
            subject = cve.upper() if cve else target
            if subject:
                from app.services.ctem_signals import default_dedupe_key

                dedupe = default_dedupe_key(row.trigger_path, "opencti", subject, "", "")
                # #6301: the placeholder and the real products of one CVE share this key, so the inbox may
                # fold real deliveries into a placeholder one: their versions and products are kept.
                _fold_versions(evidence, payload)
                pirs = _pir_matches(data, payload)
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
            from app.services.ctem_primary_assets import software_family
            from app.services.ctem_signals import SOFTWARE_VERSIONS_EVIDENCE, default_dedupe_key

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
                pirs = _pir_matches(data, payload)
                if pirs:
                    evidence["pir"] = pirs
                return _relationship_fields(external_id, ref, label, evidence, data, payload, dedupe)
    pirs = _pir_matches(data, payload)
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


#: #4888: the payload key under which the signal inbox writes what it folded into a software ``has`` delivery:
#: ``{"versions": [...], "products": [...], "total": N}``, the versions of the folded deliveries (the first
#: ones), the distinct product families of every folded delivery (#6301) and how many deliveries.
FOLDED_VERSIONS_KEY = "_xtm_folded_versions"


def folded_product(version: str) -> str:
    """#6301: the product family a folded software version names (the lower-cased value when no family)."""
    from app.services.ctem_primary_assets import software_family

    return (software_family(version) or version.strip().lower())[:200]


def _fold_versions(evidence: dict[str, Any], payload: Mapping[str, Any]) -> None:
    """#4888: the software versions the inbox folded into this delivery, merged into *evidence*.

    The delivery's own version first, then the folded ones, the first
    :data:`~app.services.ctem_signals.SOFTWARE_VERSIONS_KEPT` kept; ``software_versions_total`` counts
    the delivery's own version and every folded one, so the signal reads as if each had recorded.
    """
    folded = payload.get(FOLDED_VERSIONS_KEY)
    if not isinstance(folded, Mapping):
        return
    from app.services.ctem_signals import (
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
    _fold_products(evidence, [*carried, *(folded_product(v) for v in kept)])


def _fold_products(evidence: dict[str, Any], families: list[str]) -> None:
    """#6301: the product family of every folded delivery added to the ``software`` list of *evidence*.

    The inbox folds every ``has`` delivery of one CVE (one signal per CVE), so the folded deliveries may
    name other products: each family joins the list the scope gate decides on, distinct, own first. The
    inbox carries the families themselves (``products`` of :data:`FOLDED_VERSIONS_KEY`), so a product
    folded past the versions kept is never lost; the families of the kept versions are added for a
    payload folded before ``products`` existed.
    """
    from app.services.ctem_signals import SOFTWARE_PRODUCTS_KEPT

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

    The key is the dedupe key :func:`_opencti_signal` records the delivery under (the CVE alone since
    #6301, whatever the product; ``CVE|family`` before), so the signal inbox folds every delivery of one
    signal before the scope gate instead of recording each. The version is ``""`` when the delivery
    names none (a placeholder Software, a family named without a version). Pure: no inventory is
    read, so a delivery is never dropped because the product is not installed today.
    """
    kind, _data = _opencti_object(payload)
    if not kind.startswith("relationship:") or payload.get("xtm_source") == "pir_playbook":
        return None
    plain = {key: value for key, value in payload.items() if key != FOLDED_VERSIONS_KEY}
    found = match("opencti", event_key, plain)
    if found is None:
        return None
    fields = found[1]
    dedupe = fields.get("dedupe_key")
    if not isinstance(dedupe, str) or not dedupe:
        return None
    from app.services.ctem_signals import SOFTWARE_VERSIONS_EVIDENCE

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


def _pir_matches(data: Mapping[str, Any], payload: Mapping[str, Any]) -> list[dict[str, Any]]:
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


#: Where an Aikido delivery may carry the issue (the body nests it, or not).
_AIKIDO_ID_KEYS = ("issue_id", "id", "issue_group_id")
#: Where a CI gate or an image scan carries its own id (the dedupe key of its signal).
_AIKIDO_SCAN_ID_KEYS = ("scan_id", "ci_scan_id", "id")
_AIKIDO_SUBJECT_KEYS = ("affected_package", "affected_file", "code_repo_name", "container_repo_name", "domain", "title")
#: The repository and image an issue sits on: written to ``evidence.assets``, so the scope
#: gate resolves them to a profile asset row (source ``aikido``, its name or external id)
#: and, through the primary asset's asset names, to the primary asset (CTEM-25). An id the
#: delivery names alone is resolved to its repository name by ``note_event`` (#5579,
#: :mod:`app.services.ctem_aikido_repo_names`): Aikido's ids match no inventory row.
_AIKIDO_ASSET_KEYS = ("code_repo_name", "code_repo_id", "container_repo_name", "container_repo_id")
#: #6580: the ids that name the repository or image entry an issue sits on. Aikido keeps one entry per
#: scanned branch under one repository name, so the entry tells two branches apart where the name does not.
_AIKIDO_ENTRY_KEYS = ("code_repo_id", "container_repo_id")
#: Facts copied to the evidence as they are. Never the secret: a ``leaked_secret`` issue
#: keeps its type, file and repository, the source link stays in Aikido.
_AIKIDO_FACT_KEYS = (
    "severity",
    "severity_score",
    "type",
    "cve_id",
    "code_repo_name",
    "container_repo_name",
    "affected_package",
    "affected_file",
    "installed_version",
    "status",
)
#: Where a delivery may name the version that fixes the issue (an upgrade case keys on it).
_AIKIDO_FIXED_KEYS = ("patched_version", "fixed_version", "fix_version")
#: Counts a scan delivery may carry; when one is present and every one is zero, the scan found nothing.
_AIKIDO_ISSUE_COUNT_KEYS = ("issue_count", "issues_count", "new_issues", "open_issues", "open_issue_count")


def _aikido_bodies(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload.get("data")
    return [b for b in (inner, payload) if isinstance(b, dict)]


def aikido_issue_id(payload: Mapping[str, Any], *, exact: bool = False) -> str:
    """The Aikido issue id a delivery is about, ``""`` when it names none.

    Without its issue id, the id of its group or of the delivery; *exact* (#6858): neither.
    """
    bodies = _aikido_bodies(payload)
    keys = ("issue_id",) if exact else _AIKIDO_ID_KEYS
    return next((str(b[k]) for b in bodies for k in keys if b.get(k) not in (None, "")), "")


def _found_nothing(bodies: list[dict[str, Any]]) -> bool:
    counts = [b[k] for b in bodies for k in _AIKIDO_ISSUE_COUNT_KEYS if k in b]
    numbers = [c for c in counts if isinstance(c, int) and not isinstance(c, bool)]
    return bool(numbers) and len(numbers) == len(counts) and not any(numbers)


#: #5284: the Aikido issue types whose finding is a rule in a file (``rule`` and ``affected_file:start_line``).
_AIKIDO_RULE_TYPES = frozenset(
    {"sast", "iac", "leaked_secret", "mobile", "scm_security", "ai_pentest", "agentic_review"}
)
#: #5284: where an Aikido issue sits beyond its code repository (an image, a machine, a cloud, a domain).
_AIKIDO_PLACE_KEYS = ("container_repo_name", "virtual_machine_name", "cloud_name", "domain_name", "domain")


def aikido_issue_label(bodies: list[dict[str, Any]], issue_type: str = "") -> str:
    """#5284: what one Aikido issue is, in the words of its export and webhook fields (pure); ``""`` when none.

    A dependency issue: its CVE, package and installed version; a SAST, IaC or leaked-secret issue: its rule and
    ``file:line`` (never the secret); a container, machine, cloud or domain issue: its package or rule on that
    place. Aikido's issue type ends the label in parentheses; the numeric issue id is never part of it
    (apidocs.aikido.dev ``GET /issues/export``: ``rule``, ``cve_id``, ``affected_package``, ``installed_version``,
    ``affected_file``, ``start_line``, ``container_repo_name``, ``virtual_machine_name``, ``cloud_name``,
    ``domain_name``, ``license_type``, ``type``).
    """

    def first(*keys: str) -> str:
        return next((_text(b.get(k)) for b in bodies for k in keys if _text(b.get(k))), "")

    kind = (issue_type or first("type")).lower()
    rule = first("rule")
    cve = first("cve_id").upper()
    package = " ".join(p for p in (first("affected_package"), first("installed_version")) if p)
    file = first("affected_file")
    line = next((b.get("start_line") for b in bodies if isinstance(b.get("start_line"), int)), None)
    where = f"{file}:{line}" if file and line and not isinstance(line, bool) else file
    place = first(*_AIKIDO_PLACE_KEYS)
    if kind in _AIKIDO_RULE_TYPES:
        what = rule or package or cve
        label = f"{what} in {where}" if what and where else what or where
    else:
        what = " ".join(p for p in (cve, package) if p) or rule or first("license_type")
        label = f"{what} in {place}" if what and place else what or where or place
    if not label:
        return ""
    return f"{label} ({kind.replace('_', ' ')})" if kind else label


def _aikido_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    bodies = _aikido_bodies(payload)
    issue_type = next((_text(b.get("type")).lower() for b in bodies if _text(b.get("type"))), "")
    scan = "scan" in row.object_types
    if scan:
        if _found_nothing(bodies):
            return None
        ids = _AIKIDO_SCAN_ID_KEYS
    else:
        if row.object_types and issue_type not in row.object_types:
            return None
        ids = _AIKIDO_ID_KEYS
    id_key, external_id = next(((k, str(b[k])) for b in bodies for k in ids if b.get(k) not in (None, "")), ("", ""))
    ref = next((_text(b.get(k)) for b in bodies for k in _AIKIDO_SUBJECT_KEYS if _text(b.get(k))), "")
    if not ref and not external_id:
        return None
    event = _text(payload.get("event_type"))
    evidence: dict[str, Any] = {"event": event}
    for body in bodies:
        for key in _AIKIDO_FACT_KEYS:
            if body.get(key) not in (None, "") and key not in evidence:
                evidence[key] = body[key]
    assets = [str(b[k]).strip() for b in bodies for k in _AIKIDO_ASSET_KEYS if str(b.get(k) or "").strip()]
    if assets:
        evidence["assets"] = list(dict.fromkeys(assets))
    entries = [
        f"{k}:{v}" for k in _AIKIDO_ENTRY_KEYS if (v := next((str(b[k]).strip() for b in bodies if b.get(k)), ""))
    ]
    if entries:
        evidence[SOURCE_ENTRY_EVIDENCE] = " ".join(entries)
    fixed = next((_text(b.get(k)) for b in bodies for k in _AIKIDO_FIXED_KEYS if _text(b.get(k))), "")
    if fixed and not scan:
        evidence["fixed_version"] = fixed
    if event == "issue.sla.breached":
        evidence["sla_breached"] = True
    if scan:
        # A gate or a scan is about its repository or image, not one issue: one signal per scan.
        ref = next((_text(b.get(k)) for b in bodies for k in _AIKIDO_ASSET_KEYS if _text(b.get(k))), ref)
    # #5284: an issue reads as what it is (rule, CVE, package, file), never its id or its repository alone.
    label = ref if scan else aikido_issue_label(bodies, issue_type) or ref
    return {
        "external_id": external_id or None,
        "ref": ref or f"aikido issue {external_id}",
        "label": label or None,
        "evidence": evidence,
        # #6739: a group holds the issue of several repositories, each delivery naming one of them.
        "one_of_several": id_key == "issue_group_id",
    }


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
#: #6698: the evidence of a port finding: the OpenAEV ids of its assets, and the protocol its scan read when known.
FINDING_ASSET_IDS = "finding_asset_ids"
FINDING_ASSET_IDS_KEPT = 20
FINDING_PROTOCOL = "finding_protocol"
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
        meta[FINDING_ASSET_IDS] = list(dict.fromkeys(ids))[:FINDING_ASSET_IDS_KEPT]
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
#: #4307: the network-reachable categories, and the noun a label names each with.
ASSET_REACHABLE: dict[str, str] = {
    "HOST": "host",
    "WEB_APPLICATION": "web application",
    "NETWORK_DEVICE": "network device",
    "CLOUD_RESOURCE": "cloud resource",
    "IOT_OT_DEVICE": "device",
}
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
        if category not in ASSET_REACHABLE or not ips:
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
    noun = ASSET_REACHABLE.get(str(exposure.get("asset_category") or ""), "asset")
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
    from app.integrations.providers.openaev._common import aev_ui_url

    base = _text(base_url).rstrip("/")
    if not base.lower().startswith(("https://", "http://")):
        return ""
    if "/admin/" in base:
        return base
    entity = _text(kind).lower()
    return aev_ui_url(base, _OPENAEV_UI_ENTITY.get(entity, entity), _text(resource_id))


def _openaev_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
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
            ids = meta.get(FINDING_ASSET_IDS)
            if isinstance(ids, list) and ids:
                evidence[FINDING_ASSET_IDS] = [_text(i)[:300] for i in ids if _text(i)][:FINDING_ASSET_IDS_KEPT]
            if _text(meta.get(FINDING_PROTOCOL)):
                evidence[FINDING_PROTOCOL] = _text(meta.get(FINDING_PROTOCOL))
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
        evidence[DISPLAY_LABEL] = True
    return {
        "external_id": external_id,
        "ref": ref,
        "label": message or None,
        "evidence": evidence,
    }


def _dependabot_parts(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    alert = payload.get("alert")
    repository = payload.get("repository")
    return (alert if isinstance(alert, dict) else {}), (repository if isinstance(repository, dict) else {})


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def dependabot_alert_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a Dependabot alert: ``<repository id>:<alert number>``, ``""`` when either is missing.

    Alert numbers restart in every repository, so the repository id is part of the key.
    """
    alert, repository = _dependabot_parts(payload)
    number, repo_id = alert.get("number"), repository.get("id")
    if number in (None, "") or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{number}"


#: Evidence flag of a signal whose label is composed from its evidence; the scope gate reads no
#: identifier out of such a label (``ctem_scope_gate.DISPLAY_LABEL``, the same key; #3530).
DISPLAY_LABEL = "display_label"


def dependabot_signal_name(package: object, repository: object, *, cve_id: object = "", ghsa_id: object = "") -> str:
    """The name a Dependabot alert's signal reads under (pure).

    ``<advisory>: <package> in <repository>``: the CVE id when the alert has one, else its GHSA
    id, else no prefix; the repository by its name, its owner left out. Two alerts on one
    package in two repositories, or two advisories on one package, never read the same.
    ``""`` when the alert names no package.
    """
    name = _text(package)
    if not name:
        return ""
    repo = _text(repository).rsplit("/", 1)[-1].strip()
    name = f"{name} in {repo}" if repo else name
    advisory = _text(cve_id).upper() or _text(ghsa_id)
    return f"{advisory}: {name}" if advisory else name


def _score_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


def _vector_version(entry: Mapping[str, Any]) -> str | None:
    """The CVSS major version a ``vector_string`` names (``CVSS:3.1/...`` is ``3``), else ``None``."""
    vector = _text(entry.get("vector_string"))
    if vector.upper().startswith("CVSS:"):
        major = vector[5:].split(".", 1)[0].split("/", 1)[0].strip()
        return major if major.isdigit() else None
    return None


def dependabot_cvss_scored(advisory: Mapping[str, Any]) -> tuple[float, str | None] | None:
    """The CVSS base score of an advisory and its major version (``4``, ``3``), ``None`` when unscored (#4442, pure).

    ``cvss_severities`` v4 first, then v3, then the legacy ``cvss`` (its version read from its vector);
    GitHub writes a score of 0 when the advisory is not scored in a version, read as none.
    """
    severities = _dict(advisory.get("cvss_severities"))
    for entry, version in (
        (_dict(severities.get("cvss_v4")), "4"),
        (_dict(severities.get("cvss_v3")), "3"),
        (_dict(advisory.get("cvss")), None),
    ):
        score = _score_number(entry.get("score"))
        if score is not None:
            return score, version or _vector_version(entry)
    return None


def dependabot_cvss(advisory: Mapping[str, Any]) -> float | None:
    """The CVSS base score of a Dependabot alert's advisory, ``None`` when it gives none (#4362, pure)."""
    scored = dependabot_cvss_scored(advisory)
    return scored[0] if scored else None


def dependabot_epss(advisory: Mapping[str, Any]) -> float | None:
    """The EPSS probability (0 to 1) of a Dependabot alert's advisory, ``None`` when GitHub gives none (#4362, pure)."""
    raw = advisory.get("epss")
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        score = _score_number(_dict(entry).get("percentage"))
        if score is not None and score <= 1:
            return score
    return None


def advisory_score_evidence(advisory: Mapping[str, Any]) -> dict[str, Any]:
    """The evidence score keys an advisory gives (#4362, #4442, pure): CVSS, its version, EPSS.

    Read from a Dependabot alert's ``security_advisory`` or from GitHub's global advisory
    (``GET /advisories/{ghsa_id}``), which share these fields; a score it does not give is left out.
    """
    out: dict[str, Any] = {}
    scored = dependabot_cvss_scored(advisory)
    if scored is not None:
        out["cvss_base_score"] = scored[0]
        if scored[1]:
            out["cvss_version"] = scored[1]
    epss = dependabot_epss(advisory)
    if epss is not None:
        out["epss"] = epss
    return out


def _dependabot_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """A GitHub Dependabot alert as a path 3 signal on its repository (#1331, slice 2).

    The repository's full name, its id and its identity key (``github.com:repository:<id>``,
    the key the GitHub asset source writes) go to ``evidence.assets``, so the scope gate
    resolves the signal to the repository asset. The package, the vulnerable range and the
    first patched version come from the alert; nothing is written back to GitHub.
    """
    from app.services.inventory.connectors.code import GITHUB_HOST, repository_key

    alert, repository = _dependabot_parts(payload)
    external_id = dependabot_alert_id(payload)
    if not external_id:
        return None
    dependency = _dict(alert.get("dependency"))
    package = _dict(dependency.get("package"))
    advisory = _dict(alert.get("security_advisory"))
    vulnerability = _dict(alert.get("security_vulnerability"))
    patched = _dict(vulnerability.get("first_patched_version"))
    name = _text(package.get("name"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"dependabot_alert.{_text(payload.get('action'))}"}
    facts = {
        "affected_package": name,
        "ecosystem": _text(package.get("ecosystem")),
        "manifest_path": _text(dependency.get("manifest_path")),
        "scope": _text(dependency.get("scope")),
        "vulnerable_range": _text(vulnerability.get("vulnerable_version_range")),
        "severity": _text(vulnerability.get("severity") or advisory.get("severity")).lower(),
        "ghsa_id": _text(advisory.get("ghsa_id")),
        "cve_id": _text(advisory.get("cve_id")),
        "summary": _text(advisory.get("summary"))[:300],
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    # #4362: the advisory's own scores, read by the case when OpenCTI holds none for the CVE; #4442: with
    # the CVSS version the score comes from.
    evidence.update(advisory_score_evidence(advisory))
    fixed = _text(patched.get("identifier"))[:100]
    if fixed:
        evidence["fixed_version"] = fixed
    # #5230: the advisory's CWEs ([{cwe_id, name}]), kept on the finding and pushed where a destination takes them.
    from app.services.exposure_findings import cwe_ids

    if cwes := list(cwe_ids(advisory.get("cwes"))):
        evidence["cwes"] = cwes
    repo_id = repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    evidence.update(repository_scope(repository))
    ref = name or full_name or f"dependabot alert {external_id}"
    # The subject stays the package (dedupe and case keys); the label names the advisory and the
    # repository too, so a list of alerts on one package reads one row per alert.
    label = dependabot_signal_name(name, full_name, cve_id=facts["cve_id"], ghsa_id=facts["ghsa_id"])
    # The label is composed from the evidence: the scope gate reads no CVE out of it, so the
    # gate's inputs stay those of the package-named signal (#3530).
    evidence[DISPLAY_LABEL] = True
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label or ref,
        # #5951: the advisory's own description, kept on the finding.
        "description": _text(advisory.get("description")),
        "evidence": evidence,
    }


def repository_advisory_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a repository advisory: ``<repository id>:<GHSA id>``, ``""`` when either is missing."""
    advisory, repository = _dict(payload.get("repository_advisory")), _dict(payload.get("repository"))
    ghsa, repo_id = _text(advisory.get("ghsa_id")), repository.get("id")
    if not ghsa or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{ghsa}"


def _advisory_packages(advisory: Mapping[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for entry in advisory.get("vulnerabilities") or []:
        if not isinstance(entry, dict):
            continue
        package = _dict(entry.get("package"))
        row = {
            "name": _text(package.get("name"))[:200],
            "ecosystem": _text(package.get("ecosystem"))[:50],
            "vulnerable_range": _text(entry.get("vulnerable_version_range"))[:200],
            "patched_versions": _text(entry.get("patched_versions"))[:200],
        }
        row = {k: v for k, v in row.items() if v}
        if row:
            out.append(row)
    return out[:20]


def _repository_advisory_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """A published repository security advisory as a path 1 signal (#1410).

    The organization published a vulnerability in its own repository, a product it
    ships. The subject is the CVE id when there is one, else the GHSA id, so the same
    CVE from OpenCTI lands on the same subject; the repository goes to ``evidence.assets``
    (full name, id, identity key) as for a Dependabot alert. Only an advisory in state
    ``published`` counts: a private report or a draft records nothing.
    """
    from app.services.inventory.connectors.code import GITHUB_HOST, repository_key

    advisory, repository = _dict(payload.get("repository_advisory")), _dict(payload.get("repository"))
    if _text(advisory.get("state")).lower() != "published":
        return None
    external_id = repository_advisory_id(payload)
    if not external_id:
        return None
    ghsa, cve = _text(advisory.get("ghsa_id")), _text(advisory.get("cve_id")).upper()
    full_name = _text(repository.get("full_name"))
    packages = _advisory_packages(advisory)
    evidence: dict[str, Any] = {"event": f"repository_advisory.{_text(payload.get('action'))}"}
    facts = {
        "ghsa_id": ghsa,
        "cve": cve,
        "severity": _text(advisory.get("severity")).lower(),
        "summary": _text(advisory.get("summary"))[:300],
        "advisory_url": _text(advisory.get("html_url")),
        "published_at": _text(advisory.get("published_at")),
        "repository": full_name,
    }
    evidence.update({k: v for k, v in facts.items() if v})
    cvss = _dict(advisory.get("cvss")).get("score")
    if isinstance(cvss, int | float) and not isinstance(cvss, bool):
        evidence["cvss_base_score"] = cvss
    if packages:
        evidence["affected_packages"] = packages
    repo_id = repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    evidence.update(repository_scope(repository))
    ref = cve or ghsa
    label = _text(advisory.get("summary"))[:300] or ref
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label,
        "description": _text(advisory.get("description")),  # #5951
        "evidence": evidence,
    }


def scanning_alert_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a secret or code scanning alert: ``<repository id>:<kind>:<alert number>``, ``""`` when
    either is missing (numbers restart per repository and per alert kind)."""
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    number, repo_id = alert.get("number"), repository.get("id")
    kind = "secret" if "secret_type" in alert or "secret_type_display_name" in alert else "code"
    if number in (None, "") or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{kind}:{number}"


def _repository_assets(repository: Mapping[str, Any]) -> list[str]:
    from app.services.inventory.connectors.code import GITHUB_HOST, repository_key

    full_name, repo_id = _text(repository.get("full_name")), repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    return list(dict.fromkeys(a for a in assets if a))


def repository_scope(repository: Mapping[str, Any]) -> dict[str, bool]:
    """#4205: whether the delivery's repository is a fork or archived, the flags the GitHub asset sync
    leaves out by default (``keep_repository``), so the scope gate tells a repository the sync never
    imports from one it has not imported yet. Only a true flag is written."""
    from app.services.ctem_scope_gate import REPOSITORY_ARCHIVED, REPOSITORY_FORK

    flags = {REPOSITORY_FORK: repository.get("fork") is True, REPOSITORY_ARCHIVED: repository.get("archived") is True}
    return {key: True for key, value in flags.items() if value}


def _secret_scanning_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """#2436: a GitHub secret scanning alert as a path 10 signal on its repository.

    The secret type, its validity and the alert link are kept; the secret itself (``secret``) is never read.
    """
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    if "secret_type" not in alert and "secret_type_display_name" not in alert:
        return None
    external_id = scanning_alert_id(payload)
    if not external_id:
        return None
    secret_type = _text(alert.get("secret_type_display_name")) or _text(alert.get("secret_type"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"secret_scanning_alert.{_text(payload.get('action'))}"}
    facts = {
        "secret_type": secret_type[:200],
        "validity": _text(alert.get("validity")).lower(),
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    if isinstance(alert.get("publicly_leaked"), bool):
        evidence["publicly_leaked"] = alert["publicly_leaked"]
    evidence["assets"] = _repository_assets(repository)
    evidence.update(repository_scope(repository))
    ref = f"{full_name} {secret_type}".strip() or f"secret scanning alert {external_id}"
    return {"external_id": external_id, "ref": ref, "label": ref, "evidence": evidence}


def _code_scanning_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """#2436: a GitHub code scanning alert as a path 3 signal on its repository: rule, severity, tool, file."""
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    rule = _dict(alert.get("rule"))
    if not rule:
        return None
    external_id = scanning_alert_id(payload)
    if not external_id:
        return None
    instance = _dict(alert.get("most_recent_instance"))
    location = _dict(instance.get("location"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"code_scanning_alert.{_text(payload.get('action'))}"}
    facts = {
        "rule_id": _text(rule.get("id"))[:200],
        "rule": _text(rule.get("description"))[:300],
        "severity": _text(rule.get("security_severity_level") or rule.get("severity")).lower(),
        "tool": _text(_dict(alert.get("tool")).get("name"))[:100],
        "affected_file": _text(location.get("path"))[:300],
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    # #5230: the rule's CWE tags (``external/cwe/cwe-089``).
    from app.services.exposure_findings import cwe_ids

    if cwes := list(cwe_ids(rule.get("tags"))):
        evidence["cwes"] = cwes
    evidence["assets"] = _repository_assets(repository)
    evidence.update(repository_scope(repository))
    ref = facts["rule_id"] or full_name or f"code scanning alert {external_id}"
    label = facts["rule"] or ref
    # #5951: the rule's long help when the source gives one, else its short description.
    description = _text(rule.get("full_description") or rule.get("help") or rule.get("description"))
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label,
        "description": description,
        "evidence": evidence,
    }


def _github_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The GitHub row's signal: a repository advisory (path 1), a Dependabot alert (path 3), a secret
    scanning alert (path 10) or a code scanning alert (path 3, #2436)."""
    if row.source == "secret_scanning":
        return _secret_scanning_signal(payload)
    if row.source == "code_scanning":
        return _code_scanning_signal(payload)
    if row.trigger_path == "new_vulnerability":
        return _repository_advisory_signal(payload)
    return _dependabot_signal(row, payload)


#: #3925: the Wiz resource keys copied to ``evidence.assets``: its graph id (the inventory row's
#: external id, ``organization_context_wiz.asset_row``), its cloud id and its name.
_WIZ_RESOURCE_ASSET_KEYS = ("id", "providerUniqueId", "externalId", "name")
#: Issue fields saying the resource answers from the internet (a toxic combination with public exposure).
_WIZ_EXPOSURE_WORDS = ("internet", "public", "exposed", "exposure")


def _wiz_resource(payload: Mapping[str, Any], body: Mapping[str, Any]) -> dict[str, Any]:
    for value in (
        payload.get("resource"),
        body.get("resource"),
        body.get("entitySnapshot"),
        body.get("vulnerableAsset"),
    ):
        if isinstance(value, dict) and value:
            return value
    return {}


def wiz_object_id(payload: Mapping[str, Any]) -> str:
    """The id of the Wiz issue or finding a delivery is about, empty when it names none."""
    from app.integrations.providers.wiz_webhooks import wiz_object

    part, body = wiz_object(payload)
    if not part or part == "resource":
        return ""
    return _text(body.get("id"))


def _wiz_is_exposure(body: Mapping[str, Any]) -> bool:
    """A Wiz issue that says its resource is reachable from the internet (never a threat detection)."""
    if _text(body.get("type")).upper() == "THREAT_DETECTION":
        return False
    rule = body.get("sourceRule")
    control: Mapping[str, Any] = rule if isinstance(rule, dict) else {}
    text = " ".join(_text(v).lower() for v in (body.get("title"), body.get("name"), control.get("name")))
    return any(word in text for word in _WIZ_EXPOSURE_WORDS)


def _wiz_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    from app.integrations.providers.wiz_webhooks import trigger_type, wiz_object

    part, body = wiz_object(payload)
    if not part or part == "resource":
        return None
    if "exposure" in row.object_types and not _wiz_is_exposure(body):
        return None
    external_id = _text(body.get("id"))
    resource = _wiz_resource(payload, body)
    resource_name = _text(resource.get("name"))
    assets = [_text(resource.get(k)) for k in _WIZ_RESOURCE_ASSET_KEYS if _text(resource.get(k))]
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
        cve = first_cve(body.get("name")) or first_cve(body.get("CVEDescription"))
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
        "description": wiz_description(body),
        "evidence": evidence,
    }


def wiz_description(body: Mapping[str, Any]) -> str:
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


def delivery_is_xtm_one_authored(provider: str, payload: Mapping[str, Any]) -> bool:
    """#4641: whether a module delivery is about an object XTM One wrote there (the loop guard).

    OpenCTI: the delivered STIX object (``data``), a PIR playbook event included. OpenAEV: the
    normalized event (``_openaev_event``, the finding or asset facts stamped on it). Other
    providers are not destinations of XTM One: never skipped.
    """
    from app.services.xtm_one_authorship import OPENAEV, OPENCTI, is_xtm_one_authored

    if provider == OPENCTI:
        return is_xtm_one_authored(payload.get("data"), OPENCTI)
    if provider == OPENAEV:
        return is_xtm_one_authored(payload.get("_openaev_event"), OPENAEV)
    return False


_EXTRACTORS: dict[str, Callable[[Listener, Mapping[str, Any]], dict[str, Any] | None]] = {
    "opencti": _opencti_signal,
    "aikido": _aikido_signal,
    "openaev": _openaev_signal,
    "github": _github_signal,
    "wiz": _wiz_signal,
}


def records_event(provider: str, event_key: str) -> bool:
    """#6119: whether :func:`note_event` may write anything for this delivery key beyond its delivery stamp (pure).

    A listener row names it, or it closes or reopens at source. The webhook routes queue such a delivery to the
    signal inbox instead of recording it on the request; any other one costs only the stamp.
    """
    if provider == "aikido" and event_key in (
        *AIKIDO_CLOSING_EVENTS,
        *AIKIDO_IGNORING_EVENTS,
        *AIKIDO_REOPENING_EVENTS,
    ):
        return True
    if provider == "github" and event_key in (
        *DEPENDABOT_CLOSING_EVENTS,
        *SECRET_SCANNING_CLOSING_EVENTS,
        *CODE_SCANNING_CLOSING_EVENTS,
    ):
        return True
    if provider == "wiz" and str(event_key or "").startswith("wiz_"):
        return True
    return any(row.provider == provider and ("*" in row.event_keys or event_key in row.event_keys) for row in LISTENERS)


def match(provider: str, event_key: str, payload: Mapping[str, Any]) -> tuple[Listener, dict[str, Any]] | None:
    """The listener row and the extracted signal fields of a delivery, ``None`` when it is not one.

    #4641: an object XTM One itself wrote to the module (``xtm_one_authorship``) is not one:
    a pushed finding, asset or System that comes back through a listener records nothing.
    """
    extract = _EXTRACTORS.get(provider)
    if extract is None:
        return None
    if delivery_is_xtm_one_authored(provider, payload):
        return None
    for row in LISTENERS:
        if row.provider != provider or ("*" not in row.event_keys and event_key not in row.event_keys):
            continue
        found = extract(row, payload)
        if found is not None:
            return row, found
    return None


#: #5820, #6863: the subject kinds whose ``ref`` is what the signal is about (a CVE, a threat, an address or an
#: account), never an asset: such a signal is a finding only when its evidence names the asset.
REF_IS_NO_ASSET: frozenset[str] = frozenset({"vulnerability", "threat", "identity"})


def finding_asset(fields: Mapping[str, Any], subject_kind: str) -> str:
    """The asset key of the finding a signal carries, ``""`` when it names none (pure).

    The first named asset of the evidence, else its repository, else its host; else the signal's ``ref`` only when
    the ref is an asset (a code or asset subject). #5820: an OpenCTI vulnerability, its ``has`` relationship or its
    sighting names a CVE and no asset: it stays a signal, never a finding keyed on its CVE. #6863: so does an address
    or an account seen in OpenCTI, mostly an attacker's: nothing of the organization leaked.
    """
    evidence: Mapping[str, Any] = fields.get("evidence") or {}
    assets = [str(a).strip() for a in (evidence.get("assets") or []) if a and str(a).strip()]
    if assets:
        return assets[0]
    named = str(evidence.get("repository") or evidence.get("host") or "").strip()
    if named or subject_kind in REF_IS_NO_ASSET:
        return named
    return str(fields.get("ref") or "").strip()


def delivered_finding(fields: Mapping[str, Any], *, trigger_path: str, subject_kind: str) -> FindingRow | None:
    """The finding the signal fields of one delivery carry (pure), ``None`` when they name no asset or no finding."""
    from app.services.exposure_findings import from_signal_fields

    asset = finding_asset(fields, subject_kind)
    return from_signal_fields(fields, asset_key=asset, trigger_path=trigger_path) if asset else None


async def _keep_finding(
    db: Any,
    organization_id: Any,
    provider: str,
    kind: str,
    trigger_path: str,
    fields: Mapping[str, Any],
    integration_id: str | None,
    *,
    used: bool,
    replay: bool,
    subject_kind: str = "",
) -> bool:
    """Write the finding one delivery carries to the exposure findings layer (#4642); never raises.

    A delivery carries one finding, never a whole asset: nothing is closed here. A resync replay (#3193) writes
    nothing: what a source still lists is read by its own pass (``exposure_finding_states``, #6867). ``False`` when
    nothing was written (no asset, a replay). The caller checked the integration's intake.

    #5820, #6863: the asset is :func:`finding_asset`; a vulnerability, threat or identity signal whose evidence names
    no asset writes nothing (it stays a signal).
    """
    from app.services import exposure_findings

    if replay:
        return False
    finding = delivered_finding(fields, trigger_path=trigger_path, subject_kind=subject_kind)
    if finding is None:
        return False
    done = await exposure_findings.record(
        db,
        organization_id=organization_id,
        provider=provider,
        source_kind=kind,
        integration_id=integration_id,
        rows={finding.asset_key: [finding]},
        close_gone=False,
        # An issue group's id stands on every asset of the group.
        one_asset=not fields.get("one_of_several"),
    )
    if done.written and used:
        await exposure_findings.mark_used(
            db, organization_id=organization_id, provider=provider, finding_keys=[finding.finding_key]
        )
    return done.written > 0


#: #6863: the findings one statement of :func:`delete_subject_findings` deletes, each batch in its own transaction.
SUBJECT_FINDINGS_BATCH = 500


def subject_finding_clauses(organization_id: uuid.UUID) -> list[Any]:
    """#6863: the stored OpenCTI findings :func:`finding_asset` no longer writes: their asset is only their subject.

    Before #5820 (a CVE, a GHSA id) and #6863 (an address, an account) a delivery that names no asset was stored on its
    ``ref``. Such a row is told by what it holds, never by the shape of its key: OpenCTI wrote it, its evidence named no
    asset (``identity_keys`` is empty), its asset key is the signal's own label (``title``; none for an object OpenCTI
    gives no name, stored on its STIX id), and the linker looked for its inventory asset and found none.
    """
    from sqlalchemy import Text, cast, func

    from app.models.exposure_finding import ExposureFinding as F

    return [
        F.organization_id == organization_id,
        F.source_provider == "opencti",
        F.asset_id.is_(None),
        F.asset_linked_at.is_not(None),
        cast(F.identity_keys, Text) == "[]",
        F.asset_key == func.coalesce(F.title, F.asset_key),
    ]


async def delete_subject_findings(deadline: float, *, batch: int = SUBJECT_FINDINGS_BATCH) -> dict[str, int]:
    """#6863: delete the findings of :func:`subject_finding_clauses`; how many, by kind.

    Run by the hourly findings pass, not once at upgrade: a process of the previous build still writes such rows while
    a rollout ends. *batch* rows per transaction, until none is left or *deadline* (``time.monotonic``) has passed; the
    next hour goes on. Idempotent. The row triggers of ``exposure_finding_counts`` correct every count. The signals and
    the cases are not touched.
    """
    from sqlalchemy import delete, select

    from app.core.database import async_session
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization import Organization

    gone: dict[str, int] = {}
    async with async_session() as db:
        organizations = list((await db.execute(select(Organization.id))).scalars())
    for organization_id in organizations:
        # A row a delivery is writing now is left to the next pass.
        rows = select(F.id).where(*subject_finding_clauses(organization_id)).limit(batch)
        statement = delete(F).where(F.id.in_(rows.with_for_update(skip_locked=True))).returning(F.kind)
        while time.monotonic() < deadline:
            async with async_session() as db:
                kinds = list((await db.execute(statement.execution_options(synchronize_session=False))).scalars())
                await db.commit()
            for kind in kinds:
                gone[kind] = gone.get(kind, 0) + 1
            if len(kinds) < batch:
                break
    return gone


async def note_event(
    provider: str,
    event_key: str,
    payload: Mapping[str, Any],
    *,
    verified: bool,
    session_factory: Any = None,
    integration_id: str | None = None,
    replay: bool = False,
) -> bool:
    """Record the signal a webhook delivery carries, if any; never raises. ``True`` when one was recorded.

    XTM One mode only, once an organization is set up, and only for a delivery
    *verified* against a configured webhook secret: the route accepts an
    unsigned delivery when no secret is set, and such a delivery is never
    trusted with a signal. *session_factory* opens the session (the queued
    intake passes its own engine's, #2584); the web pool's by default.
    *integration_id* names the integration the delivery came on (``oauth_default`` for the
    provider-level route): an integration an administrator took off the source records
    nothing for it (#2736). ``None``: no integration filter, as before. Every verified delivery
    of a named integration stamps its last delivery time, whatever it records (#2736).
    *replay*: the purge resync replays the delivery (#3193); the evidence says so, the source key
    stays the listener's for the exclusions, and the last delivery time is not stamped.
    """
    from app.core.config import settings
    from app.services.ctem_signal_inbox import record_step

    if not verified or settings.is_copilot_like or not isinstance(payload, Mapping):
        return False
    # #4671: each step of a recording is added to the record phase of the inbox pass under way.
    lap = time.monotonic()
    if integration_id and not replay:
        from app.services.ctem_signal_sources import note_delivery

        await note_delivery(provider, integration_id, session_factory=session_factory)
        lap = record_step("delivery stamp", lap)
    if provider == "aikido" and event_key in AIKIDO_CLOSING_EVENTS:
        await _close_at_source(provider, aikido_issue_id(payload))
        return False
    if provider == "aikido" and event_key in (*AIKIDO_IGNORING_EVENTS, *AIKIDO_REOPENING_EVENTS):
        # #6858: a delivery naming only an issue group says nothing of one finding. A replay may predate a later state.
        issue_id = aikido_issue_id(payload, exact=True)
        if replay or not integration_id:
            return False
        if event_key in AIKIDO_IGNORING_EVENTS:
            await end_at_source(provider, issue_id, state="ignored", integration_id=integration_id)
        else:
            await reopen_at_source(provider, issue_id, integration_id=integration_id)
        return False
    if provider == "github" and event_key in DEPENDABOT_CLOSING_EVENTS:
        await _close_dependabot(event_key, payload, integration_id)
        return False
    if provider == "github" and event_key in (*SECRET_SCANNING_CLOSING_EVENTS, *CODE_SCANNING_CLOSING_EVENTS):
        # #2436: a resolved secret or a fixed code alert closes the members its signal holds.
        await _close_at_source(provider, scanning_alert_id(payload))
        return False
    if provider == "github" and event_key in (*DEPENDABOT_REOPENING_EVENTS, *SCANNING_REOPENING_EVENTS) and not replay:
        # #4363: the re-sighting below raises nothing on a signal that holds a case (#1409): the
        # members a closing delivery closed reopen here, then the signal is re-sighted as before.
        # A resync replay (#3193) never reopens: the delivery may predate a later close.
        reopened_id = (
            dependabot_alert_id(payload) if event_key in DEPENDABOT_REOPENING_EVENTS else scanning_alert_id(payload)
        )
        await _reopen_at_source(
            provider,
            reopened_id,
            note=f"reopened at source: {event_key} {reopened_id}",
            session_factory=session_factory,
        )
    if provider == "wiz":
        from app.integrations.providers.wiz_webhooks import is_closing

        if is_closing(event_key):
            # #3925: a resolved, rejected or deleted Wiz finding or issue closes the members it opened.
            await _close_at_source(provider, wiz_object_id(payload))
            return False
    if provider == "aikido" and event_key in AIKIDO_ISSUE_EVENTS:
        from app.services.ctem_aikido_issue_details import complete

        # #5596: a delivery naming its issue by id alone is completed from the issue detail, so the
        # finding reads as its rule, CVE or package, never ``aikido issue <id>``.
        payload = await complete(payload, integration_id)
        lap = record_step("aikido issue detail", lap)
    found = match(provider, event_key, payload)
    lap = record_step("match", lap)
    if found is None:
        return False
    row, fields = found
    if provider == "aikido":
        from app.services.ctem_aikido_repo_names import enrich

        # #5579: a repository named by Aikido's own id alone is read by its name, which the inventory knows.
        await enrich(fields, payload, integration_id)
        lap = record_step("aikido repository", lap)
    from app.core.database import async_session
    from app.services import ctem_signals
    from app.services.ctem_loop_stream import publish_signal_update
    from app.services.organizations import primary_for_signal

    open_session = session_factory or async_session
    from app.services.ctem_signal_sources import (
        cached_exclusions,
        cached_integration_exclusions,
        excluded_integrations,
        excluded_sources,
        integration_excluded,
        is_excluded,
        remember_exclusions,
        remember_integration_exclusions,
    )

    # A delivery of the provisioned PIR playbook is the playbook source, any other the listener (#1445).
    kind = "pir_playbook" if payload.get("xtm_source") == "pir_playbook" else "listener"
    # #2583 point 7: a delivery of a source excluded from its path records no signal (cached map). #4642: the
    # routing no longer drops the finding itself: it is kept in the exposure findings layer below.
    cached = cached_exclusions()
    routed = not (cached is not None and is_excluded(cached[1], row.trigger_path, provider, kind, row.source))
    cached_ids = cached_integration_exclusions() if integration_id else None
    if cached_ids is not None and integration_excluded(cached_ids[1], provider, kind, row.source, integration_id):
        routed = False

    try:
        async with open_session() as db:
            # #5043: created when missing, the organization context is optional; a failure is logged.
            primary = await primary_for_signal(db, f"a {provider} {event_key} delivery")
            if primary is None:
                return False
            from app.services.exposure_findings import intake_enabled

            # #4642: an integration whose intake is off keeps nothing: no finding, no signal.
            if not await intake_enabled(db, integration_id):
                logger.info("CTEM %s %s delivery not kept: the integration's intake is off", provider, event_key)
                return False
            lap = record_step("session and organization", lap)
            if routed and (cached is None or cached[0] != primary.id):
                excluded = await excluded_sources(db, primary.id)
                remember_exclusions(primary.id, excluded)
                if is_excluded(excluded, row.trigger_path, provider, kind, row.source):
                    routed = False
            if routed and integration_id and (cached_ids is None or cached_ids[0] != primary.id):
                # #2736: a delivery of an integration taken off this source records nothing for it.
                by_integration = await excluded_integrations(db, primary.id)
                remember_integration_exclusions(primary.id, by_integration)
                if integration_excluded(by_integration, provider, kind, row.source, integration_id):
                    routed = False
            # #4642: the finding first, whatever the routing.
            lap = record_step("exclusions", lap)
            kept = await _keep_finding(
                db,
                primary.id,
                provider,
                kind,
                row.trigger_path,
                fields,
                integration_id,
                used=routed,
                replay=replay,
                subject_kind=row.subject_kind,
            )
            lap = record_step("finding", lap)
            from app.services import ctem_exposure_hold

            # #6698: a port read open decides the listed asset it is on again, whatever the finding's own routing.
            woken = await ctem_exposure_hold.note_port_finding(
                db, primary.id, provider, fields["evidence"], integration_id=integration_id
            )
            if not routed:
                if kept or woken:
                    await db.commit()
                await ctem_exposure_hold.publish(db, woken)
                return False
            if row.trigger_path in ("relevant_threat", "new_vulnerability") and fields["evidence"].get("pir"):
                from app.services.ctem_trigger_rules import PIR_FLOOR_KEY

                # #2434: a vulnerability's floor too, so its fleet routes on the event, not a trigger.
                floor = "threat" if row.trigger_path == "relevant_threat" else "vulnerability"
                fields["evidence"][PIR_FLOOR_KEY] = await _pir_floor(
                    db, primary.id, fields["evidence"].get("pir"), kind=floor
                )
            # #2543: a sighting with no PIR data writes no floor; record_signal merges it with the stored one.
            from app.services.ctem_signal_sources import source_key

            # #2436: the source that recorded it, so the signal sources view counts each source apart.
            fields["evidence"][ctem_signals.SOURCE_KEY_EVIDENCE] = source_key(provider, kind, row.source)
            # #3040: the integration the delivery came on, so a source fed by several integrations of one
            # provider says which one produced the signal (every one that saw it is merged, never doubled).
            if integration_id:
                fields["evidence"][ctem_signals.INTEGRATION_EVIDENCE] = integration_id
            if replay:
                # #3193: a resync replay reads as one, never as a live delivery.
                fields["evidence"][ctem_signals.REPLAY_EVIDENCE] = True
            signal, created = await ctem_signals.record_signal(
                db,
                organization_id=primary.id,
                signal=ctem_signals.SignalInput(
                    trigger_path=row.trigger_path,
                    lens=row.lens,
                    source_provider=provider,
                    source_external_id=fields["external_id"],
                    subject_kind=row.subject_kind,
                    subject_ref=fields["ref"],
                    subject_label=fields["label"],
                    evidence=fields["evidence"],
                    # #3162: a software relationship to a CVE is keyed on (CVE, product family).
                    dedupe_key=fields.get("dedupe_key"),
                    # #6739: a delivery about one finding, under its own id, names every device of it.
                    whole_device_list=bool(fields["external_id"])
                    and not fields.get("dedupe_key")
                    and not fields.get("one_of_several"),
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
            )
            lap = record_step("signal", lap)
            from app.services import ctem_case_loop, ctem_scope_gate_store

            pending = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
            lap = record_step("scope gate", lap)
            await db.commit()
            lap = record_step("commit", lap)
            await ctem_case_loop.publish_pending(pending)
            await publish_signal_update(db, signal)
            await ctem_exposure_hold.publish(db, woken)
            record_step("publish", lap)
            return True
    except Exception:
        logger.warning("CTEM signal from a %s %s delivery not recorded", provider, event_key, exc_info=True)
        return False


async def _pir_floor(db: Any, organization_id: Any, pirs: object, *, kind: str = "threat") -> bool:
    """#1678: whether a PIR score at delivery reaches the policy's threshold for *kind* (threat, vulnerability).

    The relevance floor of the seeded threat signal run: below it the signal
    is kept for the weekly sweep and starts no run. A profile that cannot be
    read holds the policy defaults.
    """
    from app.services.ctem_trigger_rules import pir_floor_met, threshold_for
    from app.services.organization import profile as org_context

    if not pirs:
        return False
    try:
        _row, profile = await org_context.current_profile(db, organization_id)
    except Exception:
        logger.warning("CTEM relevance floor: the organization profile was not read", exc_info=True)
        profile = None
    policy = getattr(profile, "prioritization_policy", None)
    # Each PIR's own minimum from the Intelligence policy (#2435), the policy's minimum for *kind* otherwise.
    return pir_floor_met(pirs, threshold_for(policy, kind), getattr(profile, "pir_min_scores", None) or {})


async def note_tracked_organizations(
    payload: Mapping[str, Any],
    organization_ids: list[str],
    *,
    verified: bool,
    session_factory: Any = None,
) -> int:
    """CTEM-29: one path 11 signal per tracked organization an OpenCTI report or incident names.

    *organization_ids* are the XTM One organizations ``organization_events.annotate_payload``
    found in the delivery. The subject is the organization's name, so the scope gate
    resolves it to the asset row that names it and, through a primary asset's asset names,
    to the primary asset its services support; no dependency sends it to the watchlist.
    No model call; never raises. How many signals were recorded. *session_factory* opens the
    session (the signal inbox drain passes the intake engine's, #2583 point 5); the web pool's by default.
    """
    from app.core.config import settings

    if not verified or settings.is_copilot_like or not organization_ids or not isinstance(payload, Mapping):
        return 0
    kind, data = _opencti_object(payload)
    if kind not in ("report", "incident"):
        return 0
    from app.core.database import async_session
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_loop_stream import publish_signal_update
    from app.services.organizations import get_organization, primary_for_signal

    recorded = 0
    internal_id = opencti_internal_id(data)
    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, "an OpenCTI tracked-organization delivery")
            if primary is None:
                return 0
            from app.services.ctem_signal_sources import excluded_sources, is_excluded

            # Path 11 excluded for the OpenCTI listener by an administrator (#1445): nothing is recorded.
            if is_excluded(await excluded_sources(db, primary.id), "third_party_event", "opencti", "listener"):
                return 0
            for raw in organization_ids:
                try:
                    tracked = await get_organization(db, uuid.UUID(str(raw)))
                except ValueError:
                    continue
                if tracked is None or tracked.role == "primary" or tracked.archived_at is not None:
                    continue
                evidence: dict[str, Any] = {
                    "event": _text(payload.get("type")),
                    "stix_type": kind,
                    "report": _text(data.get("name"))[:300],
                    "relationship": tracked.relationship or "",
                    "organization_criticality": tracked.criticality,
                    ctem_signals.SOURCE_KEY_EVIDENCE: "opencti:listener",
                }
                # The dedupe key below is per organization; the OpenCTI object the link opens is this id.
                if internal_id:
                    evidence[ctem_signals.OPENCTI_ID_EVIDENCE] = internal_id
                signal, created = await ctem_signals.record_signal(
                    db,
                    organization_id=primary.id,
                    signal=ctem_signals.SignalInput(
                        trigger_path="third_party_event",
                        lens="world",
                        source_provider="opencti",
                        source_external_id=f"{internal_id}:{tracked.id}" if internal_id else None,
                        subject_kind="third_party",
                        subject_ref=tracked.name,
                        subject_label=tracked.name,
                        evidence=evidence,
                    ),
                    recorded_via="listener",
                    recorded_by=ctem_signals.SYSTEM_ACTOR,
                )
                pending = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
                await db.commit()
                await ctem_case_loop.publish_pending(pending)
                await publish_signal_update(db, signal)
                recorded += 1
    except Exception:
        logger.warning("CTEM third-party signal from an OpenCTI %s not recorded", kind, exc_info=True)
    return recorded


#: The Dependabot signals one read of :func:`rename_dependabot_signals` takes at a time.
RENAME_PAGE = 500
#: How many renames a dry run lists (the count covers them all).
RENAME_SAMPLE = 20


async def rename_dependabot_signals(db: Any, organization_id: Any, *, dry_run: bool = True) -> dict[str, Any]:
    """Name the Dependabot signals recorded before :func:`dependabot_signal_name` as it names them (#3530).

    One-off repair an administrator starts: only ``subject_label`` changes, read off the stored
    evidence (package, repository, CVE or GHSA id); the reference, dedupe key, state, case,
    sightings and ``updated_at`` stay as they are, so no list order moves. Idempotent: a signal
    already named so is left alone, and a second run renames nothing. *dry_run* writes nothing
    and answers what it would rename. The caller commits. Answers the counts and a sample.
    """
    from sqlalchemy import cast, func, select, update
    from sqlalchemy.dialects.postgresql import JSON, JSONB

    from app.core.json_sql import when_json_parseable
    from app.models.ctem_signal import CtemSignal

    event = CtemSignal.evidence["event"].astext
    # The flag is merged into the stored evidence in SQL, never written from this page's
    # snapshot: a webhook sighting committed meanwhile keeps its newer facts.
    # The column is json: merged as jsonb, written back as json; a row PostgreSQL cannot
    # parse as jsonb keeps its evidence as it is (the label is still renamed).
    flagged = func.coalesce(
        when_json_parseable(
            CtemSignal.evidence,
            cast(cast(CtemSignal.evidence, JSONB).op("||")(func.jsonb_build_object(DISPLAY_LABEL, True)), JSON),
            otherwise=None,
        ),
        CtemSignal.evidence,
    )
    renamed = 0
    seen = 0
    sample: list[dict[str, str]] = []
    after: Any = None
    while True:
        statement = select(CtemSignal.id, CtemSignal.subject_label, CtemSignal.evidence).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == "github",
            event.like("dependabot\\_alert.%"),
        )
        if after is not None:
            statement = statement.where(CtemSignal.id > after)
        rows = (await db.execute(statement.order_by(CtemSignal.id).limit(RENAME_PAGE))).all()
        if not rows:
            break
        after = rows[-1].id
        for signal_id, label, evidence in rows:
            seen += 1
            facts = evidence if isinstance(evidence, dict) else {}
            name = dependabot_signal_name(
                facts.get("affected_package"),
                facts.get("repository"),
                cve_id=facts.get("cve_id"),
                ghsa_id=facts.get("ghsa_id"),
            )[:300]
            if not name or (name == (label or "") and facts.get(DISPLAY_LABEL) is True):
                continue
            renamed += 1
            if len(sample) < RENAME_SAMPLE:
                sample.append({"id": str(signal_id), "from": label or "", "to": name})
            if not dry_run:
                # Only while the label is still the one read: a webhook sighting that renamed the
                # signal meanwhile wins over this older snapshot.
                same = CtemSignal.subject_label.is_(None) if label is None else CtemSignal.subject_label == label
                await db.execute(
                    update(CtemSignal)
                    .where(CtemSignal.id == signal_id, same)
                    # updated_at named as itself: the column's onupdate would otherwise move it.
                    .values(
                        subject_label=name,
                        evidence=flagged,
                        updated_at=CtemSignal.updated_at,
                    )
                )
        if len(rows) < RENAME_PAGE:
            break
    logger.info(
        "CTEM Dependabot signal names: %d of %d %s", renamed, seen, "to rename (dry run)" if dry_run else "renamed"
    )
    return {"dry_run": dry_run, "dependabot_signals": seen, "renamed": renamed, "sample": sample}


async def _close_dependabot(event_key: str, payload: Mapping[str, Any], integration_id: str | None) -> int:
    """A Dependabot closing delivery (#4207): a person's ``dismissed`` closes; ``fixed`` and ``auto_dismissed`` check.

    The version the alert's manifest pins on the default branch is read first
    (``ctem_dependabot_close_guard``): patched or gone closes with that evidence in
    the note; still vulnerable records a ``source_contradiction`` event and keeps the
    members open; unreadable closes nothing (the next delivery or sync tries again).
    """
    from app.services import ctem_dependabot_close_guard as guard

    external_id = dependabot_alert_id(payload)
    if not external_id:
        return 0
    if event_key not in guard.GUARDED_EVENTS:
        return await _close_at_source("github", external_id)
    verdict = await guard.check(payload, integration_id)
    if verdict.action == guard.CLOSE:
        return await _close_at_source("github", external_id, note=verdict.note)
    if verdict.action == guard.CONTRADICTION:
        await _contradict_at_source("github", external_id, verdict.note, verdict.facts)
    return 0


async def _contradict_at_source(provider: str, external_id: str, reason: str, facts: Mapping[str, Any]) -> int:
    """Record a ``source_contradiction`` on the cases of *external_id*'s signals; never raises (#4207)."""
    from app.core.database import async_session
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with async_session() as db:
            primary = await primary_for_signal(db, f"a {provider} source contradiction")
            if primary is None:
                return 0
            written = await ctem_case_loop.record_source_contradiction(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                reason=reason,
                evidence=facts,
            )
            await db.commit()
            return written
    except Exception:
        logger.warning("CTEM source contradiction of %s %s not recorded", provider, external_id, exc_info=True)
        return 0


async def _reopen_at_source(
    provider: str, external_id: str, *, note: str | None = None, session_factory: Any = None
) -> int:
    """Reopen the closed case members of the signals *provider* recorded for *external_id*; never raises (#4363)."""
    return await reopen_at_source(provider, external_id, note=note, session_factory=session_factory) or 0


async def reopen_at_source(
    provider: str,
    external_id: str,
    *,
    integration_id: str | None = None,
    note: str | None = None,
    session_factory: Any = None,
) -> int | None:
    """An object open again at its source: its closed case members reopen; how many, ``None`` when it failed.

    #6858: *integration_id* is given when no delivery records the finding again: its row is then set open here, and
    only the members a source close closed reopen.
    """
    if not external_id:
        return 0
    from app.core.database import async_session
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} reopening at source")
            if primary is None:
                return 0
            pending = ctem_case_loop.PendingEvents()
            if integration_id is not None:
                from datetime import UTC, datetime

                from app.services.exposure_finding_issues import reopen_issues

                await reopen_issues(
                    db,
                    organization_id=primary.id,
                    provider=provider,
                    issue_id=external_id,
                    integration_id=integration_id,
                    now=datetime.now(UTC),
                )
            reopened = await ctem_case_loop.reopen_signal_members(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                events=pending,
                note=note,
                source_closed_only=integration_id is not None,
            )
            await db.commit()
            await ctem_case_loop.publish_pending(pending)
            return reopened
    except Exception:
        logger.warning("CTEM case members of %s %s not reopened", provider, external_id, exc_info=True)
        return None


async def _close_at_source(provider: str, external_id: str, *, note: str | None = None) -> int:
    """Close the case members of the signals *provider* recorded for *external_id*; never raises."""
    return await end_at_source(provider, external_id, note=note) or 0


async def end_at_source(
    provider: str,
    external_id: str,
    *,
    state: str = "fixed",
    integration_id: str | None = None,
    note: str | None = None,
    session_factory: Any = None,
) -> int | None:
    """An object its source closed: its case members close and its finding ends; how many members, ``None`` on failure.

    A case whose last open member closes is resolved on a provider re-scan validation (CTEM-25); *note* names the
    evidence (#4207). #6858: *state* is what the object became (``fixed``, ``ignored``, ``deleted``), and
    *integration_id* the integration whose credential read it.
    """
    if not external_id:
        return 0
    from app.core.database import async_session
    from app.services import ctem_case_loop
    from app.services.organizations import primary_for_signal

    try:
        async with (session_factory or async_session)() as db:
            primary = await primary_for_signal(db, f"a {provider} closing at source")
            if primary is None:
                return 0
            pending = ctem_case_loop.PendingEvents()
            closed = await ctem_case_loop.close_signal_members(
                db,
                organization_id=primary.id,
                provider=provider,
                external_id=external_id,
                events=pending,
                note=note,
                state=state,
            )
            # #5229: the exposure finding the source closed ends too, so a destination withdraws it.
            from app.services.exposure_findings import mark_fixed_at_source

            await mark_fixed_at_source(
                db,
                organization_id=primary.id,
                provider=provider,
                external_ids=[external_id],
                state=state,
                integration_id=integration_id,
            )
            await db.commit()
            await ctem_case_loop.publish_pending(pending)
            return closed
    except Exception:
        logger.warning("CTEM case members of %s %s not closed", provider, external_id, exc_info=True)
        return None
