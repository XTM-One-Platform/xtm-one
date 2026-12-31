# SPDX-License-Identifier: Apache-2.0

"""The signals, exposure policy and cases settings, each in its own table (#5251).

The organization profile (``services/organization/profile.py``) was the one JSON
of every setting. Three domains move out of it, each to its table of
``models/domain_settings.py``, one row per organization:

- ``signals``: the sources that feed the signals and the outside lens passes;
- ``exposure_policy``: how an exposure is prioritized and validated;
- ``cases``: how the cases are scored, recomputed and owned (their ticket behaviours
  have their own table, ``models/ticket_behaviors.py``, #5258).

During the move (PR #5251, slice 1) a profile save writes each domain's fields
to its table as well (:func:`write_from_profile`), so the tables hold the same
values as the profile. Since slice 2b the readers take these fields from the
tables (:func:`overlay`, :func:`stored_value`), the profile JSON answering only a
field no table holds yet; the fields then leave the profile JSON.
"""

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_settings import DOMAIN_SETTINGS_MODELS

logger = logging.getLogger(__name__)

#: The profile fields of each settings domain. ``alembic/versions/s5251domset01_*`` copies the same.
DOMAIN_FIELDS: dict[str, tuple[str, ...]] = {
    "signals": (
        "signal_sources",
        "attack_surface",
        "evidence_health",
        "owned_domains",
        "address_ranges",
        "asset_identity",
        "asset_retention",
    ),
    "exposure_policy": (
        "prioritization_policy",
        "validation_sample_groups",
        "validation_reachability_controls",
        "posture_target",
    ),
    "cases": (
        "case_attention",
        "cases_recompute",
        "case_default_owner",
        "case_decision_fallback",
    ),
}


class StaleSettingsError(Exception):
    """A save named a revision another save already replaced (answered 409)."""

    def __init__(self, domain: str, expected: int, current: int) -> None:
        super().__init__(f"{domain} settings changed since revision {expected} (now {current}): reload and retry")
        self.domain = domain
        self.expected = expected
        self.current = current


def _model(domain: str) -> Any:
    if domain not in DOMAIN_SETTINGS_MODELS:
        raise ValueError(f"unknown settings domain {domain!r}: one of {', '.join(DOMAIN_SETTINGS_MODELS)}")
    return DOMAIN_SETTINGS_MODELS[domain]


def domain_values(domain: str, values: dict[str, Any]) -> dict[str, Any]:
    """The fields of *domain* among *values* (a dumped profile or a settings payload), others left out."""
    return {field: values[field] for field in DOMAIN_FIELDS[domain] if field in values}


async def settings_row(db: AsyncSession, domain: str, organization_id: uuid.UUID) -> Any | None:
    """The stored row of *domain* for *organization_id*, or ``None`` before its first save."""
    model = _model(domain)
    return (
        await db.execute(select(model).where(model.organization_id == organization_id).limit(1))
    ).scalar_one_or_none()


async def read_settings(db: AsyncSession, domain: str, organization_id: uuid.UUID) -> dict[str, Any]:
    """The stored fields of *domain* for *organization_id* (``{}`` before the first save)."""
    row = await settings_row(db, domain, organization_id)
    return dict(row.settings or {}) if row is not None else {}


def _keep_unmoved(merged: dict[str, Any], stored: Mapping[str, Any]) -> None:
    """Keep the accepted risks an instance not yet updated stored in the policy until the ledger takes them (#6744)."""
    was, policy = stored.get("prioritization_policy"), merged.get("prioritization_policy")
    if isinstance(was, Mapping) and was.get("accepted_risks") and isinstance(policy, Mapping):
        merged["prioritization_policy"] = {**policy, "accepted_risks": was["accepted_risks"]}


