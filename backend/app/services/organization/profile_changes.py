# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Field changes an agent applies to an organization profile (#11594; #5187).

``update_organization`` calls :func:`apply_changes` for an
administrator: every value is validated against the contract of the
organization it changes, the profile is saved in place, and the audit log
records who changed which fields. The proposal flow that once stored these
changes for review was removed with #5187: an administrator now edits the
profile, or asks an agent that acts for them.

No model is called here: the agent's own turn already did the thinking.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.organization import profile as org_context

#: Most fields one change carries (one chat request, not an import).
MAX_CHANGES = 20
BASIS_MAX_CHARS = 500
#: The source a change written from chat keeps in the audit entry.
CHAT_SOURCE = "chat"


class ProfileChangeError(ValueError):
    """A change that cannot be applied; the message names why."""


#: Policy settings of the primary profile a change may name besides the contract fields:
#: the CTEM watchlist's "propose to raise the scope" (CTEM-30, #937), and the scalar rules of
#: the CTEM prioritization policy (#2129): thresholds, the KEV override, the time to fix per
#: severity. An administrator still accepts a proposal field by field; nothing is applied on
#: proposal. The lists (exclusions, accepted risks) stay with the settings form.
PROPOSABLE_POLICY_PATHS: tuple[str, ...] = org_context.POLICY_SETTABLE_PATHS
#: Outside-lens settings of the primary profile an agent may set or propose (CTEM-26): the
#: owned domains, the address ranges (CIDR, validated by the profile model) and the attack
#: surface pass, and the OpenCRQ evidence health pass (CTEM-28, #2196), validated by
#: ``EvidenceHealthPass``. They stay exposure fields: out of the always-on block and of missing_fields.
#: The two ages of the inventory (#7459): stale, one key of the attack surface settings, and removed.
PROPOSABLE_EXPOSURE_PATHS: tuple[str, ...] = (
    "owned_domains",
    "address_ranges",
    "attack_surface",
    "attack_surface.stale_after_days",
    "asset_retention",
    "evidence_health",
)
#: The reference exchange rates the risk agents cite to convert a figure (#1383): an
#: administrator sets them by API or through an agent; not a contract field.
PROPOSABLE_RATE_PATHS: tuple[str, ...] = ("fx_rates",)
#: What the organization ships, with its repositories (#1432): the CTEM scope gate resolves a
#: vulnerability on one of them to its repositories. Not a contract field.
PROPOSABLE_PRODUCT_PATHS: tuple[str, ...] = ("shipped_products",)
#: The knowledge bases of the organization's procedures (#11543), linked by an agent as by the form (#1691).
#: Linking grants nothing: a reader only searches the linked bases it can read already.
PROPOSABLE_KNOWLEDGE_PATHS: tuple[str, ...] = ("enterprise_knowledge",)
#: What each PIR asks, its owner, cadence and primary assets, by PIR id (#1773). Not a contract field.
PROPOSABLE_PIR_PATHS: tuple[str, ...] = ("pir_details",)
#: The OpenAEV asset group a CTEM validation samples per platform (#3056, the settings card of #3023).
#: A CTEM setting, not a contract field: each group id must name a synced OpenAEV ``asset_groups`` row.
VALIDATION_SAMPLE_FIELD = "validation_sample_groups"
PROPOSABLE_VALIDATION_PATHS: tuple[str, ...] = (VALIDATION_SAMPLE_FIELD,)
#: The one list whose change may say what it renamed, so the links of a renamed row follow it (#6629).
PRIMARY_ASSETS_FIELD = "primary_assets"
#: The row fields an agent never writes through the profile (#1752): the asset records own them (#1543),
#: each with its own lock and history. Field -> the ``upsert_inventory_rows`` section that writes it.
ROW_FIELDS: dict[str, str] = {"assets_exposure": "assets", "asset_groups": "asset_groups"}


def row_field_refusal(path: str) -> str:
    """Why *path* (a key of :data:`ROW_FIELDS`) is not written through the profile, naming the row tool."""
    return (
        f"'{path}' holds rows, not a profile field: write them with upsert_inventory_rows "
        f"(section {ROW_FIELDS[path]}) or remove_inventory_rows; the profile keeps its own fields only."
    )


