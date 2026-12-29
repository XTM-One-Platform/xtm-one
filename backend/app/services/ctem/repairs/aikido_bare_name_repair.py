# SPDX-License-Identifier: Apache-2.0

"""#6136: decide again, once at upgrade, the Aikido signals parked on a bare repository name.

Before #6136 an Aikido issue completed from its detail (#5596) named its code repository by the bare
name the detail answers (``connectors``) next to its id, and :func:`app.integrations.providers.aikido.repo_names.enrich`
read no id once a name was present: the ``owner/name`` the inventory row carries was never written,
and every such signal parked ``to_validate`` / ``subject_unresolved``.

Version ``6136.2``: the first pass wrote the forge API path the repository detail answers in its first URL
field (``repos/Org/connectors``, from ``https://api.github.com/repos/Org/connectors``) as the name, which
no inventory row carries either. A signal recording that form is read again: its id (the number that
follows the API name or its bare name in ``evidence.assets``) is resolved once more, and the API name is
replaced by the ``owner/name`` it stands for.

This repair reads the parked ``aikido`` signals (``to_validate`` / ``subject_unresolved`` only: a
dismissed, discarded or decided signal is never read), rebuilds the repository fields each one
recorded (the name in ``code_repo_name`` / ``container_repo_name``, the id the listener wrote right
after it in ``evidence.assets``), runs the same :func:`enrich` with the integration that delivered
it (``xtm_integration_id``), writes the evidence it adds, and decides the signal again. A signal
whose evidence gains nothing is left as it is. Idempotent: a decided signal leaves the selection,
and a second run finds the same evidence. Bounded: at most :data:`MAX_SIGNALS` per run, decided
:data:`DECIDE_BATCH` at a time. The signal's ref and dedupe key are kept.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica at a time (an
advisory lock), with a Redis marker (``ctem_upgrade_repairs``).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6136.2"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:aikido-bare-name-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-aikido-bare-name-repair"
#: Parked signals one run reads at most.
MAX_SIGNALS = 20_000
#: Signals decided again per batch.
DECIDE_BATCH = 200
#: The name key and the id key the listener writes in that order to ``evidence.assets``.
_NAME_ID_KEYS: tuple[tuple[str, str], ...] = (
    ("code_repo_name", "code_repo_id"),
    ("container_repo_name", "container_repo_id"),
)


def delivery_body(evidence: dict[str, Any]) -> dict[str, Any]:
    """The repository fields a parked Aikido signal recorded, as a delivery body (pure).

    The listener (``providers/aikido/deliveries.py``) writes each name followed by its id to
    ``evidence.assets``; the id is the numeric value right after the name, when there is one. A code
    repository name in a forge API form (``repos/Org/connectors``, written by the first pass of this repair
    ahead of the delivered bare name) also looks for the id after that bare name (``connectors``).
    """
    from app.integrations.providers.aikido.repo_names import api_repository_name, is_api_repository_name

    assets = [str(a) for a in evidence.get("assets") or []]
    body: dict[str, Any] = {}
    for name_key, id_key in _NAME_ID_KEYS:
        name = str(evidence.get(name_key) or "").strip()
        if not name:
            continue
        body[name_key] = name
        candidates = [name]
        if name_key == "code_repo_name" and is_api_repository_name(name):
            bare = api_repository_name(name).rsplit("/", 1)[-1]
            if bare:
                candidates.append(bare)
        for candidate in candidates:
            if candidate not in assets:
                continue
            following = assets[assets.index(candidate) + 1 : assets.index(candidate) + 2]
            if following and following[0].strip().isdigit():
                body[id_key] = following[0].strip()
                break
    return body


async def refresh_evidence(row: Any, *, read: Any = None) -> bool:
    """Run :func:`enrich` on a parked signal's recorded fields; whether its evidence changed."""
    from app.integrations.providers.aikido.repo_names import enrich
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    evidence = dict(row.evidence or {})
    body = delivery_body(evidence)
    if not body:
        return False
    fields: dict[str, Any] = {"ref": str(row.subject_ref or ""), "evidence": dict(evidence)}
    await enrich(fields, {"payload": body}, str(evidence.get(INTEGRATION_EVIDENCE) or "") or None, read=read)
    if fields["evidence"] == evidence:
        return False
    row.evidence = fields["evidence"]
    return True


async def parked_signals(db: AsyncSession) -> list[Any]:
    """The Aikido signals waiting ``to_validate`` / ``subject_unresolved``, oldest first."""
    from app.models.ctem_signal import CtemSignal

    return list(
        (
            await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.source_provider == "aikido",
                    CtemSignal.state == "to_validate",
                    CtemSignal.decision["reason_code"].as_string() == "subject_unresolved",
                )
                .order_by(CtemSignal.updated_at)
                .limit(MAX_SIGNALS)
            )
        ).scalars()
    )


async def redecide_parked(db: AsyncSession, *, now: datetime | None = None, read: Any = None) -> dict[str, int]:
    """Refresh the evidence of the parked Aikido signals and decide again those it changed. The caller commits."""
    from app.services.ctem.scoping import scope_gate_store as store

    at = now or datetime.now(UTC)
    rows = await parked_signals(db)
    changed = [row for row in rows if await refresh_evidence(row, read=read)]
    totals: dict[str, int] = {"parked": len(rows), "refreshed": len(changed)}
    if not changed:
        return totals
    await db.flush()
    for start in range(0, len(changed), DECIDE_BATCH):
        counts = await store._decide_again(db, changed[start : start + DECIDE_BATCH], now=at, isolate=True)
        for state, count in counts.items():
            totals[f"decided_{state}"] = totals.get(f"decided_{state}", 0) + count
    return totals


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM Aikido bare name repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM Aikido bare name repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#6136: :func:`redecide_parked` once per repair version, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals: dict[str, int] = {"parked": 0, "refreshed": 0}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await redecide_parked(db)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6136 Aikido bare name repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM Aikido bare name repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "UPGRADE_REPAIR_VERSION",
    "delivery_body",
    "redecide_parked",
    "refresh_evidence",
    "run_upgrade_repair",
]