def _changes_criticality(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether the scope gate reads another criticality rule in *after* (#7389), a field never saved at its default."""
    from app.services.organization.profile import criticality_settings

    was, now = (criticality_settings(s.get("prioritization_policy")) for s in (before, after))
    return was != now


async def save_settings(
    db: AsyncSession,
    domain: str,
    organization_id: uuid.UUID,
    values: dict[str, Any],
    *,
    author_user_id: uuid.UUID | None,
    expected_revision: int | None = None,
) -> Any:
    """Merge the fields of *domain* in *values* over the stored row and raise its revision (the caller commits).

    *expected_revision* (the revision the caller read) raises :class:`StaleSettingsError`
    when another save came in between, checked under a row lock. A value of another
    domain is ignored.
    """
    model = _model(domain)
    row = (
        await db.execute(select(model).where(model.organization_id == organization_id).with_for_update())
    ).scalar_one_or_none()
    current = row.revision if row is not None else 0
    if expected_revision is not None and expected_revision != current:
        raise StaleSettingsError(domain, expected_revision, current)
    before: dict[str, Any] = dict(row.settings or {}) if row is not None else {}
    merged = {**before, **domain_values(domain, values)}
    _keep_unmoved(merged, before)
    if row is None:
        row = model(organization_id=organization_id, revision=1, settings=merged, author_user_id=author_user_id)
        db.add(row)
    else:
        row.revision = current + 1
        row.settings = merged
        row.author_user_id = author_user_id
    if domain == "exposure_policy" and _changes_criticality(before, merged):
        # The signals held for their scope are decided again (``ctem/scoping/changed_recheck.py``).
        row.signals_due_at = datetime.now(UTC)
    await db.flush()
    return row


async def stored_fields(db: Any, organization_id: object) -> dict[str, Any]:
    """Every field the three settings tables hold for *organization_id*, in one read (``{}`` when none).

    Never raises: a session that cannot answer (a test double, a read refused) answers ``{}``
    and the caller keeps the profile's values. The read runs in its own savepoint, so a refused
    read never aborts the caller's transaction.
    """
    if not isinstance(organization_id, uuid.UUID) or not isinstance(db, AsyncSession):
        return {}
    try:
        parts = [
            select(literal(domain).label("domain"), model.__table__.c.settings).where(
                model.__table__.c.organization_id == organization_id
            )
            for domain, model in DOMAIN_SETTINGS_MODELS.items()
        ]
        async with db.begin_nested():
            rows = (await db.execute(union_all(*parts))).all()
        held: dict[str, Any] = {}
        for domain, settings in rows:
            if isinstance(settings, Mapping):
                held.update(domain_values(str(domain), dict(settings)))
        return held
    except Exception:  # never a reason to fail a read: the profile's values stand
        logger.debug("domain settings unreadable for %s", organization_id, exc_info=True)
        return {}


async def held_fields(db: Any, organization_id: object) -> dict[str, Any]:
    """Every profile field stored outside the profile JSON for *organization_id*.

    The settings tables' fields (:func:`stored_fields`) and the inventory lists of
    ``services/inventory/entries.py`` (#5251 S4b): what :func:`attach` and :func:`overlay` lay over
    the stored profile JSON. ``{}`` when none.
    """
    from app.services.inventory.entries import stored_lists

    return {**await stored_fields(db, organization_id), **await stored_lists(db, organization_id)}


async def overlay[P: BaseModel](db: Any, organization_id: object, profile: P) -> P:
    """*profile* (an organization profile model) with the fields stored outside its JSON (#5251 S2b, S4b).

    The settings tables and the inventory table are the source of these fields; a field none
    holds keeps the profile's value. A stored value the model refuses is left out (logged),
    never a failed read.
    """
    return apply(profile, await held_fields(db, organization_id), organization_id)


def apply[P: BaseModel](profile: P, held: Mapping[str, Any], organization_id: object = None) -> P:
    """*profile* with the settings fields *held* names laid over it (no read; see :func:`overlay`)."""
    if not held:
        return profile
    fields = {name: value for name, value in held.items() if name in type(profile).model_fields}
    if not fields:
        return profile
    try:
        parsed = type(profile).model_validate(fields)
    except ValueError:
        logger.warning("domain settings of %s refused by the profile model; profile values kept", organization_id)
        return profile
    return profile.model_copy(update={name: getattr(parsed, name) for name in fields})


#: Every profile field the three settings tables hold (the keys a stored profile JSON no longer carries).
SETTINGS_FIELDS: frozenset[str] = frozenset(field for fields in DOMAIN_FIELDS.values() for field in fields)


def without_settings(values: Mapping[str, Any]) -> dict[str, Any]:
    """*values* (a dumped profile) without the fields of the settings and inventory tables (#5251 S2c, S4b).

    What ``organization_profiles`` stores: the organization's own fields.
    """
    from app.services.inventory.entries import ENTRY_FIELDS

    return {key: value for key, value in values.items() if key not in SETTINGS_FIELDS and key not in ENTRY_FIELDS}


def remember(row: Any, held: Mapping[str, Any]) -> None:
    """Keep *held* (the settings fields of *row*'s organization) on the profile *row* for ``full_profile``."""
    state = getattr(row, "__dict__", None)
    if isinstance(state, dict):
        state["_domain_settings"] = dict(held)


async def attach(db: Any, row: Any) -> Any:
    """*row* (an ``organization_profiles`` row) with its settings fields read onto it (#5251 S2c); *row* answered.

    ``row.full_profile`` then answers the profile JSON with these fields, as a reader of the whole
    profile (a writer basing its save on it, the agent block, the contract check) needs it.
    """
    if row is not None:
        remember(row, await held_fields(db, getattr(row, "organization_id", None)))
    return row


async def stored_profile(db: Any, row: Any) -> dict[str, Any]:
    """The raw stored profile JSON of *row* with the fields of the settings and inventory tables laid over it.

    For a reader of the raw JSON (no model validation): ``{}`` when *row* is ``None``.
    """
    if row is None:
        return {}
    raw = getattr(row, "profile", None)
    base = dict(raw) if isinstance(raw, Mapping) else {}
    return {**base, **await held_fields(db, getattr(row, "organization_id", None))}


async def write_from_profile(
    db: AsyncSession, organization_id: uuid.UUID, profile: BaseModel, *, author_user_id: uuid.UUID | None
) -> list[str]:
    """Write the domain fields a saved profile carries to their tables; the domains whose values changed.

    A profile model without a domain's fields (a tracked organization's) writes nothing.
    A domain whose stored values are the same is left as it is (its revision stays).
    """
    dumped = profile.model_dump(mode="json")
    changed: list[str] = []
    for domain in DOMAIN_FIELDS:
        values = domain_values(domain, dumped)
        if not values:
            continue
        stored = await read_settings(db, domain, organization_id)
        if all(stored.get(field) == value for field, value in values.items()):
            continue
        await save_settings(db, domain, organization_id, values, author_user_id=author_user_id)
        changed.append(domain)
    return changed
