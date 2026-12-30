# SPDX-License-Identifier: Apache-2.0

"""The PIRs that count in a relevance verdict: enabled in the Intelligence policy and still in OpenCTI (#7328)."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)


def pir_key(value: object) -> str:
    """A PIR id in one form: ``pir--<uuid>`` read as ``<uuid>`` (pure)."""
    return str(value or "").strip().lower().removeprefix("pir--")


def _of_profile(profile: Any) -> frozenset[str] | None:
    """The PIR ids *profile* holds (:func:`pir_key`), ``None`` when it does not say (pure)."""
    ids = getattr(profile, "pir_ids", None)
    return frozenset(key for i in ids if (key := pir_key(i))) if isinstance(ids, (list, tuple)) else None


async def active_of(db: Any, profile: Any) -> frozenset[str] | None:
    """The PIRs enabled in the Intelligence policy that an OpenCTI still answers; the ones of *profile* when the
    policy holds no PIR yet. ``None`` when the policy cannot be read, so nothing is ruled out."""
    from app.models.organization_pir import OrganizationPir

    try:
        async with db.begin_nested():
            query = select(OrganizationPir.pir_id, OrganizationPir.enabled, OrganizationPir.gone_at)
            rows = (await db.execute(query)).all()
    except Exception:
        logger.warning("CTEM relevance: the Intelligence policy was not read for its PIRs", exc_info=True)
        return None
    if not rows:
        return _of_profile(profile)
    return frozenset(pir_key(pir_id) for pir_id, enabled, gone_at in rows if enabled and gone_at is None)


async def read_active(db: Any, organization_id: Any = None) -> frozenset[str] | None:
    """The active PIRs of the organization; ``None`` when its profile cannot be read, so nothing is ruled out."""
    from app.services.organization import profile as org_context

    try:
        async with db.begin_nested():
            _row, profile = await org_context.current_profile(db, organization_id)
    except Exception:
        logger.warning("CTEM relevance: the organization profile was not read for its PIRs", exc_info=True)
        return None
    return await active_of(db, profile)


def why_not(pir_id: object, active: frozenset[str]) -> str:
    """Why the PIR *pir_id* a verdict cites does not count (pure)."""
    if not active:
        return "the organization has no active PIR"
    return f"PIR {pir_id} is not active" if pir_id else "no PIR is named in pir_id"


def counted(relevance: Any, active: frozenset[str] | None) -> tuple[Any, str]:
    """*relevance* without the figures of a PIR that is not active, and why its PIR rule is refused (pure).

    The second value is ``""`` unless the record rests on that PIR (``rule`` ``pir_bar``).
    """
    if active is None or not isinstance(relevance, Mapping):
        return relevance, ""
    pir_id = relevance.get("pir_id")
    if pir_key(pir_id) in active:
        return relevance, ""
    if relevance.get("rule") == "pir_bar":
        return relevance, f"relevance.rule pir_bar does not apply: {why_not(pir_id, active)}"
    if active and not pir_id:
        return relevance, ""
    return {k: v for k, v in relevance.items() if k not in ("pir_score", "pir_bar")}, ""
