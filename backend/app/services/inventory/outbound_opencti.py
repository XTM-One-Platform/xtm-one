# SPDX-License-Identifier: Apache-2.0

"""Outbound ``assets`` sync to OpenCTI: assets as Systems, their software as Software (#1982 S3).

The STIX model is the one OpenCTI's own rule ``vulnerability_software_to_system``
reads, so a vulnerability OpenCTI knows on a software reaches the systems that
run it:

- an XTM One asset is a ``System`` (an Identity), typed with the OpenAEV
  taxonomy of OpenCTI-Platform/opencti#19943 when the OpenCTI carries it
  (category, subcategory, criticality, exposure, environment, owner, platform);
- a software it runs is a ``Software`` observable (STIX 2.1 SCO: name, vendor,
  version, CPE), one per vendor, product and version;
- the installation is a ``uses`` relationship from the System to the Software.

Only what this sync created is updated and deleted, keyed in
``OrganizationContextSync.outbound_ids`` (``system:<name>``,
``software:<vendor>|<product>|<version>``, ``uses:<name>|<software key>``); a
System or relationship someone else writes too is never deleted
(:mod:`app.services.inventory.outbound_opencti_deletions`, #7292). A Software
observable is never deleted: OpenCTI deduplicates observables on their STIX id,
so the one this sync created may be the one a connector reports too; a software
no asset runs any more loses its ``uses`` relationships and leaves the keys.
An asset OpenCTI wrote (source ``opencti``) is never pushed back. The outbound
filters select the assets the way an import's select the Systems it reads
(``outbound_row_matches``); an asset leaving them is deleted from OpenCTI when
this sync created its System.

:func:`plan_opencti_outbound` is the pure rule; :func:`run_opencti_outbound`
reads only the objects this sync created and writes with the owner's token.

The writer never calls a knowledge mutation (#4648, Sam, 10 Dec 2026): XTM One
registers itself as an ``EXTERNAL_IMPORT`` connector of the OpenCTI (one fixed
connector id per XTM One instance, :func:`connector_id`) and sends STIX 2.1
bundles through ``stixBundlePush``; OpenCTI's workers ingest them from the
connector's queue, with their own back-pressure and retries. Every object
carries its deterministic STIX id (:func:`system_stix_id`,
:func:`software_stix_id`, :func:`relationship_stix_id`, the ids OpenCTI derives
itself), so a re-sent object is an upsert and a Software merges with the one a
connector reports. A deletion is the object with the ``opencti_operation:
delete`` extension, a relationship with its two ends (OpenCTI's bundle splitter
drops or refuses one without them, #7292); its key stays in ``outbound_ids``
until a later read finds the object gone, so one OpenCTI accepted and never
applied is sent again. ``outbound_ids`` holds the STIX ids from then on; an
internal id an earlier run stored is replaced by its object's ``standard_id`` at
the next read.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, kind_of
from app.services.inventory import outbound_opencti_deletions as deletions_of
from app.services.inventory.outbound import OutboundPlan, outbound_row_matches
from app.services.organization.profile import OrganizationProfile, stated_criticality

if TYPE_CHECKING:
    from app.services.organization.opencti import Gql

logger = logging.getLogger(__name__)

#: The source this module pushes to.
OPENCTI_SOURCE = "opencti"
#: The relationship of an installation: System ``uses`` Software (OpenCTI's propagation rule reads it).
INSTALLATION_RELATIONSHIP = "uses"
#: The description of a System this sync creates (kept as OpenCTI holds it on an update).
SYSTEM_DESCRIPTION = "Pushed by XTM One from its organization inventory."
#: Asset names per query of the installations read: the read is batched, never capped (#3923).
INSTALLATION_NAME_BATCH = 500
#: Asset field -> the System attribute of OpenCTI-Platform/opencti#19943 it writes (taxonomy only).
SYSTEM_FIELDS: dict[str, str] = {
    "category": "x_opencti_system_category",
    "subcategory": "x_opencti_system_subcategory",
    "criticality": "x_opencti_criticality",
    "internet_facing": "x_opencti_internet_facing",
    "environment": "x_opencti_environment",
    # The asset owner (#5583), never the device user.
    "asset_owner": "x_opencti_owner",
    "os_family": "x_opencti_platform",
}
#: Values that mean "not said": never written, so OpenCTI's own value stays.
_UNSET = frozenset({"", "unknown"})

SYSTEM_PREFIX = "system:"
SOFTWARE_PREFIX = "software:"
USES_PREFIX = "uses:"
FINDING_PREFIX = "finding:"
#: A finding without a CVE (#5062 slice 3): a Note on its System, withdrawn on its own (a Note is a
#: container, deleting the System does not take it with it).
NOTE_PREFIX = "finding-note:"
#: The System of a finding whose asset is not an inventory row (#5062: a repository, a cloud resource): created
#: for its findings, deleted once none of them is pushed any more. Never an inventory System's key.
FINDING_SYSTEM_PREFIX = "finding-system:"
#: The outbound key marking a System OpenCTI held before XTM One pushed it (#5082): reused, never deleted.
OPENCTI_OWNED_PREFIX = "opencti-owned:"
#: The description of a System created for the asset of a finding.
FINDING_SYSTEM_DESCRIPTION = "Pushed by XTM One: the asset of a finding (a repository, a cloud resource)."

#: The relationship of an open vulnerability on a System (#4648): System ``has`` Vulnerability.
FINDING_RELATIONSHIP = "has"
#: The identity XTM One authors its findings as (``created_by_ref``); its name is the one the loop
#: guard reads (``xtm_one_authorship.XTM_ONE_AUTHOR_NAME``), so a finding pushed never comes back.
AUTHOR_NAME = "XTM One"
AUTHOR_CLASS = "organization"
#: The sync filter keys of the findings push (#4648): off unless ``push_findings`` is true; ``markings``
#: are the marking definitions (STIX ids) the administrator sets on every object of the push.
PUSH_FINDINGS_FILTER = "push_findings"
MARKINGS_FILTER = "markings"
#: #5533: the findings push reads every open finding its filters keep, page by page to the end (no cap). Only
#: this time budget stops a read early: the findings left wait for the next run and nothing is withdrawn.
FINDINGS_PAGE = 2000
READ_BUDGET_SECONDS = 600.0
_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)

#: The namespace of STIX 2.1 deterministic ids, the one OpenCTI derives its standard ids with.
STIX_NAMESPACE = uuid.UUID("00abedb4-aa42-466c-9c01-fed23315a9b7")
#: The namespace of the connector id XTM One registers on an OpenCTI (stable per XTM One instance).
CONNECTOR_NAMESPACE = uuid.UUID("3f0b9a52-6c55-4f0e-9d0b-6f6f1c1f4648")
#: The connector XTM One registers: its name and type in OpenCTI's connector list.
CONNECTOR_NAME = "XTM One"
CONNECTOR_TYPE = "EXTERNAL_IMPORT"
#: OpenCTI's STIX extension: carries ``opencti_operation`` on a deletion.
OPENCTI_EXTENSION = "extension-definition--ea279b3e-5c71-4632-ac08-831c66a786ba"
#: Objects per bundle at most (#5270): a run of any size is sent whole, a bundle at a time. 5,000-object bundles
#: of several MB timed out on ctem.one; a few hundred objects is the size OpenCTI's workers ingest without stalling.
BUNDLE_SIZE = 300
#: Serialized bytes per bundle at most (#5270): a finding unit is about 1 to 2 KB, so the object cap binds first on
#: findings and this one on large System bodies.
BUNDLE_MAX_BYTES = 512_000
#: Seconds before a ``stixBundlePush`` is retried once (#5270): a timeout or a proxy 5xx is often gone by then.
PUSH_RETRY_BACKOFF = 5.0
#: Bundle errors kept on the run (#5270): the card lists them, the rest are counted.
BUNDLE_ERRORS_KEPT = 20


def _stix_uuid(data: Mapping[str, Any]) -> str:
    # RFC 8785 for a flat object of strings (or a list of strings): sorted keys, no spaces, UTF-8 as is.
    canonical = json.dumps(dict(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return str(uuid.uuid5(STIX_NAMESPACE, canonical))


def system_stix_id(name: str) -> str:
    """The standard id OpenCTI gives a System named *name* (``identity``: name lower-cased, class)."""
    return f"identity--{_stix_uuid({'name': str(name).lower().strip(), 'identity_class': 'system'})}"


def software_stix_id(body: Mapping[str, Any]) -> str:
    """The standard id of a Software observable (name lower-cased, cpe, swid, vendor, version)."""
    data: dict[str, Any] = {}
    for field_name in ("name", "cpe", "swid", "vendor", "version"):
        value = str(body.get(field_name) or "").strip()
        if value:
            data[field_name] = value.lower() if field_name == "name" else value
    return f"software--{_stix_uuid(data)}"


def relationship_stix_id(relationship_type: str, source_ref: str, target_ref: str) -> str:
    """The standard id of a relationship without start or stop time."""
    data = {"relationship_type": relationship_type, "source_ref": source_ref, "target_ref": target_ref}
    return f"relationship--{_stix_uuid(data)}"


def vulnerability_stix_id(cve: str) -> str:
    """The standard id OpenCTI gives a Vulnerability (its name lower-cased)."""
    return f"vulnerability--{_stix_uuid({'name': str(cve).lower().strip()})}"


def author_stix_id() -> str:
    """The standard id of the identity XTM One authors its findings as."""
    return f"identity--{_stix_uuid({'name': AUTHOR_NAME.lower(), 'identity_class': AUTHOR_CLASS})}"


_OPAQUE_ID = re.compile(r"^[0-9a-f-]{32,}$", re.IGNORECASE)


def _finding_asset_name(keys: Iterable[str]) -> str:
    """The name of a finding's asset outside the inventory: its first key a person reads (never a bare hex id)."""
    names = [" ".join(str(k or "").split()) for k in keys]
    return next((n for n in names if n and not _OPAQUE_ID.match(n)), next((n for n in names if n), ""))