def _contract_paths(role: str) -> tuple[str, ...]:
    from app.services.organizations import TRACKED_CONTRACT_FIELDS

    if role == "primary":
        if org_context.identity_only():
            # Copilot mode (#1690): an agent proposes or writes the identity alone.
            return tuple(path for path, _label in org_context.contract_fields())
        return (
            tuple(path for path, _label in org_context.CONTRACT_FIELDS)
            + PROPOSABLE_POLICY_PATHS
            + PROPOSABLE_EXPOSURE_PATHS
            + PROPOSABLE_RATE_PATHS
            + PROPOSABLE_PRODUCT_PATHS
            + PROPOSABLE_KNOWLEDGE_PATHS
            + PROPOSABLE_PIR_PATHS
            + PROPOSABLE_VALIDATION_PATHS
        )
    return tuple(path for path, _label in TRACKED_CONTRACT_FIELDS)


def _get(data: dict[str, Any], path: str) -> Any:
    value: Any = data
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _set(data: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    head, _, tail = path.partition(".")
    out = dict(data)
    out[head] = {**(out.get(head) or {}), tail: value} if tail else value
    return out


def _is_empty(path: str, value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _renames(raw: Any) -> dict[str, str]:
    """The ``renamed`` of a ``primary_assets`` change, ``{new name: previous name}`` (#6629)."""
    if not isinstance(raw, dict) or not all(isinstance(v, str) for pair in raw.items() for v in pair):
        raise ProfileChangeError(f"'{PRIMARY_ASSETS_FIELD}': renamed is an object of new name: previous name.")
    return dict(raw)


def validate_field_changes(
    organization: Any, current: dict[str, Any], changes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """*changes* (``[{field, value, basis, confirm}]``) checked against *organization*'s contract, values normalised.

    ``ProfileChangeError`` names the first bad change. Each kept change carries
    ``current`` and ``conflict`` (the current version already holds a value).
    ``confirm`` true on a value equal to the current one keeps it as a
    confirmation (#1773): nothing changes but who confirmed it, when and on
    what basis (``confirmed`` true on the kept change).
    """
    from app.services.organizations import parse_for

    if not changes:
        raise ProfileChangeError("Name at least one field to change.")
    if len(changes) > MAX_CHANGES:
        raise ProfileChangeError(f"At most {MAX_CHANGES} fields can be proposed at once.")
    paths = _contract_paths(organization.role)
    try:
        current = parse_for(organization, current).model_dump(mode="json")
    except ValueError as exc:
        raise ProfileChangeError(f"The current profile does not validate: {exc}") from None
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in changes:
        if not isinstance(raw, dict):
            raise ProfileChangeError("Each change is an object with field, value and basis.")
        path = str(raw.get("field") or "").strip()
        if path in ROW_FIELDS:
            raise ProfileChangeError(row_field_refusal(path))
        if path not in paths:
            raise ProfileChangeError(f"'{path}' is not a field of this organization's profile ({', '.join(paths)}).")
        if path in seen:
            raise ProfileChangeError(f"'{path}' is proposed twice.")
        seen.add(path)
        try:
            normalised = _get(
                parse_for(organization, _set(current, path, raw.get("value"))).model_dump(mode="json"), path
            )
        except ValueError as exc:
            raise ProfileChangeError(f"'{path}': {exc}") from None
        current_value = _get(current, path)
        confirmed = bool(raw.get("confirm")) and not _is_empty(path, normalised) and normalised == current_value
        if not confirmed and (_is_empty(path, normalised) or normalised == current_value):
            raise ProfileChangeError(
                f"'{path}': the proposed value is empty or already the current one "
                "(send confirm: true to record that the current value is still right)."
            )
        entry = {
            "field": path,
            "value": normalised,
            "basis": str(raw.get("basis") or "").strip()[:BASIS_MAX_CHARS],
            "current": current_value,
            "conflict": not confirmed and not _is_empty(path, current_value),
        }
        if confirmed:
            entry["confirmed"] = True
        if path == PRIMARY_ASSETS_FIELD and raw.get("renamed") is not None:
            entry["renamed"] = _renames(raw["renamed"])
        kept.append(entry)
    return kept


async def check_sample_groups(db: AsyncSession, organization_id: uuid.UUID, entries: list[dict[str, Any]]) -> None:
    """Refuse a ``validation_sample_groups`` change naming a group the inventory has not synced (#3056).

    Each ``asset_group_id`` must be the external id of an ``asset_groups`` row of *organization_id*
    the exposure validation product holds, the rule of the settings card; the refusal names the
    import that syncs it.
    """
    from app.core.suite_products import Role, product_for
    from app.models.organization_asset_record import OrganizationAssetGroup

    wanted = sorted(
        {
            str(group.get("asset_group_id") or "")
            for entry in entries
            if entry.get("field") == VALIDATION_SAMPLE_FIELD
            for group in (entry.get("value") or [])
            if isinstance(group, dict)
        }
        - {""}
    )
    if not wanted:
        return
    found = set(
        (
            await db.execute(
                select(OrganizationAssetGroup.external_id).where(
                    OrganizationAssetGroup.organization_id == organization_id,
                    OrganizationAssetGroup.source == product_for(Role.EXPOSURE_VALIDATION).id,
                    OrganizationAssetGroup.external_id.in_(wanted),
                )
            )
        )
        .scalars()
        .all()
    )
    missing = [group_id for group_id in wanted if group_id not in found]
    if missing:
        raise ProfileChangeError(
            f"'{VALIDATION_SAMPLE_FIELD}': no synced OpenAEV asset group has the id {', '.join(missing)}. "
            "Sync the groups first with run_inventory_import (section asset_groups, source openaev), "
            "then name a group it lists."
        )


#: The ``sources`` entry a profile version written by an agent keeps (``update_organization``).
AGENT_SOURCE_PREFIX = "agent:"


async def apply_changes(
    db: AsyncSession,
    *,
    author_user_id: uuid.UUID,
    organization: str = "",
    changes: list[dict[str, Any]] | None = None,
    agent_name: str = "",
    revision: int | None = None,
) -> dict[str, Any]:
    """Apply *changes* to *organization*'s profile at once, in place (the caller commits).

    The direct path of ``update_organization`` (#11594): the caller
    already checked the acting person is an administrator. Every change is
    validated against the contract of the organization, one field once, a
    value that changes something; a field a person filled is replaced, the
    administrator having asked for it. The profile is saved with source
    ``api``, authored by *author_user_id*, the agent and the basis kept per
    field in ``sources``; the audit log names the fields changed. Answers
    ``{organization_id, organization, revision, fields}``. *revision* given
    and another save since refuses, nothing saved (#5187, the guard of the
    Settings > Organization PUT).
    """
    from app.services import organizations as orgs

    target = await orgs.resolve(db, organization)
    if target is None:
        if organization.strip():
            raise ProfileChangeError(f"No active organization is named {organization!r} (or several are).")
        target = await orgs.ensure_primary(db)
    current = await org_context.current_version(db, target.id)
    try:
        org_context.check_revision(revision, current)
    except org_context.StaleRevisionError as exc:
        raise ProfileChangeError(f"{exc} Read get_organization again.") from None
    data = orgs.parse_for(target, org_context.profile_json(current)).model_dump(mode="json")
    kept = validate_field_changes(target, data, list(changes or []))
    await check_sample_groups(db, target.id, kept)
    source = f"{AGENT_SOURCE_PREFIX}{agent_name}".strip()[:300] if agent_name.strip() else CHAT_SOURCE
    from datetime import UTC, datetime

    sources: dict[str, dict[str, str]] = {}
    for entry in kept:
        data = _set(data, entry["field"], entry["value"])
        sources[entry["field"]] = {"source": source, "basis": entry.get("basis") or ""}
        if entry.get("confirmed"):
            # #1773: the value is unchanged; the profile records who confirmed it and when.
            sources[entry["field"]]["confirmed_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        profile = orgs.parse_for(target, data)
    except ValueError as exc:
        raise ProfileChangeError(str(exc)) from None
    if target.role == "primary":
        problem = org_context.retention_problem(org_context.profile_json(current), org_context.parse_profile(data))
        if problem:
            raise ProfileChangeError(problem)
    fields = [entry["field"] + (" (confirmed)" if entry.get("confirmed") else "") for entry in kept]
    try:
        row = await org_context.save_version(
            db,
            profile,
            source="api",
            author_user_id=author_user_id,
            organization_id=target.id,
            sources=org_context.accepted_sources(sources) if target.role == "primary" else sources,
            expected_revision=revision,
            audit_summary=f"Organization profile changed by agent {agent_name or 'unknown'}: {', '.join(fields)}",
            renamed_primary_assets=next((entry["renamed"] for entry in kept if "renamed" in entry), None),
        )
    except org_context.StaleRevisionError as exc:
        raise ProfileChangeError(f"{exc} Read get_organization again.") from None
    return {
        "organization_id": str(target.id),
        "organization": target.name,
        "revision": row.revision,
        "fields": fields,
    }


__all__ = [
    "AGENT_SOURCE_PREFIX",
    "CHAT_SOURCE",
    "MAX_CHANGES",
    "PROPOSABLE_EXPOSURE_PATHS",
    "PROPOSABLE_KNOWLEDGE_PATHS",
    "PROPOSABLE_POLICY_PATHS",
    "PROPOSABLE_VALIDATION_PATHS",
    "ROW_FIELDS",
    "VALIDATION_SAMPLE_FIELD",
    "ProfileChangeError",
    "apply_changes",
    "check_sample_groups",
    "row_field_refusal",
    "validate_field_changes",
]
