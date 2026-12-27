# SPDX-License-Identifier: Apache-2.0

"""Outbound syncs of the organization profile: XTM One is the master (#1134 S3).

A sync has one direction and one master, never a free two-way merge:

- ``inbound`` (the default): the platform is the master; its rows are
  read-only in the profile (``organization_context_import``);
- ``outbound``: the XTM One list (typed, CSV, API or agent-maintained) is the
  master; the platform rows this sync CREATED follow it (created, updated,
  deleted to match). ``OrganizationContextSync.outbound_ids`` holds them,
  keyed on the XTM One row; a platform row the sync did not create is never
  touched.

:data:`DIRECTIONS` is the support matrix read from the platform APIs the
providers call today; a pair without ``outbound`` names why. :func:`plan_outbound`
is the pure rule of the primary assets pushed to OpenCRQ as PRIMARY assets (#5263);
:func:`run_outbound` writes it with the owner's token, like an inbound run.

Since #1501 an AI system is an asset of category ``ai_target``: an outbound
``assets`` sync to ``openaev`` pushes the AI target assets XTM One owns (typed,
CSV, API or agent rows) to OpenAEV's ``/api/ai_targets``; endpoints and every
other category stay inbound only (:func:`plan_ai_target_outbound`).

Since #1982 S1 an outbound ``asset_groups`` sync to ``openaev`` pushes the asset
groups XTM One owns to OpenAEV's ``/api/asset_groups``, their members resolved to
the OpenAEV assets they are linked to (:func:`plan_asset_group_outbound`), and an
outbound sync's ``filters`` select the rows it pushes the way an import's select
the rows it reads (:func:`outbound_row_matches`): a row leaving the filter is
deleted from the platform only when this sync created it.

Since #1982 S3 an outbound ``assets`` sync to ``opencti`` pushes the assets XTM One
owns as Systems, their software as Software observables and each installation as
a ``uses`` relationship (``inventory.outbound_opencti``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.services.organization.profile import OrganizationProfile, is_platform_source

INBOUND = "inbound"
OUTBOUND = "outbound"
SYNC_DIRECTIONS: tuple[str, ...] = (INBOUND, OUTBOUND)
#: The findings push of a module (#5082): its own outbound sync, apart from the module's inventory (``assets``)
#: push. It sends the findings its filters keep and, for each, the one asset it sits on; it never reads or
#: writes the inventory sync's settings, and the inventory sync never carries a finding.
FINDINGS_SECTION = "findings"
#: The modules a findings push reaches.
FINDINGS_SOURCES: tuple[str, ...] = ("opencti", "opencrq", "openaev")

#: (section, source) -> the directions supported, and why outbound is not (empty when it is).
DIRECTIONS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    # #5263: OpenCRQ is the bidirectional primary-asset source: inbound reads its PRIMARY assets, outbound
    # writes the primary assets XTM One holds as OpenCRQ PRIMARY assets; OpenCRQ's own are never touched.
    ("primary_assets", "opencrq"): ((INBOUND, OUTBOUND), ""),
    # #1501: outbound pushes the AI target assets only; OpenAEV endpoints are owned by its agents.
    ("assets", "openaev"): ((INBOUND, OUTBOUND), ""),
    # #1982 S1: the groups XTM One owns, members linked to OpenAEV assets; OpenAEV's own groups are never touched.
    ("asset_groups", "openaev"): ((INBOUND, OUTBOUND), ""),
    ("pirs", "opencti"): ((INBOUND,), "Planned: OpenCTI PIR writes are not wired for syncs yet."),
    # #1982 S3: the assets XTM One owns as Systems, their software as Software and the installation as
    # ``uses``; only what the sync created is touched, the Systems of OpenCTI's connectors never are.
    ("assets", "opencti"): ((INBOUND, OUTBOUND), ""),
    # #4230: the assets XTM One holds as OpenCRQ supporting assets, written through OpenCRQ's identity
    # matcher (opencrq#669) so an asset OpenCRQ already knows is never duplicated; the inbound side is #4193.
    ("assets", "opencrq"): ((INBOUND, OUTBOUND), ""),
    ("software", "openaev"): ((INBOUND,), "OpenAEV software inventory is read from its agents."),
    # #5082: the findings pushes, outbound only, one per module, apart from the inventory pushes above.
    **{(FINDINGS_SECTION, s): ((OUTBOUND,), "") for s in FINDINGS_SOURCES},
}

#: The outbound filters of a primary-asset push to OpenCRQ (#5263): the OpenCRQ organization and the business
#: value category a created primary asset gets; each may be left empty when the tenant holds exactly one.
PRIMARY_ASSET_TARGET_FILTERS: tuple[str, ...] = ("organization_id", "business_value_category_id")
#: The sections whose outbound run writes OpenAEV AI targets (#1501).
AI_TARGET_SECTIONS: frozenset[str] = frozenset({"assets"})
#: The sections whose outbound run writes OpenAEV asset groups (#1982 S1).
ASSET_GROUP_SECTIONS: frozenset[str] = frozenset({"asset_groups"})
#: The OpenAEV fields of an asset group a PUT copies whole: an update sends OpenAEV's own values back.
_ASSET_GROUP_KEPT_FIELDS: tuple[str, ...] = ("asset_group_tags", "asset_group_dynamic_filter")
#: Outbound filter key -> the row attribute it reads (#1982 S1); a key the row does not carry never excludes it.
OUTBOUND_FILTER_FIELDS: dict[str, str] = {
    "category": "category",
    "subcategory": "subcategory",
    "criticality": "criticality",
    "internet_facing": "internet_facing",
    "environment": "environment",
    "platform": "os_family",
    "source": "source",
}
#: The provider an AI target created from XTM One carries when the row names none (OpenAEV requires one).
DEFAULT_AI_TARGET_PROVIDER = "custom_http"
#: The fields of an OpenAEV AI target the asset row is the master of; every other field of the
#: OpenAEV row (description, tags, system prompt, configuration, token) is sent back as read.
_AI_TARGET_MASTER_FIELDS: tuple[str, ...] = (
    "asset_name",
    "asset_criticality",
    "ai_target_provider",
    "ai_target_endpoint",
    "ai_target_model",
    "ai_target_modality",
)
#: The OpenAEV fields a PUT copies whole (BeanUtils): an update that lacks one would erase it.
_AI_TARGET_KEPT_FIELDS: tuple[str, ...] = (
    "asset_description",
    "asset_external_reference",
    "asset_tags",
    "ai_target_system_prompt",
    "ai_target_configuration",
    "ai_target_token",
)


def directions(section: str, source: str) -> tuple[tuple[str, ...], str]:
    """The directions *section* from *source* supports, and why outbound is not (empty when it is)."""
    return DIRECTIONS.get((section, source), ((INBOUND,), "This pairing reads only."))


def supports(section: str, source: str, direction: str) -> bool:
    return direction in directions(section, source)[0]


@dataclass
class OutboundPlan:
    """What an outbound run writes on the platform; nothing in the profile changes."""

    create: list[tuple[str, str]] = field(default_factory=list)  # (name, criticality)
    update: list[tuple[str, str, str]] = field(default_factory=list)  # (asset id, name, criticality)
    delete: list[tuple[str, str]] = field(default_factory=list)  # (key, asset id)
    skipped: list[str] = field(default_factory=list)  # rows a platform owns (never pushed back)
    error: str = ""
    #: The platform written: ``opencrq`` (primary assets) or ``openaev`` (AI targets, #1501).
    platform: str = "opencrq"
    #: AI targets: the OpenAEV body of each created or updated row, keyed on the row's name.
    bodies: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Asset groups (#1982 S1): the OpenAEV asset ids each created or updated group holds, keyed on its name.
    members: dict[str, list[str]] = field(default_factory=dict)
    #: Asset groups: ``group name: member name`` of each member with no OpenAEV counterpart (never created).
    unlinked: list[str] = field(default_factory=list)
    #: OpenCTI (#1982 S3): the ``fieldPatch`` edits of each System updated, keyed on the asset's name.
    patches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: OpenCTI: the Software observables to create, ``(key, input)``.
    software: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: OpenCTI: the ``uses`` relationships to create, ``(key, System key, Software key)``.
    relations: list[tuple[str, str, str]] = field(default_factory=list)
    #: OpenCTI: the ``uses`` relationships this sync created that no installation needs any more.
    relations_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI: Software keys no asset runs any more, forgotten (the observable is shared, never deleted).
    released: list[str] = field(default_factory=list)
    #: OpenCRQ assets (#4230): ``(XTM One asset id, supporting asset id)`` of each new asset linked to an
    #: existing OpenCRQ asset by a strong identity key, instead of created.
    linked: list[tuple[str, str]] = field(default_factory=list)
    #: Display name of a ``delete`` entry whose key is an id rather than a name (OpenCRQ assets, #4230).
    delete_names: dict[str, str] = field(default_factory=dict)
    #: OpenCRQ assets (OpenCRQ-Platform/opencrq#769): ``(XTM One asset id, stored id, survivor id)`` of each
    #: stored id OpenCRQ merged into another asset, re-pointed before the run writes.
    repointed: list[tuple[str, str, str]] = field(default_factory=list)
    #: OpenCRQ assets: ``(XTM One asset id, stored id)`` of each stored id OpenCRQ no longer holds; the asset
    #: is matched again (``linked`` or ``create``) instead of updated.
    missing: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCRQ assets (#5577): the supporting assets this run withdrew, in slices of at most 200 ids.
    withdrawn: int = 0
    #: OpenCTI findings (#4648): ``(key, System key, finding)`` of each open vulnerability sent as a
    #: Vulnerability and a ``has`` from its System.
    findings: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    #: OpenCTI findings: the ``has`` relationships this sync created whose finding is fixed or gone.
    findings_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI: the marking definitions (STIX ids) the administrator set on every object pushed (#4944).
    markings: list[str] = field(default_factory=list)
    #: OpenCTI findings (#4944): the open vulnerabilities matching the filters on a pushed System, new or not.
    findings_matched: int = 0
    #: OpenCTI findings (#5533): the read stopped at its time budget, so no ``has`` is withdrawn by this run, and
    #: how many findings it left for the next run.
    findings_partial: bool = False
    findings_waiting: int = 0
    #: #5592: a paged findings push keeps a sample in ``findings`` and counts here every finding it planned, and
    #: where a read cut by its time budget stopped (the next run resumes there; "" for a read to the end).
    findings_planned: int = 0
    findings_cursor: str = ""
    #: OpenCTI findings (#5062): the open findings the card's filters selected, and why each one stayed home.
    findings_in_scope: int = 0
    findings_skipped: dict[str, int] = field(default_factory=dict)
    #: OpenCTI findings (#5062): the Systems created for the assets of findings outside the inventory (a
    #: repository, a cloud resource), ``(key, name)``, and the ones no pushed finding needs any more.
    finding_systems: list[tuple[str, str]] = field(default_factory=list)
    finding_systems_delete: list[tuple[str, str]] = field(default_factory=list)
    #: OpenCTI (#5082): the folded names of the Systems OpenCTI holds that this plan reuses (never deleted).
    opencti_owned: list[str] = field(default_factory=list)
    #: OpenCRQ assets with findings on (#4646): the evidence push's summary (push, withdraw, skipped, sample).
    evidence: dict[str, Any] | None = None
    #: OpenCTI push (#5270): the kind of ``error`` (timeout, overload, auth, connection, other), the bundles sent
    #: and failed with the errors of the failed ones (``{bundle, error, at}``), the findings and withdrawals their
    #: failed bundles carried, and the volume sent (objects, bytes, findings by source and by kind).
    error_kind: str = ""
    bundles_total: int = 0
    bundles_failed: int = 0
    bundle_errors: list[dict[str, str]] = field(default_factory=list)
    findings_failed: int = 0
    findings_delete_failed: int = 0
    push_objects: int = 0
    push_bytes: int = 0
    push_volume: dict[str, dict[str, int]] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        ref = f"{self.platform}_asset_id"
        return {
            "create": [{"name": n, "criticality": c} for n, c in self.create],
            "update": [{ref: a, "name": n, "criticality": c} for a, n, c in self.update],
            "delete": [
                {"name": self.delete_names.get(k, k), ref: a, **({"asset_id": k} if self.platform == "opencrq" else {})}
                for k, a in self.delete
            ],
            "skipped": list(self.skipped),
            **({"unlinked_members": list(self.unlinked)} if self.unlinked else {}),
            **(
                {"linked": [{"asset_id": a, ref: s} for a, s in self.linked]}
                if self.platform == "opencrq" and self.linked
                else {}
            ),
            **(
                {
                    "repointed": [{"asset_id": a, "from": o, ref: s} for a, o, s in self.repointed],
                    "missing_targets": [{"asset_id": a, ref: o} for a, o in self.missing],
                    **({"withdrawn": self.withdrawn} if self.withdrawn else {}),
                }
                if self.platform == "opencrq"
                else {}
            ),
            **(
                {
                    "software_create": [dict(body) for _, body in self.software],
                    "installations_create": [k for k, _, _ in self.relations],
                    "installations_delete": [k for k, _ in self.relations_delete],
                    "software_released": list(self.released),
                    "findings_create": [k for k, _, _ in self.findings],
                    "findings_delete": [k for k, _ in self.findings_delete],
                    "findings_matched": self.findings_matched,
                    "findings_planned": self.findings_planned or len(self.findings),
                    "findings_partial": self.findings_partial,
                    "findings_waiting": self.findings_waiting,
                    "findings_cursor": self.findings_cursor,
                    "findings_in_scope": self.findings_in_scope,
                    "findings_skipped": dict(self.findings_skipped),
                    "finding_systems_create": [name for _, name in self.finding_systems],
                    "finding_systems_delete": [k for k, _ in self.finding_systems_delete],
                    "error_kind": self.error_kind,
                    "bundles_total": self.bundles_total,
                    "bundles_failed": self.bundles_failed,
                    "bundle_errors": [dict(e) for e in self.bundle_errors],
                    "findings_failed": self.findings_failed,
                    "push_objects": self.push_objects,
                    "push_bytes": self.push_bytes,
                    "push_volume": dict(self.push_volume),
                }
                if self.platform == "opencti"
                else {}
            ),
            **({"evidence": dict(self.evidence)} if self.evidence is not None else {}),
            "error": self.error,
        }


def _key(name: str) -> str:
    return name.strip().casefold()


def _filter_values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    items = raw if isinstance(raw, list) else ([] if raw in (None, "") else [raw])
    return [str(v).strip().casefold() for v in items if str(v).strip()]


def outbound_row_matches(row: Any, filters: dict[str, Any] | None) -> bool:
    """Whether an XTM One *row* is pushed by an outbound sync whose ``filters`` are *filters* (#1982 S1, no I/O).

    The keys are the import step's, read on the XTM One row: ``tags`` (any of), ``category``,
    ``subcategory``, ``criticality``, ``internet_facing``, ``environment``, ``platform`` (the OS
    family), ``source`` (each any of, case-insensitive) and ``search`` (the name holds it). A key with
    no value, or one the row's kind does not carry (a group has no category), selects every row.
    """
    filters = filters or {}
    tags = set(_filter_values(filters, "tags"))
    if tags and not tags & {str(t).casefold() for t in (getattr(row, "tags", None) or [])}:
        return False
    for key, attribute in OUTBOUND_FILTER_FIELDS.items():
        wanted = _filter_values(filters, key)
        if wanted and hasattr(row, attribute) and str(getattr(row, attribute) or "").casefold() not in wanted:
            return False
    search = str(filters.get("search") or "").strip().casefold()
    return not search or search in str(getattr(row, "name", "") or "").casefold()


def plan_outbound(
    profile: OrganizationProfile,
    primary_assets: list[dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """Primary assets -> OpenCRQ PRIMARY assets, XTM One the master of what it pushes (no I/O, #5263).

    *primary_assets* are the tenant's OpenCRQ primary assets as read. A primary asset any
    platform holds a record of (``opencrq`` included: its ``source`` or one of its ``sources``)
    is that platform's: never pushed, listed in ``skipped``. So is one whose name an OpenCRQ
    primary asset this sync did not create already carries: the identity merge is by name, the
    inbound side brings it in, and OpenCRQ's own rows are never written. Every other row the
    sync's *filters* keep is created, or updated when this sync created it (name, business
    function, the four security needs at the row's criticality); a primary asset this sync
    created whose row is gone, or no longer kept, is deleted. ``bodies`` holds the OpenCRQ
    fields of each created or updated row, keyed on its name.
    """
    from app.services.inventory.opencrq_primary_assets import TO_OPENCRQ, _asset_name
    from app.services.inventory.platform_import import OPENCRQ_SECURITY_NEEDS

    by_id = {str(a.get("id")): a for a in primary_assets if a.get("id")}
    ours = {asset_id for asset_id in outbound_ids.values() if asset_id}
    theirs = {_key(_asset_name(a)) for asset_id, a in by_id.items() if asset_id not in ours and _asset_name(a)}
    plan = OutboundPlan(platform="opencrq")
    wanted: set[str] = set()
    for pa_row in profile.primary_assets:
        key = _key(pa_row.name)
        held = {pa_row.source, *pa_row.sources}
        if any(is_platform_source(source) for source in held) or key in theirs:
            plan.skipped.append(pa_row.name)
            continue
        if not outbound_row_matches(pa_row, filters):
            continue
        wanted.add(key)
        level = TO_OPENCRQ[pa_row.criticality]
        body = {"name": pa_row.name, "businessFunction": pa_row.business_service or None}
        body.update(dict.fromkeys(OPENCRQ_SECURITY_NEEDS, level))
        asset_id = outbound_ids.get(key, "")
        asset = by_id.get(asset_id) if asset_id else None
        if asset is None:
            plan.create.append((pa_row.name, level))
            plan.bodies[pa_row.name] = body
            continue
        same = (
            _asset_name(asset) == pa_row.name
            and str(asset.get("businessFunction") or "") == (pa_row.business_service or "")
            and all(str(asset.get(need) or "").lower() == level for need in OPENCRQ_SECURITY_NEEDS)
        )
        if not same:
            plan.update.append((asset_id, pa_row.name, level))
            plan.bodies[pa_row.name] = body
    for key, asset_id in outbound_ids.items():
        if key not in wanted and asset_id in by_id:
            plan.delete.append((key, asset_id))
            plan.delete_names[key] = _asset_name(by_id[asset_id]) or key
    return plan


def _ai_target_body(row: Any, target: dict[str, Any] | None) -> dict[str, Any]:
    """The OpenAEV ``AiTargetInput`` of an AI target asset *row*; *target* (the OpenAEV row) fills the rest."""
    body: dict[str, Any] = {key: (target or {}).get(key) for key in _AI_TARGET_KEPT_FIELDS}
    body["asset_tags"] = [str(t) for t in (body.get("asset_tags") or []) if t]
    body["ai_target_configuration"] = body.get("ai_target_configuration") or {}
    body.update(
        {
            "asset_name": row.name,
            "asset_criticality": row.criticality.upper(),
            "ai_target_provider": (row.ai_target_provider or DEFAULT_AI_TARGET_PROVIDER).upper(),
            "ai_target_endpoint": row.ai_target_endpoint or None,
            "ai_target_model": row.ai_target_model or None,
            "ai_target_modality": (row.ai_target_modality or "text").upper(),
        }
    )
    return body


def _differs(body: dict[str, Any], target: dict[str, Any]) -> bool:
    def norm(value: Any) -> str:
        return str(value or "").strip().casefold()

    return any(norm(body.get(key)) != norm(target.get(key)) for key in _AI_TARGET_MASTER_FIELDS)


def plan_ai_target_outbound(
    profile: OrganizationProfile,
    targets: list[dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """AI target assets -> OpenAEV AI targets, the profile the master (#1501, no I/O).

    The rows XTM One owns (typed, CSV, API, agent) are pushed; a row a platform wrote (an OpenAEV AI
    target read by an inbound sync) is OpenAEV's own and listed in ``skipped``. An AI target this sync
    created whose row is gone is deleted; OpenAEV's other AI targets are never touched. An update sends
    the OpenAEV row's description, tags, system prompt, configuration and token back as read: a PUT
    replaces every field.
    """
    from app.services.organization.profile import ai_target_assets

    by_id = {str(t.get("asset_id") or t.get("id") or ""): t for t in targets}
    by_id.pop("", None)
    plan = OutboundPlan(platform="openaev")
    wanted: set[str] = set()
    for row in ai_target_assets(profile):
        if is_platform_source(row.source):
            plan.skipped.append(row.name)
            continue
        if not outbound_row_matches(row, filters):
            continue  # left the filter: deleted below when this sync created it
        key = _key(row.name)
        if key in wanted:
            continue
        wanted.add(key)
        asset_id = outbound_ids.get(key, "")
        target = by_id.get(asset_id) if asset_id else None
        body = _ai_target_body(row, target)
        if target is None:
            plan.create.append((row.name, body["asset_criticality"]))
            plan.bodies[row.name] = body
        elif _differs(body, target):
            plan.update.append((asset_id, row.name, body["asset_criticality"]))
            plan.bodies[row.name] = body
    for key, asset_id in outbound_ids.items():
        if key not in wanted and asset_id in by_id:
            plan.delete.append((key, asset_id))
    return plan


def _openaev_asset_ids(profile: OrganizationProfile) -> dict[str, str]:
    """Asset name (case-folded) -> the OpenAEV asset id of the record an OpenAEV sync wrote (#1982 S1)."""
    out: dict[str, str] = {}
    for asset in getattr(profile, "assets_exposure", None) or []:
        if asset.source == "openaev" and asset.external_id:
            out.setdefault(_key(asset.name), asset.external_id)
    return out


def plan_asset_group_outbound(
    profile: OrganizationProfile,
    groups: dict[str, dict[str, Any]],
    outbound_ids: dict[str, str],
    filters: dict[str, Any] | None = None,
) -> OutboundPlan:
    """XTM One asset groups -> OpenAEV asset groups, the profile the master (#1982 S1, no I/O).

    *groups* are the OpenAEV groups this sync created, read whole (``GET /api/asset_groups/{id}``)
    and keyed on their id. A group XTM One owns (typed, CSV, API, agent) is pushed with its
    description and its members, each resolved to the OpenAEV asset it is linked to: the member
    itself when an OpenAEV sync wrote it, else the OpenAEV record of the same name. A member with no
    OpenAEV counterpart is listed in ``unlinked``, never created as an endpoint. A group a platform
    wrote is listed in ``skipped``. A group this sync created whose row is gone or left the filter is
    deleted; OpenAEV's other groups are never touched. An update sends OpenAEV's tags and dynamic
    filter back as read: its PUT replaces every field (#1702).
    """
    from app.services.organization.profile import groups_of

    plan = OutboundPlan(platform="openaev")
    linked = _openaev_asset_ids(profile)
    members_of: dict[str, list[str]] = {}
    unlinked_of: dict[str, list[str]] = {}
    for asset in getattr(profile, "assets_exposure", None) or []:
        for group in groups_of(profile, asset):
            asset_id = (
                asset.external_id if asset.source == "openaev" and asset.external_id else linked.get(_key(asset.name))
            )
            if asset_id:
                members_of.setdefault(_key(group.name), []).append(asset_id)
            else:
                unlinked_of.setdefault(_key(group.name), []).append(asset.name)
    wanted: set[str] = set()
    for group in getattr(profile, "asset_groups", None) or []:
        if is_platform_source(group.source):
            plan.skipped.append(group.name)
            continue
        if not outbound_row_matches(group, filters):
            continue  # left the filter: deleted below when this sync created it
        key = _key(group.name)
        if key in wanted:
            continue
        wanted.add(key)
        members = sorted(set(members_of.get(key, [])))
        plan.unlinked += [f"{group.name}: {name}" for name in sorted(set(unlinked_of.get(key, [])))]
        group_id = outbound_ids.get(key, "")
        current = groups.get(group_id) if group_id else None
        body: dict[str, Any] = {k: (current or {}).get(k) for k in _ASSET_GROUP_KEPT_FIELDS}
        body["asset_group_tags"] = [str(t) for t in (body.get("asset_group_tags") or []) if t]
        if body.get("asset_group_dynamic_filter") is None:
            body.pop("asset_group_dynamic_filter")
        body.update({"asset_group_name": group.name, "asset_group_description": group.description or None})
        if current is None:
            plan.create.append((group.name, group.criticality))
        else:
            stored = sorted({str(a) for a in (current.get("asset_group_assets") or []) if a})
            same = (
                str(current.get("asset_group_name") or "") == group.name
                and str(current.get("asset_group_description") or "") == (group.description or "")
                and stored == members
            )
            if same:
                continue
            plan.update.append((group_id, group.name, group.criticality))
        plan.bodies[group.name] = body
        plan.members[group.name] = members
    for key, group_id in outbound_ids.items():
        if key not in wanted and group_id in groups:
            plan.delete.append((key, group_id))
    return plan


async def _run_asset_group_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """The asset groups to OpenAEV (#1982 S1): plan and, with *apply*, write with *user_id*'s token.

    Only the groups this sync created are read (one GET each, whole, before any write); a group
    OpenAEV no longer holds is forgotten, never recreated under the same key without a new run.
    """
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.organization import profile as org_context

    creds = await _user_creds(db, str(user_id), "openaev")
    if creds is None:
        return OutboundPlan(
            platform="openaev",
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL),
        ), ids
    base_url, headers = creds
    groups: dict[str, dict[str, Any]] = {}
    for key, group_id in list(ids.items()):
        resp, err = await _api(
            base_url, headers, "get", f"/api/asset_groups/{group_id}", "read asset group", retry_transient=True
        )
        if err and "HTTP 404" in err:
            ids.pop(key, None)  # deleted in OpenAEV: forgotten, the next plan creates it again
            continue
        if err or resp is None:
            return OutboundPlan(platform="openaev", error=f"OpenAEV asset group {group_id}: {err or 'no answer'}"), ids
        data = resp.json()
        if isinstance(data, dict):
            groups[group_id] = data
    current = await org_context.current_version(db)
    profile = await org_context.hydrated_profile(db, current, whole=True)
    plan = plan_asset_group_outbound(profile, groups, ids, getattr(sync, "filters", None) or {})
    if not apply:
        return plan, ids

    errors: list[str] = []
    for name, _ in plan.create:
        resp, err = await _api(
            base_url, headers, "post", "/api/asset_groups", "create asset group", json=plan.bodies[name]
        )
        created = resp.json() if resp is not None and not err else {}
        group_id = str((created or {}).get("asset_group_id") or "") if isinstance(created, dict) else ""
        if err or not group_id:
            errors.append(f"{name}: {err or 'no id answered'}")
            continue
        ids[_key(name)] = group_id
        if plan.members[name]:
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/asset_groups/{group_id}/assets",
                "set asset group members",
                json={"asset_group_assets": plan.members[name]},
            )
            if err:
                errors.append(f"{name} members: {err}")
    for group_id, name, _ in plan.update:
        _, err = await _api(
            base_url, headers, "put", f"/api/asset_groups/{group_id}", "update asset group", json=plan.bodies[name]
        )
        if not err:
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/asset_groups/{group_id}/assets",
                "set asset group members",
                json={"asset_group_assets": plan.members[name]},
            )
        if err:
            errors.append(f"{name}: {err}")
    for key, group_id in plan.delete:
        _, err = await _api(base_url, headers, "delete", f"/api/asset_groups/{group_id}", "delete asset group")
        if err:
            errors.append(f"delete {key}: {err}")
        else:
            ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    return plan, ids


async def _run_ai_target_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """The AI target assets to OpenAEV (#1501): plan and, with *apply*, write with *user_id*'s token."""
    from app.integrations.providers.openaev._common import _api
    from app.services import exposure_distribution_openaev as aev_findings
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.inventory.platform_import import _openaev_search
    from app.services.organization import profile as org_context

    creds = await _user_creds(db, str(user_id), "openaev")
    if creds is None:
        return OutboundPlan(
            platform="openaev",
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL),
        ), ids
    base_url, headers = creds
    all_ids = ids
    ids, finding_ids = aev_findings.split_ids(all_ids)
    read = await _openaev_search(base_url, headers, "/api/ai_targets/search", None)
    if read.error:
        return OutboundPlan(platform="openaev", error=read.error), all_ids
    current = await org_context.current_version(db)
    filters = getattr(sync, "filters", None) or {}
    plan = plan_ai_target_outbound(await org_context.hydrated_profile(db, current, whole=True), read.rows, ids, filters)
    if not apply:
        return plan, all_ids

    errors: list[str] = []
    for name, _ in plan.create:
        resp, err = await _api(base_url, headers, "post", "/api/ai_targets", "create AI target", json=plan.bodies[name])
        created = resp.json() if resp is not None and not err else {}
        asset_id = str((created or {}).get("asset_id") or "") if isinstance(created, dict) else ""
        if err or not asset_id:
            errors.append(f"{name}: {err or 'no id answered'}")
        else:
            ids[_key(name)] = asset_id
    for asset_id, name, _ in plan.update:
        _, err = await _api(
            base_url, headers, "put", f"/api/ai_targets/{asset_id}", "update AI target", json=plan.bodies[name]
        )
        if err:
            errors.append(f"{name}: {err}")
    for key, asset_id in plan.delete:
        _, err = await _api(base_url, headers, "delete", f"/api/ai_targets/{asset_id}", "delete AI target")
        if err:
            errors.append(f"delete {key}: {err}")
        else:
            ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    if not errors and finding_ids:
        # #5082: the inventory push carries no finding; occurrences an inventory sync pushed before the findings
        # push was its own sync (moved by the migration) are withdrawn: an off filter selects nothing.
        off = {k: v for k, v in filters.items() if k != "findings"}
        aev_plan, finding_ids = await _run_openaev_findings(
            db, current, off, finding_ids, base_url, headers, apply=True
        )
        plan.evidence = aev_plan.summary()
    return plan, {**ids, **finding_ids}


