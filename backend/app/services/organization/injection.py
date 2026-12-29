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

"""Whether a turn's system prompt starts with the organization context, and what it holds (#11533).

One cascade, one resolver, used by every entry point (chat turns of any
channel, assignment runs whatever their trigger, sub-agent and handover
turns, the general chat): the most specific EXPLICIT value wins,

    assignment.organization_context_mode  (unless "inherit")
    > agent.organization_context_mode     (unless "inherit")
    > platform_settings.organization_context_enabled (default true)

A chat turn has no assignment (agent > platform); the general chat has no
agent either (platform). :func:`resolve` is the pure rule;
:func:`organization_summary_for` reads the settings and the profile and
answers the block to put at the top of the system prompt, or ``""``.

The block is "basic + categories": the identity (name, sector, regions,
size, risk appetite; :data:`SUMMARY_MAX_CHARS`, enforced, never grows with
a list) and the CATEGORY INDEX (one line per category ``get_organization``
reads, with its size and the call that reads it). Nothing is preloaded and
nothing else rides on it (#5929): the inventory line belongs to the
inventory group (:func:`inventory_context_for`), whatever the organization
context mode. A fleet run keeps
its own fuller block (``organization_context.fleet_run_context``); the
assignment engine then leaves this one out so the profile appears once.

An explicit ``off`` on the agent or the assignment also removes the
``get_organization`` tool (:func:`tools_enabled`): the person who
unchecked it chose an agent without organization context. The platform
switch only removes the block.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_availability import recover_session

logger = logging.getLogger(__name__)

OrganizationContextMode = Literal["inherit", "always", "off"]
#: The values an agent or an assignment stores; "inherit" is the default.
ORGANIZATION_CONTEXT_MODES: tuple[str, ...] = ("inherit", "always", "off")

#: Hard cap of the basic block (identity + category index), in characters
#: (about 500 tokens at 4 chars a token).
SUMMARY_MAX_CHARS = 2000
#: Header of the basic block.
SUMMARY_HEADER = "--- Organization summary ---"


def normalize_mode(value: object) -> str:
    """A stored or submitted mode, ``inherit`` for anything unknown or empty."""
    mode = str(value or "").strip().lower()
    return mode if mode in ORGANIZATION_CONTEXT_MODES else "inherit"


def check_mode(value: object) -> str:
    """A submitted mode, validated (``ValueError`` names the accepted values)."""
    mode = str(value or "").strip().lower()
    if mode not in ORGANIZATION_CONTEXT_MODES:
        raise ValueError(f"organization_context_mode {value!r} is not one of {', '.join(ORGANIZATION_CONTEXT_MODES)}")
    return mode


def resolve(
    *,
    platform_enabled: bool,
    agent_mode: object = None,
    assignment_mode: object = None,
) -> bool:
    """The cascade: assignment > agent > platform, the most specific explicit value wins."""
    for mode in (normalize_mode(assignment_mode), normalize_mode(agent_mode)):
        if mode == "always":
            return True
        if mode == "off":
            return False
    return bool(platform_enabled)


async def platform_enabled(db: AsyncSession) -> bool:
    """The platform default (Settings > Organization); true when no settings row exists yet."""
    from app.models.platform_settings import PlatformSettings

    value = (
        await db.execute(
            select(PlatformSettings.organization_context_enabled)
            .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return True if value is None else bool(value)


def tools_enabled(*, agent_mode: object = None, assignment_mode: object = None) -> bool:
    """Whether the turn offers ``get_organization``: not when the most specific explicit mode is ``off``."""
    for mode in (normalize_mode(assignment_mode), normalize_mode(agent_mode)):
        if mode != "inherit":
            return mode == "always"
    return True


def tools_enabled_for(*, agent: object = None, assignment: object = None) -> bool:
    return tools_enabled(
        agent_mode=getattr(agent, "organization_context_mode", None),
        assignment_mode=getattr(assignment, "organization_context_mode", None),
    )


async def effective_for(db: AsyncSession, *, agent: object = None, assignment: object = None) -> bool:
    """:func:`resolve` with the platform value read from *db*."""
    return resolve(
        platform_enabled=await platform_enabled(db),
        agent_mode=getattr(agent, "organization_context_mode", None),
        assignment_mode=getattr(assignment, "organization_context_mode", None),
    )


def _short(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 3].rstrip() + "..."


def category_counts(
    profile: Any, *, tracked_count: int = 0, asset_counts: dict[str, int] | None = None
) -> dict[str, int]:
    """The size of every category of *profile* (``tracked_organizations`` from *tracked_count*).

    *asset_counts* (``organization_context.agent_list_counts``) gives the asset,
    group and software sizes the paged reads answer from (#1543, #2144),
    counted without loading a row.
    """
    from app.services.organization import categories as cats

    lists = asset_counts or {}
    counts = {
        category.name: lists[category.field] if category.field in lists else len(cats.rows_of(profile, category))
        for category in cats.CATEGORIES
        if category.field
    }
    counts[cats.TRACKED_ORGANIZATIONS] = tracked_count
    return counts


#: How the "Not filled" line of the basic block covers the categories its index marks not filled (#2968).
EMPTY_CATEGORIES_PHRASE = 'every category marked "not filled" above'


def indexed_categories(counts: dict[str, int]) -> list[tuple[Any, int]]:
    """The categories the basic block indexes, with their sizes: the one status its index and "Not filled" read (#2968).

    A category at 0 is written ``not filled`` in the index and covered by the
    "Not filled" line (:data:`EMPTY_CATEGORIES_PHRASE`), so the two parts of one block never disagree.
    """
    from app.services.organization import categories as cats

    return [
        (category, counts[category.name])
        for category in cats.CATEGORIES
        if category.name not in cats.DOMAIN_CATEGORIES and cats.indexed(category, counts[category.name])
    ]


def render_summary(
    row: Any, *, tracked_count: int = 0, ctem_work: bool = True, asset_counts: dict[str, int] | None = None
) -> str:
    """The basic block of the primary profile *row*: identity + category index, at most :data:`SUMMARY_MAX_CHARS`.

    ``""`` when no profile is saved. The identity is a handful of short
    fields and the index one line per category of the model, so the block
    never grows with a list's length. *ctem_work* false
    (``organization_context.ctem_work_for``): the CTEM-only fields are left
    out of the "Not filled" line and no brief notice is asked (#1384). The
    "Not filled" line also covers every category the index marks not filled
    (:func:`indexed_categories`, #2968); the brief notice stays on the contract fields.
    """
    import json

    from app.services.content_safety import wrap_untrusted
    from app.services.organization import categories as cats
    from app.services.organization.profile import (
        CONTRACT_FIELDS,
        brief_notice_instruction,
        cached_profile,
        identity_only,
        missing_fields,
        missing_for_run,
        rate_notice,
    )

    if row is None:
        return ""
    identity = identity_only()
    # Parsed once per saved version on this worker (#4191 S3): every chat turn reads this block.
    profile = cached_profile(row)
    facts: dict[str, Any] = {}
    if profile.name:
        facts["name"] = _short(profile.name, 120)
    if profile.sector:
        facts["sector"] = _short(profile.sector + (f" / {profile.sub_sector}" if profile.sub_sector else ""), 120)
    if profile.regions:
        facts["regions"] = profile.regions[:30]
    if profile.size:
        facts["size"] = profile.size
    appetite = profile.risk_appetite
    # Copilot mode (#1690): the identity alone, no risk appetite, currency, category index or CTEM field.
    if not identity and (appetite.annual_loss_threshold is not None or appetite.approval_threshold is not None):
        currency = f" {profile.currency}" if profile.currency else ""
        facts["risk_appetite"] = {
            key: f"{value:g}{currency}"
            for key, value in (
                ("annual_loss_threshold", appetite.annual_loss_threshold),
                ("approval_threshold", appetite.approval_threshold),
            )
            if value is not None
        }
    if profile.currency and not identity:
        facts["currency"] = profile.currency
    if profile.fx_rates and not identity:
        # #1383: the reference rates an agent cites to convert a figure into the currency above.
        facts["fx_rates"] = [
            f"1 {r.from_currency} = {r.rate:g} {r.to_currency} ({r.as_of.isoformat()}, {_short(r.source, 60)})"
            for r in profile.fx_rates[:10]
        ]
    counts = category_counts(profile, tracked_count=tracked_count, asset_counts=asset_counts)
    if identity:
        run_missing = missing_fields(profile)
        labels = dict(CONTRACT_FIELDS)
        missing = [labels[path] for path in run_missing]
        tail = "Not filled: " + (", ".join(missing) if missing else "none") + ". Never guess a missing field."
        head = f"{SUMMARY_HEADER}\nThe organization you work for."
        body = wrap_untrusted(json.dumps(facts, ensure_ascii=False), "organization profile", stable=True)
        return "\n".join([head, body, tail])[:SUMMARY_MAX_CHARS]
    head = (
        f"{SUMMARY_HEADER}\nThe organization you work for. "
        "The rest is in the categories below: read only the one your work needs with "
        'get_organization(category="pirs", query="ransomware") (it pages); category="*" lists them.'
    )
    status = indexed_categories(counts)
    index = "Categories:\n" + "\n".join(cats.index_line(category, count) for category, count in status)
    category_fields = {category.field for category in cats.CATEGORIES}
    labels = dict(CONTRACT_FIELDS)
    # #5929: one list feeds the tail and the brief notice; ``missing_fields`` never names an inventory or
    # CTEM category (``categories.DOMAIN_CATEGORIES``), so neither can. A category field it names is
    # covered in the tail by the index's "not filled" line and the phrase below.
    run_missing = missing_for_run(missing_fields(profile), ctem_work=ctem_work)
    missing = [labels[path] for path in run_missing if path not in category_fields]
    # #2968: the categories the index marks not filled are covered by the tail too, in one fixed phrase
    # (the index names them; the bounded block does not grow with their number).
    if any(not count for _category, count in status):
        missing.append(EMPTY_CATEGORIES_PHRASE)
    tail = "Not filled: " + (", ".join(missing) if missing else "none") + ". Never guess a missing field."
    # Incomplete: every brief of a CTEM run says so, in one info line (#11586, #1384).
    notice = brief_notice_instruction(run_missing) if ctem_work else ""
    if notice:
        tail += " " + notice
    body = wrap_untrusted(json.dumps(facts, ensure_ascii=False), "organization profile", stable=True)
    block = "\n".join([head, body, index, tail])
    if len(block) > SUMMARY_MAX_CHARS:
        # #3023: a profile filling every category outgrows the bound; the compact index drops the
        # per-line call (the head names it) so the "Not filled" tail is never cut.
        index = "Categories:\n" + "\n".join(
            cats.index_line(category, count, with_call=False) for category, count in status
        )
        block = "\n".join([head, body, index, tail])
    # #1773: a currency without a reference rate into it is named, never left to a guessed rate
    # (when the bounded block has room; get_organization always names it).
    rates = rate_notice(profile)
    if rates and len(block) + len(rates) + 1 <= SUMMARY_MAX_CHARS:
        block += "\n" + rates
    if len(block) > SUMMARY_MAX_CHARS:  # bounded fields and a fixed index: never in practice
        block = block[: SUMMARY_MAX_CHARS - 3] + "..."
    return block


async def _tracked(db: AsyncSession) -> list[Any]:
    from app.services import organizations as orgs

    return [o for o in await orgs.list_organizations(db) if o.role == "tracked"]


#: Hard cap of the inventory line (sizes and the functions that query them), in characters.
INVENTORY_LINE_MAX_CHARS = 400


def render_inventory_line(sizes: dict[str, int] | None) -> str:
    """One line: how large the inventory is and the functions that query it, never a row (#2443).

    ``""`` without sizes (no profile, Copilot mode). The functions are
    named from ``inventory_query.INVENTORY_QUERY_TOOLS``, so a renamed
    function cannot leave a stale name in the prompt.
    """
    from app.services.builtin_tools.inventory_query import INVENTORY_QUERY_TOOLS

    if not sizes:
        return ""
    # #3880: the inventory counts the primary assets that have linked assets; beside the profile's
    # count it says so, so "7 primary assets" is never read against the profile's 9.
    primary_label = "primary assets"
    if "profile_primary_assets" in sizes:
        in_profile = int(sizes.get("profile_primary_assets") or 0)
        primary_label = f"primary assets with linked assets (of {in_profile} in the profile)"
    counts = ", ".join(
        f"{int(sizes.get(key) or 0)} {label}"
        for key, label in (
            ("assets", "assets"),
            ("software", "software"),
            ("asset_groups", "asset groups"),
            ("primary_assets", primary_label),
        )
    )
    line = f"Inventory: {counts}. Query it, never guess it: {', '.join(INVENTORY_QUERY_TOOLS)}."
    return line[:INVENTORY_LINE_MAX_CHARS]


async def _inventory_sizes(db: AsyncSession, row: Any) -> dict[str, int] | None:
    """The four inventory counts of *row*'s organization, ``None`` without one (Copilot mode included).

    Plus ``profile_primary_assets``, the primary assets the profile names (#3880).
    """
    import contextlib
    import uuid

    from app.services.inventory.query import inventory_sizes
    from app.services.organization.profile import cached_profile, identity_only

    organization_id = getattr(row, "organization_id", None)
    if identity_only() or not isinstance(organization_id, uuid.UUID):
        return None
    sizes = await inventory_sizes(db, organization_id)
    with contextlib.suppress(ValueError):  # an unreadable profile: the inventory counts alone
        sizes["profile_primary_assets"] = len(cached_profile(row).primary_assets)
    return sizes


async def assignment_run_organization_context(
    db: AsyncSession,
    *,
    agent: Any,
    assignment: Any,
    fleet: object | None,
    organization_ids: list[Any] | None = None,
) -> tuple[str, str]:
    """``(run prompt block, system prompt block)`` of one assignment run.

    Resolved off: neither. Resolved on: a run of a fleet member keeps the
    fuller ``fleet_run_context`` block (today's behaviour) and gets no
    basic block, so the profile appears once; any other run gets the basic
    block.
    """
    from app.services.organization.profile import fleet_run_context

    if not await effective_for(db, agent=agent, assignment=assignment):
        return "", ""
    block = await fleet_run_context(
        db, getattr(agent, "id", None), fleet=fleet, organization_ids=organization_ids, agent=agent
    )
    if block:
        return block, ""
    return "", await organization_summary_for(db, agent=agent, assignment=assignment)


def holds_inventory_tile(agent: object, builtin_tool_ids: object = None) -> bool:
    """Whether *agent* is bound to the "Inventory and findings" tile (stored ids are current, #5251 / #5257).

    *builtin_tool_ids*, when given, are the groups the turn wires instead of the
    agent's stored ones (an evaluation variant's removals applied).
    """
    from app.services.builtin_tools.inventory_tile import INVENTORY_GROUP

    groups = builtin_tool_ids if builtin_tool_ids is not None else getattr(agent, "builtin_tool_ids", None)
    if not isinstance(groups, (list, tuple, set, frozenset)):
        return False
    return INVENTORY_GROUP in {str(g) for g in groups}


async def organization_summary_for(
    db: AsyncSession,
    *,
    agent: object = None,
    assignment: object = None,
    builtin_tool_ids: object = None,
) -> str:
    """The block a turn's system prompt starts with, or ``""`` (resolved off, no profile, unreadable).

    The basic block (identity + category index) alone (#5929): the inventory
    line is the inventory group's (:func:`inventory_context_for`). A failed read
    never fails the turn: the profile is context, and ``get_organization`` stays
    available. *builtin_tool_ids*: the groups the turn wires, as
    :func:`holds_inventory_tile` reads them.
    """
    try:
        if not await effective_for(db, agent=agent, assignment=assignment):
            return ""
        from app.services.organization.profile import agent_list_counts, ctem_work_for, current_version

        row = await current_version(db)
        if row is None:
            return ""
        return render_summary(
            row,
            tracked_count=len(await _tracked(db)),
            ctem_work=await ctem_work_for(db, agent, builtin_tool_ids=builtin_tool_ids),
            asset_counts=await agent_list_counts(db, row.organization_id),
        )
    except Exception as exc:  # context, never a reason to fail a turn
        from app.core.utils import format_exception_message

        logger.warning("Organization summary unreadable: %s", format_exception_message(exc))
        await recover_session(db, exc)
        return ""


async def inventory_context_for(db: AsyncSession, *, agent: object = None, builtin_tool_ids: object = None) -> str:
    """The inventory line of an agent bound to the inventory group, or ``""`` (#5929).

    The line names the group's functions (:func:`render_inventory_line`), so only
    an agent that holds them gets it (#5222); it is the group's context, never part
    of the organization context block, and the organization context mode neither
    adds nor removes it. A failed read never fails the turn. *builtin_tool_ids*:
    as :func:`holds_inventory_tile` reads them.
    """
    if not holds_inventory_tile(agent, builtin_tool_ids):
        return ""
    try:
        from app.services.organization.profile import current_version

        row = await current_version(db)
        if row is None:
            return ""
        return render_inventory_line(await _inventory_sizes(db, row))
    except Exception as exc:  # context, never a reason to fail a turn
        from app.core.utils import format_exception_message

        logger.warning("Inventory line unreadable: %s", format_exception_message(exc))
        await recover_session(db, exc)
        return ""