def finding_system_key(name: str) -> str:
    """The outbound key of the System XTM One creates for the asset of a finding outside the inventory."""
    return f"{FINDING_SYSTEM_PREFIX}{_fold(name)}"


def finding_key(asset_name: str, cve: str) -> str:
    return f"{FINDING_PREFIX}{_fold(asset_name)}|{cve.strip().upper()}"


def is_cve_finding(finding: Mapping[str, Any]) -> bool:
    """Whether *finding* is sent as a Vulnerability and its ``has``; any other one is a Note."""
    key = str(finding.get("finding_key") or "").strip()
    return finding.get("kind") in ("vulnerability", "code_flaw") and bool(_CVE.match(key))


def note_key(asset_name: str, key: str) -> str:
    """The outbound key of a finding without a CVE, sent as a Note on its System (#5062 slice 3)."""
    return f"{NOTE_PREFIX}{_fold(asset_name)}|{_fold(key)}"


def note_stix_id(asset_name: str, key: str) -> str:
    """The STIX id XTM One gives the Note of a finding: fixed per System and finding key, so a run upserts it.

    OpenCTI keeps it as an alias of the Note (``x_opencti_stix_ids``), which the read by ``ids`` matches.
    """
    return f"note--{_stix_uuid({'system': _fold(asset_name), 'finding': _fold(key)})}"


def connector_id(instance_id: str) -> str:
    """The connector id XTM One registers on the OpenCTI: fixed for one XTM One instance."""
    return str(uuid.uuid5(CONNECTOR_NAMESPACE, f"organization-context:{instance_id}"))