async def _run_openaev_findings(
    db: AsyncSession,
    current: Any,
    filters: dict[str, Any],
    finding_ids: dict[str, str],
    base_url: str,
    headers: dict[str, str],
    *,
    apply: bool,
    start: Any = None,
    progress: Any = None,
) -> tuple[Any, dict[str, str]]:
    """The OpenAEV distributor of exposure findings (#4647), bound to the sync owner's connection.

    *start*: the cursor a run cut by its read budget left (#5592), ``None`` to read from the first finding;
    *progress*: where each accepted page is kept (#6495).
    """
    from app.integrations.http import is_not_found_error
    from app.integrations.providers.openaev._common import _api
    from app.services import exposure_distribution_openaev as aev_findings
    from app.services.inventory.outbound_opencrq import _xtm_one_assets

    async def call(method: str, path: str, action: str, body: Any) -> tuple[int, Any, str | None]:
        resp, err = await _api(base_url, headers, method, path, action, json=body, scoped=path != "/api/settings")
        if err:
            status = 404 if is_not_found_error(err) else 405 if "HTTP 405" in err else 0
            return status, None, err
        try:
            return resp.status_code if resp is not None else 0, resp.json() if resp is not None else None, None
        except ValueError:
            return resp.status_code if resp is not None else 0, None, None

    organization_id = getattr(current, "organization_id", None) if current is not None else None
    assets = await _xtm_one_assets(db, organization_id) if organization_id else {}
    run_filters = filters if aev_findings.enabled(filters) else {**filters, "finding_kinds": ["none"]}
    return await aev_findings.run_findings(
        db,
        organization_id=organization_id,
        filters=run_filters,
        assets=assets,
        previous=finding_ids,
        call=call,
        apply=apply,
        start=start,
        progress=progress,
    )


