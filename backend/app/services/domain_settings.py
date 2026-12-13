# SPDX-License-Identifier: Apache-2.0

"""The signals, exposure policy and cases settings, each in its own table (#5251).

The organization profile (``services/organization_context.py``) was the one JSON
of every setting. Three domains move out of it, each to its table of
``models/domain_settings.py``, one row per organization:

- ``signals``: the sources that feed the signals and the outside lens passes;
- ``exposure_policy``: how an exposure is prioritized and validated;
- ``cases``: how the cases are scored, recomputed, owned and ticketed.

During the move (PR #5251, slice 1) a profile save writes each domain's fields
to its table as well (:func:`write_from_profile`), so the tables hold the same
values as the profile; the readers move to :func:`read_settings` next, then the
fields leave the profile JSON.
"""

import uuid
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_settings import DOMAIN_SETTINGS_MODELS

#: The profile fields of each settings domain. ``alembic/versions/s5251domset01_*`` copies the same.
DOMAIN_FIELDS: dict[str, tuple[str, ...]] = {
    "signals": (
        "signal_sources",
        "attack_surface",
        "evidence_health",
        "owned_domains",
        "address_ranges",
        "asset_identity",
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
        "ticketing",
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
    merged = {**(dict(row.settings or {}) if row is not None else {}), **domain_values(domain, values)}
    if row is None:
        row = model(organization_id=organization_id, revision=1, settings=merged, author_user_id=author_user_id)
        db.add(row)
    else:
        row.revision = current + 1
        row.settings = merged
        row.author_user_id = author_user_id
    await db.flush()
    return row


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