def _fold(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def system_key(name: str) -> str:
    return f"{SYSTEM_PREFIX}{_fold(name)}"


def software_key(vendor: str, product: str, version: str) -> str:
    return f"{SOFTWARE_PREFIX}{_fold(vendor)}|{_fold(product)}|{_fold(version)}"


def uses_key(asset_name: str, software: str) -> str:
    return f"{USES_PREFIX}{_fold(asset_name)}|{software.removeprefix(SOFTWARE_PREFIX)}"


def system_body(asset: Any, *, taxonomy: bool) -> dict[str, Any]:
    """The OpenCTI System input of *asset*: its name, and with *taxonomy* the #19943 attributes it states.

    A derived criticality is no statement (#7321): written, it would come back from OpenCTI as a declared one.
    """
    body: dict[str, Any] = {"name": str(asset.name)}
    if not taxonomy:
        return body
    for field_name, attribute in SYSTEM_FIELDS.items():
        read = stated_criticality(asset) if field_name == "criticality" else getattr(asset, field_name, "")
        value = str(read or "").strip()
        if value.casefold() not in _UNSET:
            body[attribute] = value
    return body


def software_body(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The OpenCTI Software observable input of one installation (STIX 2.1: name, vendor, version, cpe)."""
    body: dict[str, Any] = {"name": str(entry.get("product") or "").strip()}
    for field_name in ("vendor", "version", "cpe"):
        value = str(entry.get(field_name) or "").strip()
        if value and value.casefold() != "unknown":
            body[field_name] = value
    return body


def _patch(body: dict[str, Any], current: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``fieldPatch`` edits that bring *current* to *body* (only the attributes *body* states)."""
    return [
        {"key": key, "value": [value]}
        for key, value in body.items()
        if str(current.get(key) or "").strip().casefold() != str(value).strip().casefold()
    ]


@dataclass(frozen=True)
class SystemName:
    """The one OpenCTI System of a merged XTM One asset (#5082): its name, its other names, its origin."""

    name: str
    aliases: tuple[str, ...] = ()
    #: The name is the one of the asset's OpenCTI record: the System OpenCTI holds, reused, never deleted.
    from_opencti: bool = False


def canonical_systems(assets: Mapping[str, Iterable[Mapping[str, Any]]]) -> dict[str, SystemName]:
    """``{XTM One asset id: SystemName}`` of every merged asset (pure, #5082).

    One System per merged asset, whatever its records call it: the name of its OpenCTI record when it has
    one (the System OpenCTI already holds), else the lowest of its records' names in case-folded order; every
    other name is an alias. Two records "MacBook-Pro-de-Sandy" (a hostname) and "MacBook Pro de Sandy" (a
    device name) of one asset are one System, never two.
    """
    out: dict[str, SystemName] = {}
    for asset_id, rows in assets.items():
        names: dict[str, str] = {}
        octi = ""
        for row in rows:
            name = " ".join(str(row.get("name") or "").split())
            if not name:
                continue
            names.setdefault(_fold(name), name)
            if not octi and str(row.get("source") or "").strip().casefold() == "opencti":
                octi = name
        if not names:
            continue
        canonical = octi or names[min(names)]
        aliases = tuple(sorted(n for k, n in names.items() if k != _fold(canonical)))
        out[str(asset_id)] = SystemName(canonical, aliases, bool(octi))
    return out


def name_index(systems: Mapping[str, SystemName]) -> dict[str, SystemName]:
    """``{folded record name: SystemName}``: each name of a merged asset to the asset's one System (pure)."""
    out: dict[str, SystemName] = {}
    for system in systems.values():
        for name in (system.name, *system.aliases):
            out.setdefault(_fold(name), system)
    return out


def selected_asset_names(
    profile: OrganizationProfile,
    filters: dict[str, Any] | None = None,
    names: Mapping[str, SystemName] | None = None,
) -> dict[str, str]:
    """Folded name -> System name of the assets the outbound filters select (``opencti`` rows never pushed back).

    With *names* (:func:`name_index`), each record name maps to its merged asset's one System name (#5082).
    """
    out: dict[str, str] = {}
    for asset in getattr(profile, "assets_exposure", None) or []:
        if str(asset.source or "").strip().casefold() == "opencti" or not outbound_row_matches(asset, filters):
            continue
        system = (names or {}).get(_fold(asset.name))
        out[_fold(asset.name)] = system.name if system else str(asset.name)
    return out


def plan_opencti_outbound(
    profile: OrganizationProfile,
    installed: Mapping[str, Iterable[Mapping[str, Any]]],
    current: Mapping[str, Mapping[str, Any]],
    outbound_ids: Mapping[str, str],
    filters: dict[str, Any] | None = None,
    *,
    taxonomy: bool = True,
    names: Mapping[str, SystemName] | None = None,
) -> OutboundPlan:
    """XTM One assets and their software -> OpenCTI Systems, Software and ``uses`` (#1982 S3, no I/O).

    *installed* maps an asset's folded name to its installations (vendor, product, version, cpe);
    *current* maps each id of *outbound_ids* OpenCTI still holds to the object as read (an id it no
    longer holds is absent: its key is forgotten and the object created again).

    With *names* (:func:`name_index`, #5082) one System is written per merged XTM One asset: every row of
    the asset maps to its canonical name, its other names go to ``x_opencti_aliases``, and an asset whose
    canonical name is its OpenCTI record's (the System OpenCTI holds) is never created nor deleted by this
    sync. A System this sync created under a name that is now an alias is released (forgotten, never deleted).
    """
    plan = OutboundPlan(platform="opencti")
    wanted: set[str] = set()
    aliased: set[str] = set()
    # #7292: an object whose deletion is on its way is no longer there for a plan that wants it: it is sent again.
    leaving = deletions_of.deletion_attempts(outbound_ids)
    for asset in getattr(profile, "assets_exposure", None) or []:
        if str(asset.source or "").strip().casefold() == "opencti":
            plan.skipped.append(asset.name)
            continue
        if not outbound_row_matches(asset, filters):
            continue
        system = (names or {}).get(_fold(asset.name))
        name = system.name if system else str(asset.name)
        aliased.update(_fold(a) for a in (system.aliases if system else ()))
        key = system_key(name)
        first = key not in wanted
        wanted.add(key)
        if first:
            body = system_body(asset, taxonomy=taxonomy)
            body["name"] = name
            if system and system.aliases:
                body["x_opencti_aliases"] = list(system.aliases)
            system_id = outbound_ids.get(key, "")
            node = current.get(system_id) if system_id and key not in leaving else None
            if system and system.from_opencti:
                # #5082: the System OpenCTI already holds is reused: its name and aliases only, never deleted.
                plan.opencti_owned.append(_fold(name))
                if node is None:
                    plan.create.append((name, stated_criticality(asset)))
                    plan.bodies[name] = {k: v for k, v in body.items() if k in ("name", "x_opencti_aliases")}
            elif node is None:
                plan.create.append((name, stated_criticality(asset)))
                plan.bodies[name] = {**body, "description": SYSTEM_DESCRIPTION}
            elif edits := _patch({k: v for k, v in body.items() if k != "x_opencti_aliases"}, node):
                plan.update.append((system_id, name, stated_criticality(asset)))
                plan.patches[name] = edits
        for entry in installed.get(_fold(asset.name), ()):
            soft = software_body(entry)
            if not soft["name"]:
                continue
            s_key = software_key(soft.get("vendor", ""), soft["name"], soft.get("version", ""))
            r_key = uses_key(name, s_key)
            if s_key not in wanted:
                wanted.add(s_key)
                s_id = outbound_ids.get(s_key, "")
                if not (s_id and s_id in current):
                    plan.software.append((s_key, soft))
            if r_key in wanted:
                continue
            wanted.add(r_key)
            r_id = outbound_ids.get(r_key, "")
            if not (r_id and r_id in current) or r_key in leaving:
                plan.relations.append((r_key, key, s_key))
    deleted_systems: set[str] = set()
    shared_systems = _shared_systems(outbound_ids, current)
    for key, object_id in outbound_ids.items():
        if key in wanted or object_id not in current:
            continue
        if key.startswith(SYSTEM_PREFIX):
            folded = key.removeprefix(SYSTEM_PREFIX)
            if folded in aliased or f"{OPENCTI_OWNED_PREFIX}{folded}" in outbound_ids:
                # #5082: a duplicate System an earlier run created under a name now an alias, or the System
                # OpenCTI holds for the asset: left in OpenCTI, forgotten by this sync.
                plan.released.extend([key, f"{OPENCTI_OWNED_PREFIX}{folded}"])
                continue
            if folded in shared_systems or deletions_of.is_shared(key, outbound_ids, current):
                plan.shared.append(key)
                continue
            plan.delete.append((key, object_id))
            deleted_systems.add(key.removeprefix(SYSTEM_PREFIX))
    for key, object_id in outbound_ids.items():
        if key in wanted or object_id not in current or not key.startswith(USES_PREFIX):
            continue
        # A System deleted takes its relationships with it: only the others are deleted one by one.
        if key.removeprefix(USES_PREFIX).split("|", 1)[0] in deleted_systems:
            continue
        if deletions_of.is_shared(key, outbound_ids, current):
            plan.shared.append(key)
        else:
            plan.relations_delete.append((key, object_id))
    plan.released = sorted(
        {
            *plan.released,
            *(k for k in outbound_ids if k.startswith(SOFTWARE_PREFIX) and k not in wanted),
            *(
                k
                for k in outbound_ids
                if k.startswith(USES_PREFIX) and k.split("|", 1)[0][len(USES_PREFIX) :] in aliased
            ),
        }
    )
    plan.relations_delete = [(k, o) for k, o in plan.relations_delete if k not in plan.released]
    plan.shared = [k for k in plan.shared if k not in plan.released]
    return plan


def _shared_systems(ids: Mapping[str, str], current: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The folded names of the Systems one of whose tracked relationships someone else wrote too (#7292).

    Deleting a System takes its relationships with it, so such a System is kept.
    """
    return {
        key.split(":", 1)[1].split("|", 1)[0]
        for key in ids
        if key.startswith((USES_PREFIX, FINDING_PREFIX)) and deletions_of.is_shared(key, ids, current)
    }


def finding_markings(filters: Mapping[str, Any] | None) -> list[str]:
    """The marking definitions (STIX ids) the sync's filters set on the findings it pushes."""
    raw = (filters or {}).get(MARKINGS_FILTER)
    items = raw if isinstance(raw, list) else ([raw] if raw else [])
    return list(dict.fromkeys(str(m).strip() for m in items if str(m).strip().startswith("marking-definition--")))


def pushes_findings(filters: Mapping[str, Any] | None) -> bool:
    """Whether the sync pushes the open vulnerabilities of its Systems (off by default, #4648)."""
    return (filters or {}).get(PUSH_FINDINGS_FILTER) is True


def finding_filter(filters: Mapping[str, Any] | None) -> Any:
    """The read filter of the findings push (#4944): the ``finding_*`` keys every destination takes.

    Every open finding the card's ``finding_*`` keys select, as the OpenCRQ and OpenAEV pushes read them
    (#5062): what OpenCTI cannot receive yet (a finding without a CVE, a code flaw) is read so the run counts
    it as a skip with its reason, never dropped unseen. The asset is matched on the pushed Systems by name or
    identity key, so no stable-asset rule applies.
    """
    from app.services import exposure_distribution_opencrq as shared

    return shared.finding_filter(filters)


def plan_opencti_findings(
    plan: OutboundPlan,
    findings: Iterable[Mapping[str, Any]],
    selected: Mapping[str, str],
    current: Mapping[str, Mapping[str, Any]],
    outbound_ids: Mapping[str, str],
    filters: Mapping[str, Any] | None = None,
    *,
    partial: bool = False,
    inventory: Collection[str] | None = None,
    wanted: set[str] | None = None,
) -> OutboundPlan:
    """Add to *plan* the open findings of the pushed Systems and the withdrawal of the fixed ones (no I/O).

    #5592: a run that plans its findings page by page passes one *wanted* set to every page (with *partial*, no
    withdrawal), then calls it once more with no finding and *partial* false to plan the withdrawals of a whole
    read: a finding met on an earlier page is planned once, and only what no page wanted is withdrawn.

    With *inventory* (the folded names of every inventory row, selected or not), a finding whose asset is no
    inventory row (a repository, a cloud resource, #5062) gets a System of its own, named by its asset key,
    created for its findings and deleted once none is pushed; a finding on an inventory row the card's asset
    filters leave out stays ``asset_not_pushed``. Without it, only the inventory's Systems carry findings.

    *findings* are exposure findings (``asset_key``, ``finding_key``, ``identity_keys``, ``state``,
    ``kind``, ``title``, ``severity``, ``cvss``, ``source_provider``, ``source_link``); one is pushed
    when the sync pushes findings, it is an open vulnerability named by a CVE and its asset is one
    of *selected* (folded name -> name) by its asset key or an identity key. A ``has`` this sync
    created whose finding is no longer pushed (fixed, gone, out of the filters, push turned off) is
    withdrawn; the Vulnerability itself is shared and never deleted. With *partial* (the read stopped at
    its time budget, #5533) nothing is withdrawn: a finding the run did not read is not a finding gone.
    """
    wanted = set() if wanted is None else wanted
    leaving = deletions_of.deletion_attempts(outbound_ids)  # #7292: wanted again, sent again
    plan.markings = finding_markings(filters)
    plan.findings_partial = partial
    skipped: dict[str, int] = {}
    in_scope = 0
    if pushes_findings(filters):
        for finding in findings:
            if finding.get("state", "open") != "open":
                continue
            in_scope += 1
            raw_key = str(finding.get("finding_key") or "").strip()
            cve = raw_key.upper()
            # #5062: each finding that stays home is counted with its reason, the card says why.
            if finding.get("kind") == "secret" or not raw_key:
                skipped["kind_not_supported"] = skipped.get("kind_not_supported", 0) + 1
                continue
            keys = [str(finding.get("asset_key") or ""), *(str(k) for k in finding.get("identity_keys") or [])]
            name = next((selected[_fold(k)] for k in keys if _fold(k) in selected), "")
            parent = system_key(name)
            if not name:
                own = _finding_asset_name(keys)
                if inventory is None or not own or any(_fold(k) in inventory for k in keys if k):
                    skipped["asset_not_pushed"] = skipped.get("asset_not_pushed", 0) + 1
                    continue
                name, parent = own, finding_system_key(own)
                if parent not in wanted:
                    wanted.add(parent)
                    s_id = outbound_ids.get(parent, "")
                    if not (s_id and s_id in current) or parent in leaving:
                        plan.finding_systems.append((parent, name))
            # A vulnerability named by a CVE is a Vulnerability with a ``has``; any other finding (a code flaw,
            # a misconfiguration, a scanner check) is a Note on the System, never a Vulnerability named by a
            # check id, which would pollute the CVE knowledge (#5062 slice 3).
            # #5136: a code flaw named by a CVE (a dependency alert) is that CVE on the repository's System.
            is_cve = is_cve_finding(finding)
            key = finding_key(name, cve) if is_cve else note_key(name, raw_key)
            if key in wanted:
                continue
            wanted.add(key)
            f_id = outbound_ids.get(key, "")
            if not (f_id and f_id in current) or key in leaving:
                plan.findings.append((key, parent, {**dict(finding), "cve": cve if is_cve else ""}))
    plan.findings_matched = len([k for k in wanted if not k.startswith(FINDING_SYSTEM_PREFIX)])
    plan.findings_in_scope = in_scope
    plan.findings_skipped = dict(sorted(skipped.items()))
    # An inventory row gone whose asset still carries findings: its System stays, now a finding's System (one
    # STIX id per name), never deleted under the findings this run sends on it.
    kept = {k.removeprefix(FINDING_SYSTEM_PREFIX) for k in wanted if k.startswith(FINDING_SYSTEM_PREFIX)}
    if kept and plan.delete:
        plan.released.extend(k for k, _ in plan.delete if k.removeprefix(SYSTEM_PREFIX) in kept)
        plan.delete = [(k, o) for k, o in plan.delete if k.removeprefix(SYSTEM_PREFIX) not in kept]
    if skipped:
        logger.info("OpenCTI findings push: %d in scope, skipped %s", in_scope, plan.findings_skipped)
    if partial:
        return plan
    # A System deleted takes its relationships with it: only the others are withdrawn one by one.
    deleted_systems = {key.removeprefix(SYSTEM_PREFIX) for key, _ in plan.delete}
    shared_systems = _shared_systems(outbound_ids, current)
    for key, object_id in outbound_ids.items():
        if not key.startswith(FINDING_SYSTEM_PREFIX) or key in wanted or object_id not in current:
            continue
        folded = key.removeprefix(FINDING_SYSTEM_PREFIX)
        if folded in selected:
            plan.released.append(key)  # the asset joined the inventory: its System is the inventory's now
            continue
        if folded in shared_systems or deletions_of.is_shared(key, outbound_ids, current):
            plan.shared.append(key)
            continue
        plan.finding_systems_delete.append((key, object_id))  # no pushed finding sits on it any more
        deleted_systems.add(folded)
    for key, object_id in outbound_ids.items():
        if key in wanted or object_id not in current:
            continue
        if key.startswith(NOTE_PREFIX):
            plan.findings_delete.append((key, object_id))  # a Note outlives its System: withdrawn by itself
            continue
        if not key.startswith(FINDING_PREFIX):
            continue
        if key.removeprefix(FINDING_PREFIX).split("|", 1)[0] in deleted_systems:
            continue
        if deletions_of.is_shared(key, outbound_ids, current):
            plan.shared.append(key)
        else:
            plan.findings_delete.append((key, object_id))
    plan.findings_delete_resent = sum(1 for key, _ in plan.findings_delete if key in leaving)
    return plan


async def plan_owned(
    gql: Any, make: Callable[[], OutboundPlan], ids: Mapping[str, str], current: dict[str, dict[str, Any]]
) -> tuple[OutboundPlan, str | None]:
    """The plan *make* answers, its deletions kept to what XTM One alone wrote (#7292); ``(plan, error)``.

    The owners are read for what the plan would delete only, with the relationships a deleted System takes with it.
    """
    plan = make()
    systems = {k.split(":", 1)[1] for k, _ in [*plan.delete, *plan.finding_systems_delete]}
    asked = {
        object_id
        for key, object_id in [
            *plan.delete,
            *plan.finding_systems_delete,
            *plan.relations_delete,
            *plan.findings_delete,
        ]
        if not key.startswith(NOTE_PREFIX)  # its id is XTM One's own: nobody else writes it
    } | {
        object_id
        for key, object_id in ids.items()
        if key.startswith((USES_PREFIX, FINDING_PREFIX))
        and object_id in current
        and key.split(":", 1)[1].split("|", 1)[0] in systems
    }
    if not asked:
        return plan, None
    owners, err = await deletions_of.read_owners(gql, asked)
    if err:
        return plan, err
    deletions_of.annotate(current, owners, asked)
    return make(), None


async def mark_shared(
    gql: Any, plan: OutboundPlan, ids: dict[str, str], current: Mapping[str, Mapping[str, Any]]
) -> str | None:
    """Mark in *ids* what *plan* creates and someone else already wrote in OpenCTI (#7292); an error, else ``None``.

    Read before the push: once merged, an object says who wrote it but no longer who came first.
    """
    draft = dict(ids)
    build_bundle_objects(plan, draft, current)
    prefixes = (SYSTEM_PREFIX, FINDING_SYSTEM_PREFIX, USES_PREFIX, FINDING_PREFIX)
    new = {k: v for k, v in draft.items() if k.startswith(prefixes) and ids.get(k) != v}
    if not new:
        return None
    owners, err = await deletions_of.read_owners(gql, new.values())
    if err:
        return err
    for key, object_id in new.items():
        node = owners.get(object_id)
        if node is None:
            continue
        # A relationship without XTM One's mark may be one a connector writes with the same user.
        unmarked = bool(node.get("relationship_type")) and not deletions_of.marked_ours(node)
        if node["shared"] or unmarked:
            ids[f"{deletions_of.SHARED_PREFIX}{key}"] = object_id
    return None


async def _open_vulnerabilities(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    filters: Mapping[str, Any] | None = None,
    *,
    budget_seconds: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """``(findings, waiting)``: every open vulnerability the push's filters keep, keyset-paged to the end.

    #5533 (replaces the 20,000 cap of #4944): only *budget_seconds* (default :data:`READ_BUDGET_SECONDS`) stops
    the read early; *waiting* is then the number of findings left unread, 0 for a whole read. The findings push
    reads them page by page instead (:func:`finding_pages`, #5592).
    """
    if organization_id is None:
        return [], 0
    pager = finding_pages(db, organization_id, filters, budget_seconds=budget_seconds)
    out: list[dict[str, Any]] = []
    async for page in pager.pages_iter():
        out.extend(page)
    return out, pager.waiting


def finding_pages(
    db: AsyncSession,
    organization_id: uuid.UUID,
    filters: Mapping[str, Any] | None = None,
    *,
    budget_seconds: float | None = None,
    start: Any = None,
    states: tuple[str, ...] = (),
) -> Any:
    """The open vulnerabilities the push's filters keep, :data:`FINDINGS_PAGE` at a time from *start* (#5592).

    With *states*, every finding of the organization in one of them instead, whatever the push's filters.
    """
    from sqlalchemy import select

    from app.models.exposure_finding import ExposureFinding
    from app.services.exposure_distribution import FindingPager
    from app.services.exposure_findings import (
        SCAN_ROWS,
        FindingFilter,
        after_cursor,
        count_after,
        filter_clauses,
        in_index_order,
        scan_end,
        up_to,
    )

    f = ExposureFinding
    flt = FindingFilter(states=states) if states else finding_filter(filters)
    clauses = filter_clauses(organization_id, flt)

    async def fetch(cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        page = select(
            f.id,
            f.external_id,
            f.asset_key,
            f.finding_key,
            f.identity_keys,
            f.state,
            f.kind,
            f.severity,
            f.title,
            f.source_provider,
            f.source_link,
            f.last_seen_at,
        ).where(*clauses)
        if cursor is not None:
            page = page.where(after_cursor(cursor))
        # #6495: one statement walks a bounded number of rows, whatever its filters reject; a page may be short.
        async with in_index_order(db):
            end = await scan_end(db, organization_id, cursor, max(SCAN_ROWS, FINDINGS_PAGE))
            if end is not None:
                page = page.where(up_to(end))
            rows = (await db.execute(page.order_by(f.last_seen_at.desc(), f.id.desc()).limit(FINDINGS_PAGE))).all()
        # ``id`` as text: the gate filter (#5062) matches it, and the bundle never carries a UUID object.
        out: list[dict[str, Any]] = []
        for row in rows:
            item = {**dict(row._mapping), "id": str(row.id)}
            item.pop("last_seen_at", None)
            out.append(item)
        nxt = (rows[-1].last_seen_at, rows[-1].id) if len(rows) >= FINDINGS_PAGE else end
        return out, nxt

    async def count_left(cursor: Any) -> int:
        return await count_after(db, organization_id, flt, cursor)

    budget = READ_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    return FindingPager(fetch, count_left, budget_seconds=budget, start=start)


# --------------------------------------------------------------------------- OpenCTI reads and writes

_READ = (
    "query XtmOutboundRead($filters: FilterGroup) {\n"
    "  systems(first: 500, filters: $filters) { edges { node { id standard_id name %s } } }\n"
    "  stixCyberObservables(first: 500, filters: $filters) { edges { node { id standard_id entity_type } } }\n"
    "  stixCoreRelationships(first: 500, filters: $filters) { edges { node { id standard_id relationship_type } } }\n"
    "  notes(first: 500, filters: $filters) { edges { node { id standard_id x_opencti_stix_ids } } }\n"
    "}\n"
)


async def _taxonomy(gql: Any) -> tuple[bool, str | None]:
    from app.integrations.providers.opencti.systems import _OCTI_SYSTEM_PROBE, opencti_lacks_system_taxonomy

    _, err = await gql(_OCTI_SYSTEM_PROBE, None)
    if not err:
        return True, None
    return (False, None) if opencti_lacks_system_taxonomy(err) else (False, err)


async def _read_current(gql: Any, ids: list[str], taxonomy: bool) -> tuple[dict[str, dict[str, Any]], str | None]:
    """The objects of *ids* OpenCTI still holds, by internal id and by standard id (500 at a time)."""
    attributes = " ".join(SYSTEM_FIELDS.values()) if taxonomy else ""
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        data, err = await gql(_READ % attributes, {"filters": deletions_of.ids_filter(ids[start : start + 500])})
        if err:
            return found, err
        for root in ("systems", "stixCyberObservables", "stixCoreRelationships", "notes"):
            for edge in (data.get(root) or {}).get("edges") or []:
                node = edge.get("node") or {}
                for key in ("id", "standard_id"):
                    if node.get(key):
                        found[str(node[key])] = node
                # A Note keeps the id XTM One gave it as an alias (#5062 slice 3).
                for alias in node.get("x_opencti_stix_ids") or []:
                    found.setdefault(str(alias), node)
    return found, None


def _to_stix_ids(ids: dict[str, str], current: Mapping[str, Mapping[str, Any]]) -> None:
    """Replace an internal id an earlier (direct API) run stored by its object's standard id."""
    for key, object_id in list(ids.items()):
        standard = str((current.get(object_id) or {}).get("standard_id") or "")
        if standard and standard != object_id:
            ids[key] = standard


async def _installations(
    db: AsyncSession, organization_id: uuid.UUID | None, selected: Mapping[str, str]
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Selected asset folded name -> its installations from the asset store (``(map, count)``).

    Only the installations of the assets in *selected* (``selected_asset_names``) are read, in
    batches of :data:`INSTALLATION_NAME_BATCH` names, whatever the estate's size (#3923).
    """
    from sqlalchemy import func, select

    from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware

    if organization_id is None or not selected:
        return {}, 0
    names = sorted({name.strip().lower() for name in selected.values()})
    out: dict[str, list[dict[str, Any]]] = {}
    count = 0
    for start in range(0, len(names), INSTALLATION_NAME_BATCH):
        batch = names[start : start + INSTALLATION_NAME_BATCH]
        rows = (
            await db.execute(
                select(
                    OrganizationAsset.name,
                    OrganizationAssetSoftware.vendor,
                    OrganizationAssetSoftware.product,
                    OrganizationAssetSoftware.version,
                    OrganizationAssetSoftware.cpe,
                )
                .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetSoftware.asset_id)
                .where(OrganizationAssetSoftware.organization_id == organization_id)
                .where(func.lower(func.trim(OrganizationAsset.name)).in_(batch))
                .order_by(OrganizationAsset.name)
            )
        ).all()
        for name, vendor, product, version, cpe in rows:
            out.setdefault(_fold(name), []).append(
                {"vendor": vendor, "product": product, "version": version, "cpe": cpe}
            )
        count += len(rows)
    return out, count


def _profile_installations(profile: OrganizationProfile) -> dict[str, list[dict[str, Any]]]:
    """The software an asset row names (``products``), for an organization whose store holds none."""
    return {
        _fold(asset.name): [{"product": product} for product in asset.products]
        for asset in getattr(profile, "assets_exposure", None) or []
        if asset.products
    }


async def system_names(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, SystemName]:
    """``{folded record name: SystemName}`` of the organization's merged assets (#5082), empty before the import."""
    from app.services.inventory.outbound_opencrq import _xtm_one_assets

    if organization_id is None:
        return {}
    return name_index(canonical_systems(await _xtm_one_assets(db, organization_id)))


async def run_opencti_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, write the assets to OpenCTI with *user_id*'s token (#1982 S3)."""
    from app.services.organization import profile as org_context
    from app.services.organization.opencti import opencti_gql

    gql = await opencti_gql(db, str(user_id))
    if isinstance(gql, str):
        return failed_plan(gql), ids
    taxonomy, err = await _taxonomy(gql)
    if err:
        return failed_plan(err), ids
    current: dict[str, dict[str, Any]] = {}
    if ids:
        current, err = await _read_current(gql, sorted(set(ids.values())), taxonomy)
    if err:
        return failed_plan(err), ids
    row = await org_context.current_version(db)
    profile = await org_context.hydrated_profile(db, row, whole=True)
    filters = getattr(sync, "filters", None) or {}
    names = await system_names(db, getattr(row, "organization_id", None))
    selected = selected_asset_names(profile, filters)
    installed, _count = await _installations(db, getattr(row, "organization_id", None), selected)
    if not installed:
        installed = _profile_installations(profile)

    def make() -> OutboundPlan:
        return plan_opencti_outbound(profile, installed, current, ids, filters, taxonomy=taxonomy, names=names)

    plan, err = await plan_owned(gql, make, ids, current)
    if err:
        return failed_plan(err), ids
    # #5082: the inventory push carries no finding any more; the module's findings push is its own sync. The
    # finding keys an inventory sync still holds (migrated away by s5082findpush1) are left to that sync.
    # Gone from OpenCTI: forgotten, created again by this plan when it is still wanted.
    plan.deletions_confirmed = deletions_of.forget_gone(ids, current)
    _to_stix_ids(ids, current)
    if not apply:
        return plan, ids
    from app.api.v1.platform_settings_helpers import get_platform_settings

    settings_row = await get_platform_settings(db)
    connector, err = await _register(gql, connector_id(str(settings_row.id)))
    if err:
        plan.error, plan.error_kind = f"OpenCTI: {err}"[:500], error_kind(err)
        return plan, ids
    if err := await mark_shared(gql, plan, ids, current):
        plan.error, plan.error_kind = f"OpenCTI: {err}"[:500], error_kind(err)
        return plan, ids
    held = [k for k, v in ids.items() if v in current]
    systems = [str(current[ids[k]].get("id") or "") for k in held if k.startswith(SYSTEM_PREFIX)]
    plan.untracked_uses = await deletions_of.untracked_uses(
        gql, [s for s in systems if s], sum(1 for k in held if k.startswith(USES_PREFIX))
    )
    ids = await _apply(gql, plan, ids, connector=connector, current=current)
    if plan.deletions_refused and not plan.error:
        plan.error, plan.error_kind = f"OpenCTI: {refused_text(plan.deletions_refused)}", "other"
    return plan, ids


def refused_text(count: int) -> str:
    """What a run says of the deletions OpenCTI took and never applied (#7292)."""
    return (
        f"{count} object(s) are still in OpenCTI after their deletion was sent "
        f"{deletions_of.DELETION_ATTEMPTS} times or more. Check that the OpenCTI workers run, and that the user of "
        "the integration may delete knowledge and has a confidence level at least as high as these objects."
    )


# --------------------------------------------------------------------------- the connector and the bundles

_REGISTER = (
    "mutation XtmRegisterConnector($input: RegisterConnectorInput) {\n"
    "  registerConnector(input: $input) { id connector_state }\n"
    "}\n"
)
_WORK_ADD = (
    "mutation XtmWorkAdd($connectorId: String!, $friendlyName: String) {\n"
    "  workAdd(connectorId: $connectorId, friendlyName: $friendlyName) { id }\n"
    "}\n"
)
_BUNDLE_PUSH = (
    "mutation XtmStixBundlePush($connectorId: String!, $bundle: String!, $work_id: String) {\n"
    "  stixBundlePush(connectorId: $connectorId, bundle: $bundle, work_id: $work_id)\n"
    "}\n"
)
#: The answer of an OpenCTI without the connector API this writer needs.
NOT_SUPPORTED = "this OpenCTI does not support connector registration and stixBundlePush: not supported"


def _unsupported(error: str) -> bool:
    lowered = (error or "").lower()
    return "cannot query field" in lowered and any(
        f'"{name}"' in lowered for name in ("registerconnector", "stixbundlepush", "workadd")
    )


async def _register(gql: Any, connector: str) -> tuple[str, str | None]:
    """Register (or refresh) XTM One's connector on the OpenCTI; ``(connector id, error)``."""
    variables = {
        "input": {
            "id": connector,
            "name": CONNECTOR_NAME,
            "type": CONNECTOR_TYPE,
            "scope": [],
            "auto": False,
            "only_contextual": False,
            "playbook_compatible": False,
        }
    }
    data, err = await gql(_REGISTER, variables)
    if err:
        return connector, NOT_SUPPORTED if _unsupported(err) else err
    if not (data.get("registerConnector") or {}).get("id"):
        return connector, "the connector registration answered no id"
    return connector, None


def _marked(obj: dict[str, Any], markings: list[str] | None) -> dict[str, Any]:
    """*obj* with the administrator's markings (#4944): every object of the push carries them."""
    if markings:
        obj["object_marking_refs"] = list(markings)
    return obj


def system_object(name: str, body: Mapping[str, Any], markings: list[str] | None = None) -> dict[str, Any]:
    """The STIX 2.1 identity of a System (``identity_class`` system, the #19943 attributes as is)."""
    obj: dict[str, Any] = {
        "type": "identity",
        "spec_version": "2.1",
        "id": system_stix_id(name),
        "identity_class": "system",
    }
    obj.update({k: v for k, v in body.items() if v not in (None, "")})
    return _marked(obj, markings)


def software_object(body: Mapping[str, Any], markings: list[str] | None = None) -> dict[str, Any]:
    """The STIX 2.1 Software observable of one installation."""
    return _marked({"type": "software", "spec_version": "2.1", "id": software_stix_id(body), **dict(body)}, markings)


def uses_object(system_ref: str, software_ref: str, markings: list[str] | None = None) -> dict[str, Any]:
    """The ``uses`` relationship of one installation."""
    return _marked(
        {
            "type": "relationship",
            "spec_version": "2.1",
            "id": relationship_stix_id(INSTALLATION_RELATIONSHIP, system_ref, software_ref),
            "relationship_type": INSTALLATION_RELATIONSHIP,
            "source_ref": system_ref,
            "target_ref": software_ref,
            "created_by_ref": author_stix_id(),  # #7292: what tells it from the one a connector writes
        },
        markings,
    )


def author_object() -> dict[str, Any]:
    """The identity XTM One authors its findings as (``created_by_ref``)."""
    return {
        "type": "identity",
        "spec_version": "2.1",
        "id": author_stix_id(),
        "name": AUTHOR_NAME,
        "identity_class": AUTHOR_CLASS,
    }


def _external_reference(finding: Mapping[str, Any]) -> dict[str, Any]:
    """The ``xtm-one`` external reference of a finding: its source and its link when it has one."""
    from app.services.xtm_one_authorship import XTM_ONE_SOURCE

    ref: dict[str, Any] = {"source_name": XTM_ONE_SOURCE, "external_id": str(finding.get("cve") or "")}
    source = str(finding.get("source_provider") or "").strip()
    if source:
        ref["description"] = f"Found by {source}"
    link = str(finding.get("source_link") or "").strip()
    if link.startswith(("https://", "http://")):
        ref["url"] = link
    return ref


def vulnerability_object(finding: Mapping[str, Any], markings: list[str]) -> dict[str, Any]:
    """The STIX 2.1 Vulnerability of a finding (its CVE), authored by XTM One with the admin's markings."""
    cve = str(finding.get("cve") or "").upper()
    obj: dict[str, Any] = {
        "type": "vulnerability",
        "spec_version": "2.1",
        "id": vulnerability_stix_id(cve),
        "name": cve,
        "created_by_ref": author_stix_id(),
        "external_references": [{"source_name": "cve", "external_id": cve}],
    }
    if markings:
        obj["object_marking_refs"] = list(markings)
    return obj


def has_object(system_ref: str, finding: Mapping[str, Any], markings: list[str]) -> dict[str, Any]:
    """The ``has`` from a System to the Vulnerability of a finding, with the ``xtm-one`` external reference."""
    target_ref = vulnerability_stix_id(str(finding.get("cve") or ""))
    obj: dict[str, Any] = {
        "type": "relationship",
        "spec_version": "2.1",
        "id": relationship_stix_id(FINDING_RELATIONSHIP, system_ref, target_ref),
        "relationship_type": FINDING_RELATIONSHIP,
        "source_ref": system_ref,
        "target_ref": target_ref,
        "created_by_ref": author_stix_id(),
        "external_references": [_external_reference(finding)],
    }
    title = str(finding.get("title") or "").strip()
    if title:
        obj["description"] = title[:500]
    if markings:
        obj["object_marking_refs"] = list(markings)
    return obj


def note_object(key: str, system_ref: str, finding: Mapping[str, Any], markings: list[str]) -> dict[str, Any]:
    """The STIX 2.1 Note of a finding without a CVE on its System (#5062 slice 3), authored by XTM One.

    Its abstract is the finding's title, its content names the kind, the check, the severity and the source;
    its labels are the kind and the source, so an analyst filters them in OpenCTI.
    """
    asset, check = key.removeprefix(NOTE_PREFIX).split("|", 1)
    kind = str(finding.get("kind") or "finding").strip()
    source = str(finding.get("source_provider") or "").strip()
    title = str(finding.get("title") or "").strip() or str(finding.get("finding_key") or check)
    lines = [f"{kind.replace('_', ' ').capitalize()}: {finding.get('finding_key') or check}"]
    severity = str(finding.get("severity") or "").strip()
    if severity:
        lines.append(f"Severity: {severity}")
    if source:
        lines.append(f"Found by {source}")
    obj: dict[str, Any] = {
        "type": "note",
        "spec_version": "2.1",
        "id": note_stix_id(asset, check),
        "abstract": title[:250],
        "content": "\n".join(lines),
        "object_refs": [system_ref],
        "labels": [label for label in (kind, source) if label],
        "created_by_ref": author_stix_id(),
        "external_references": [_external_reference({**dict(finding), "cve": finding.get("finding_key") or check})],
    }
    if markings:
        obj["object_marking_refs"] = list(markings)
    return obj


def delete_object(stix_id: str, node: Mapping[str, Any] | None = None, relationship_type: str = "") -> dict[str, Any]:
    """A deletion: the object id with OpenCTI's ``opencti_operation: delete`` extension.

    A relationship states its type and its two ends, as *node* (the object as read) holds them: OpenCTI splits a
    bundle before it applies it, and its splitters raise on a relationship without them or drop it (#7292).
    """
    stix_type = stix_id.split("--", 1)[0]
    obj: dict[str, Any] = {"type": stix_type, "spec_version": "2.1", "id": stix_id}
    if stix_type == "relationship":
        obj["relationship_type"] = str((node or {}).get("relationship_type") or relationship_type)
        obj["source_ref"], obj["target_ref"] = deletions_of.ends(node or {})
    obj["extensions"] = {OPENCTI_EXTENSION: {"extension_type": "property-extension", "opencti_operation": "delete"}}
    return obj


def build_bundle_objects(
    plan: OutboundPlan, ids: dict[str, str], current: Mapping[str, Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """The objects of *plan* (``(upserts, deletions, leaving)``), updating *ids* to the STIX ids they carry.

    A System created or patched is sent whole: OpenCTI upserts on its standard id. A ``uses`` is
    sent with its System and Software, so the worker resolves both ends in the same bundle.
    The keys of a deleted object stay in *ids*: ``leaving`` maps each deletion's STIX id to the keys to
    mark once the bundle carrying it is accepted; a later read that finds the object gone forgets them.
    """
    upserts: list[dict[str, Any]] = []
    sent: set[str] = set()

    def add(obj: dict[str, Any]) -> None:
        if obj["id"] not in sent:
            sent.add(obj["id"])
            upserts.append(obj)

    for name, _ in plan.create:
        add(system_object(name, plan.bodies[name], plan.markings))
        ids[system_key(name)] = system_stix_id(name)
    for folded in plan.opencti_owned:
        # #5082: kept with the System's id so the run that reads it gone forgets the mark with the System.
        ids[f"{OPENCTI_OWNED_PREFIX}{folded}"] = ids.get(f"{SYSTEM_PREFIX}{folded}") or system_stix_id(folded)
    for _system_id, name, _ in plan.update:
        node = current.get(_system_id) or {}
        body: dict[str, Any] = {"name": str(node.get("name") or name), "description": SYSTEM_DESCRIPTION}
        body.update({edit["key"]: edit["value"][0] for edit in plan.patches.get(name, [])})
        add(system_object(name, body, plan.markings))
    software_ids: dict[str, str] = {}
    for key, soft in plan.software:
        obj = software_object(soft, plan.markings)
        add(obj)
        software_ids[key] = obj["id"]
        ids[key] = obj["id"]
    if plan.relations:
        add(author_object())
    for key, from_key, to_key in plan.relations:
        source_ref = ids.get(from_key) or ""
        target_ref = software_ids.get(to_key) or ids.get(to_key) or ""
        if not (source_ref.startswith("identity--") and target_ref.startswith("software--")):
            continue  # an id an earlier run stored that OpenCTI no longer answers: created again next run
        obj = uses_object(source_ref, target_ref, plan.markings)
        add(obj)
        ids[key] = obj["id"]
    for key, name in plan.finding_systems:
        # #5082: a findings push names the System of a merged asset minimal (name, aliases): an inventory System
        # already there keeps its own description.
        body = plan.bodies.get(name) or {"name": name, "description": FINDING_SYSTEM_DESCRIPTION}
        add(system_object(name, body, plan.markings))
        ids[key] = system_stix_id(name)
    if plan.findings:
        add(author_object())
    for key, from_key, finding in plan.findings:
        system_ref = ids.get(from_key) or ""
        if not system_ref.startswith("identity--"):
            continue  # its System is not in OpenCTI yet: sent with the next run
        if key.startswith(NOTE_PREFIX):
            obj = note_object(key, system_ref, finding, plan.markings)
            add(obj)
            ids[key] = obj["id"]
            continue
        add(vulnerability_object(finding, plan.markings))
        obj = has_object(system_ref, finding, plan.markings)
        add(obj)
        ids[key] = obj["id"]

    def stix_id(object_id: str) -> str:
        # A plan made on ids an earlier run stored as internal ids: delete by the standard id.
        return str((current.get(object_id) or {}).get("standard_id") or object_id)

    deletions: list[dict[str, Any]] = []
    leaving: dict[str, list[str]] = {}

    def delete(key: str, object_id: str, *extra: str) -> None:
        kind = INSTALLATION_RELATIONSHIP if key.startswith(USES_PREFIX) else FINDING_RELATIONSHIP
        obj = delete_object(stix_id(object_id), current.get(object_id), kind)
        if obj["type"] == "relationship" and not (obj["source_ref"] and obj["target_ref"]):
            logger.warning("OpenCTI deletion of %s not sent: the relationship was read without its ends", obj["id"])
            return
        if obj["id"] not in leaving:
            deletions.append(obj)
        leaving.setdefault(obj["id"], []).extend([key, *extra])

    for key, object_id in [*plan.relations_delete, *plan.findings_delete]:
        delete(key, object_id)
    for key, object_id in [*plan.delete, *plan.finding_systems_delete]:
        name = key.removeprefix(SYSTEM_PREFIX).removeprefix(FINDING_SYSTEM_PREFIX)
        prefixes = (f"{USES_PREFIX}{name}|", f"{FINDING_PREFIX}{name}|")
        delete(key, object_id, *[k for k in ids if k.startswith(prefixes)])  # its uses and has go with it
    for key in [*plan.released, *plan.shared]:
        ids.pop(key, None)  # left in OpenCTI: no asset runs it any more, or someone else writes it too
    return upserts, deletions, leaving


def _refs(obj: Mapping[str, Any]) -> list[str]:
    """The ids *obj* points at: the ends of a relationship, a Note's objects, its author."""
    refs = [str(obj.get(k) or "") for k in ("created_by_ref", "source_ref", "target_ref")]
    refs.extend(str(r) for r in obj.get("object_refs") or [])
    return [r for r in refs if r]


def _size(obj: Mapping[str, Any]) -> int:
    return len(json.dumps(obj).encode())


def bundles(
    objects: list[dict[str, Any]],
    size: int = BUNDLE_SIZE,
    max_bytes: int = BUNDLE_MAX_BYTES,
    *,
    grouped: bool = True,
) -> list[dict[str, Any]]:
    """*objects* cut into self-contained STIX bundles, each with a deterministic id (#5270).

    A relationship or a Note travels with the objects of *objects* it points at (its System, its Vulnerability,
    its Software, its author), copied into each bundle that needs them: OpenCTI upserts on the standard id, so a
    copy is no duplicate, and a worker never waits on a reference another bundle carries. An object some other
    object points at is sent with it only; one nobody points at is sent on its own. A bundle holds at most *size*
    objects and *max_bytes* serialized bytes; a single unit over either is sent alone. Deletions are cut in
    their own order (*grouped* false): a deletion never needs the object it points at, and moving a System's
    deletion before its relationships' would make OpenCTI delete them twice.
    """
    by_id = {o["id"]: o for o in objects}
    referenced = {r for o in objects for r in _refs(o) if r in by_id and r != o["id"]} if grouped else set()
    out: list[dict[str, Any]] = []
    chunk: list[dict[str, Any]] = []
    held: set[str] = set()
    used = 0

    def flush() -> None:
        nonlocal chunk, held, used
        if chunk:
            bundle_id = f"bundle--{_stix_uuid({'objects': [o['id'] for o in chunk]})}"
            out.append({"type": "bundle", "id": bundle_id, "objects": chunk})
        chunk, held, used = [], set(), 0

    for obj in objects:
        if obj["id"] in referenced:
            continue  # sent with what points at it
        unit_ids = [r for r in _refs(obj) if r in by_id and r != obj["id"]] if grouped else []
        # A dependency's own references first (a System's author has none today; kept general).
        deps: list[str] = []
        for ref in unit_ids:
            for inner in [*(r for r in _refs(by_id[ref]) if r in by_id and r != ref), ref]:
                if inner not in deps:
                    deps.append(inner)
        new = [by_id[d] for d in deps if d not in held]
        if obj["id"] not in held:
            new.append(obj)
        cost = sum(_size(o) for o in new)
        if chunk and (len(chunk) + len(new) > size or used + cost > max_bytes):
            flush()
            new = [by_id[d] for d in deps] + [obj]
            cost = sum(_size(o) for o in new)
        for o in new:
            if o["id"] not in held:
                held.add(o["id"])
                chunk.append(o)
        used += cost
    flush()
    return out


#: The kinds of a push error the card tells apart (#5270): only ``auth`` and ``connection`` send the
#: administrator to the integration's Base URL and token.
ERROR_KINDS = ("timeout", "overload", "auth", "connection", "other")


_CARD_KINDS: dict[FailureKind, str] = {
    FailureKind.TIMEOUT: "timeout",
    FailureKind.THROTTLED: "overload",
    FailureKind.UNAVAILABLE: "overload",
    FailureKind.SERVER_ERROR: "overload",
    FailureKind.NO_CREDENTIAL: "auth",
    FailureKind.CREDENTIAL_REFUSED: "auth",
    FailureKind.UNREACHABLE: "connection",
}


def error_kind(error: str) -> str:
    """The kind of an OpenCTI failure, as :data:`ERROR_KINDS` names them (#5270): what it carries, never its words."""
    if not error:
        return ""
    kind = kind_of(error)
    return _CARD_KINDS.get(kind, "other") if kind is not None else "other"


def failed_plan(error: str) -> OutboundPlan:
    """The plan of a run stopped by *error* before it wrote anything."""
    return OutboundPlan(platform="opencti", error=f"OpenCTI: {error}"[:500], error_kind=error_kind(error))


def _retryable(error: str) -> bool:
    return error_kind(error) in ("timeout", "overload")


async def _push(gql: Gql, connector: str, bundle: Mapping[str, Any], work_id: str | None) -> str | None:
    """Send one bundle; a timeout or a 5xx is sent once more after :data:`PUSH_RETRY_BACKOFF` seconds.

    Sending a bundle twice is safe: every object carries its deterministic id, so the second is an upsert.
    """
    import asyncio

    variables = {"connectorId": connector, "bundle": json.dumps(bundle), "work_id": work_id}
    _, err = await gql(_BUNDLE_PUSH, variables)
    if err and _retryable(err):
        await asyncio.sleep(PUSH_RETRY_BACKOFF)
        _, err = await gql(_BUNDLE_PUSH, variables)
    return err


async def _apply(
    gql: Any,
    plan: OutboundPlan,
    ids: dict[str, str],
    *,
    connector: str,
    current: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Send *plan* as STIX bundles to XTM One's connector queue: one work, no knowledge mutation.

    A bundle that fails (after its retry) never stops the others (#5270): the keys of the objects it alone
    carried go back to what they were before the run, so the next run plans them again, and the plan counts
    the findings of the failed bundles (``findings_failed``, ``findings_delete_failed``).
    """
    from datetime import UTC, datetime

    before = dict(ids)
    attempts = deletions_of.deletion_attempts(ids)
    planned = [
        k for k, _ in [*plan.delete, *plan.relations_delete, *plan.findings_delete, *plan.finding_systems_delete]
    ]
    plan.deletions_refused = sum(1 for k in planned if attempts.get(k, 0) >= deletions_of.DELETION_ATTEMPTS)
    first_sent = {k for k, _ in plan.findings_delete if k not in attempts}
    upserts, deletions, leaving = build_bundle_objects(plan, ids, current or {})
    if not (upserts or deletions):
        return ids
    data, err = await gql(_WORK_ADD, {"connectorId": connector, "friendlyName": "XTM One organization inventory"})
    if err:
        plan.error = f"OpenCTI: {NOT_SUPPORTED if _unsupported(err) else err}"[:500]
        plan.error_kind = error_kind(err)
        plan.findings_failed = len(plan.findings)
        plan.findings_delete_failed = len(first_sent)
        _restore(ids, before, {str(o["id"]) for o in upserts})
        return ids  # no deletion was sent: the next run plans them again
    work_id = str((data.get("workAdd") or {}).get("id") or "") or None
    plan.push_volume = push_volume(plan)
    # Upserts first, deletions after: a System deleted never comes back through a later bundle.
    sent = [*bundles(upserts), *bundles(deletions, grouped=False)]
    plan.bundles_total = len(sent)
    plan.push_objects = sum(len(b["objects"]) for b in sent)
    accepted: set[str] = set()
    failed: set[str] = set()
    errors: list[dict[str, str]] = []
    kinds: list[str] = []
    for bundle in sent:
        body = json.dumps(bundle)
        plan.push_bytes += len(body.encode())
        err = await _push(gql, connector, bundle, work_id)
        objects = {str(o["id"]) for o in bundle["objects"]}
        if err:
            failed |= objects
            kinds.append(error_kind(err))
            message = NOT_SUPPORTED if _unsupported(err) else err
            errors.append({"bundle": bundle["id"], "error": message[:500], "at": datetime.now(UTC).isoformat()})
        else:
            accepted |= objects
            keys = [k for o in bundle["objects"] for k in leaving.get(str(o["id"]), ())]
            plan.deletions_sent += deletions_of.mark_sent(ids, keys, attempts)
    lost = failed - accepted
    # A finding is sent when its has (or Note) reached OpenCTI; one its bundle lost is planned again next run.
    plan.findings_failed = len([k for k, _p, _f in plan.findings if ids.get(k) in lost])
    # An object deleted by an earlier run and wanted again was sent whole: its deletion is no longer awaited.
    resent = {k for k, _, _ in [*plan.relations, *plan.findings]} | {k for k, _ in plan.finding_systems}
    for key in resent | {system_key(name) for name, _ in plan.create}:
        if ids.get(key) in accepted:
            deletions_of.clear_sent(ids, key, attempts)
    _restore(ids, before, lost)
    plan.bundles_failed = len(errors)
    plan.bundle_errors = errors[:BUNDLE_ERRORS_KEPT]
    # Not accepted, which is not "not applied": an accepted deletion keeps its key until a read confirms it.
    plan.findings_delete_failed = sum(1 for k in first_sent if k not in attempts)
    if errors:
        plan.error_kind = max(set(kinds), key=kinds.count)
        first = errors[0]
        message = f"OpenCTI: {len(errors)} of {len(sent)} bundles failed. {first['bundle']}: {first['error']}"
        plan.error = message[:500]
    logger.info(
        "OpenCTI push: %d bundle(s), %d failed, %d object(s), %d byte(s)",
        len(sent),
        len(errors),
        plan.push_objects,
        plan.push_bytes,
    )
    return ids


def push_volume(plan: OutboundPlan) -> dict[str, dict[str, int]]:
    """The findings a run sends, by source and by kind (``cve``: Vulnerability + has, ``note``), #5270."""
    by_source: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for key, _parent, finding in plan.findings:
        source = str(finding.get("source_provider") or "unknown").strip() or "unknown"
        kind = "note" if key.startswith(NOTE_PREFIX) else "cve"
        by_source[source] = by_source.get(source, 0) + 1
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {"by_source": dict(sorted(by_source.items())), "by_kind": dict(sorted(by_kind.items()))}


def _restore(ids: dict[str, str], before: Mapping[str, str], lost: Collection[str]) -> None:
    """Put back the keys this run pointed at an object of *lost* (never accepted) to their value before it."""
    if not lost:
        return
    for key in [k for k, v in ids.items() if v in lost and before.get(k) != v]:
        if key in before:
            ids[key] = before[key]
        else:
            ids.pop(key, None)