async def run_outbound(
    db: AsyncSession, sync: Any, *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, write an outbound sync; ``(plan, outbound_ids after the run)``.

    ``primary_assets`` to ``opencrq``, the AI target assets and the asset groups to ``openaev``,
    the assets with their software to ``opencti`` (#1982 S3) are wired (:data:`DIRECTIONS`). Reads and
    writes with *user_id*'s token; a failed read writes nothing.
    """
    ids = dict(getattr(sync, "outbound_ids", None) or {})
    if not supports(sync.section, sync.source, OUTBOUND):
        return OutboundPlan(error=directions(sync.section, sync.source)[1] or "outbound is not supported"), ids
    if sync.section == FINDINGS_SECTION:
        from app.services import exposure_findings_push as findings_push

        return await findings_push.run_findings_outbound(db, sync, ids, user_id=user_id, apply=apply)
    if sync.source == "openaev" and sync.section in AI_TARGET_SECTIONS:
        return await _run_ai_target_outbound(db, sync, ids, user_id=user_id, apply=apply)
    if sync.source == "openaev" and sync.section in ASSET_GROUP_SECTIONS:
        return await _run_asset_group_outbound(db, sync, ids, user_id=user_id, apply=apply)
    if sync.source == "opencti" and sync.section == "assets":
        from app.services.inventory.outbound_opencti import run_opencti_outbound

        return await run_opencti_outbound(db, sync, ids, user_id=user_id, apply=apply)
    if sync.source == "opencrq" and sync.section == "assets":
        # #4230: the identity-matched push, which never duplicates OpenCRQ's supporting assets.
        from app.services.inventory.outbound_opencrq import run_opencrq_assets_outbound

        return await run_opencrq_assets_outbound(db, sync, ids, user_id=user_id, apply=apply)
    return await _run_primary_asset_outbound(db, sync, ids, user_id=user_id, apply=apply)


async def _one_target(
    base_url: str, headers: Any, tenant: str, procedure: str, action: str, wanted: str, what: str
) -> tuple[str, str]:
    """``(id, refusal)`` of the OpenCRQ *what* a primary-asset push writes into (#5263).

    *wanted* (the sync's filter) must be one the tenant holds; empty takes the tenant's only
    one, and a tenant holding several asks for the filter, never guesses.
    """
    from app.integrations.providers.opencrq._common import _trpc

    items, err = await _trpc(base_url, headers, procedure, action, tenant_id=tenant)
    if err:
        return "", str(err)
    ids = [str((item or {}).get("id") or "") for item in (items or []) if isinstance(item, dict)]
    ids = [i for i in ids if i]
    if wanted:
        return (wanted, "") if wanted in ids else ("", f"the {what} {wanted} is not in this OpenCRQ tenant")
    if len(ids) == 1:
        return ids[0], ""
    return "", f"this OpenCRQ tenant holds {len(ids)} {what}s: pick one in the sync's filters"


async def _run_primary_asset_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Primary assets -> OpenCRQ PRIMARY assets (#5263): :func:`plan_outbound` read and written.

    Writes through ``primaryAssets.createPrimaryAsset`` / ``updatePrimaryAsset`` /
    ``deletePrimaryAssets``, only on the rows this sync created (``outbound_ids``).
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services.inventory import opencrq_primary_assets as ocrq
    from app.services.organization import profile as org_context

    filters = dict(sync.filters or {})
    connection = await ocrq._opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=connection), ids
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return OutboundPlan(error=str(err)), ids
    tenant = tenant or ""
    primary, err = await ocrq._list_primary_assets(base_url, headers, tenant)
    if err:
        return OutboundPlan(error=err), ids
    current = await org_context.current_version(db)
    row_filters = {k: v for k, v in filters.items() if k not in (*PRIMARY_ASSET_TARGET_FILTERS, "tenant_id")}
    plan = plan_outbound(org_context.parse_profile(org_context.profile_json(current)), primary, ids, row_filters)
    if not apply:
        return plan, ids

    errors: list[str] = []
    if plan.create:
        organization, refusal = await _one_target(
            base_url,
            headers,
            tenant,
            "organizations.getOrganizations",
            "list organizations",
            str(filters.get("organization_id") or ""),
            "organization",
        )
        category, refusal_category = ("", "")
        if not refusal:
            category, refusal_category = await _one_target(
                base_url,
                headers,
                tenant,
                "businessValueCategories.getBusinessValueCategories",
                "list business value categories",
                str(filters.get("business_value_category_id") or ""),
                "business value category",
            )
        refusal = refusal or refusal_category
        if refusal:
            errors.append(f"create: {refusal}")
        else:
            for name, _level in plan.create:
                asset_id = str(uuid.uuid4())
                body = {"id": asset_id, "organizationId": organization, "businessValueCategoryIds": [category]}
                _, err = await _trpc(
                    base_url,
                    headers,
                    "primaryAssets.createPrimaryAsset",
                    "create primary asset",
                    input={**body, **plan.bodies[name]},
                    mutation=True,
                    tenant_id=tenant,
                )
                if err:
                    errors.append(f"{name}: {err}")
                else:
                    ids[_key(name)] = asset_id
    for asset_id, name, _level in plan.update:
        _, err = await _trpc(
            base_url,
            headers,
            "primaryAssets.updatePrimaryAsset",
            "update primary asset",
            input={"id": asset_id, **plan.bodies[name]},
            mutation=True,
            tenant_id=tenant,
        )
        if err:
            errors.append(f"{name}: {err}")
    gone = [asset_id for _, asset_id in plan.delete]
    if gone:
        _, err = await _trpc(
            base_url,
            headers,
            "primaryAssets.deletePrimaryAssets",
            "delete primary assets",
            input=gone,
            mutation=True,
            tenant_id=tenant,
        )
        if err:
            errors.append(f"delete: {err}")
        else:
            for key, _ in plan.delete:
                ids.pop(key, None)
    plan.error = "; ".join(errors)[:500]
    return plan, ids
