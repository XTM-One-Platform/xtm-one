# SPDX-License-Identifier: Apache-2.0

"""Store the cloud configuration findings kept as code flaws before #7468 as the misconfigurations they are.

A provider declares the kind of its findings with its signal source (``SignalSource.finding_kind``); before, the kind
came from the trigger path alone. Only ``kind`` is written (and the path of a row stored before the path was kept):
the finding keeps its identity, its state, its dates and its case, no event is raised and nothing is routed. The row
triggers of ``exposure_finding_counts`` move the daily counts. A corrected row matches no more, so the rows are the
marker and a second run writes nothing; a row a former build writes during a rollout is corrected at the next start.
"""

from __future__ import annotations

import logging

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.signal_sources import signal_sources

logger = logging.getLogger(__name__)

#: The findings corrected per transaction.
BATCH = 1000


def corrections() -> list[tuple[str, str, str, str]]:
    """``(provider, path, the kind of the path, the declared kind)`` of each source that declares one (pure)."""
    from app.services.exposure_findings import PATH_KINDS

    return sorted(
        {
            (provider, s.path, PATH_KINDS[s.path], s.finding_kind)
            for provider, declared in signal_sources().items()
            for s in declared.sources
            if s.finding_kind and s.path in PATH_KINDS and PATH_KINDS[s.path] not in ("secret", s.finding_kind)
        }
    )


async def correct_batch(db: AsyncSession, provider: str, path: str, before: str, after: str) -> int:
    """Correct the next :data:`BATCH` findings of *provider* on *path*; how many. The caller commits."""
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import PATH_KINDS, provider_keys

    # A row stored before the path was kept holds none: its kind names its path when one path alone gives that kind.
    alone = [p for p, kind in PATH_KINDS.items() if kind == before] == [path]
    ids = list(
        (
            await db.execute(
                select(F.id)
                .where(
                    F.source_provider.in_(provider_keys([provider])),
                    F.kind == before,
                    or_(F.trigger_path == path, F.trigger_path.is_(None)) if alone else F.trigger_path == path,
                    # Keyed on a CVE it keeps the kind of its path (``exposure_findings.stored_kind``).
                    func.upper(F.finding_key).not_like("CVE-%"),
                )
                .order_by(F.id)
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            )
        ).scalars()
    )
    if ids:
        # The date of the last change is kept: the finding itself did not change.
        await db.execute(
            update(F)
            .where(F.id.in_(ids))
            .values(kind=after, trigger_path=path, updated_at=F.updated_at)
            .execution_options(synchronize_session=False)
        )
    return len(ids)


async def run_repair() -> dict[str, int]:
    """Correct every stored finding, a batch per transaction; how many per provider."""
    from app.core.database import async_session

    out: dict[str, int] = {}
    for provider, path, before, after in corrections():
        while True:
            async with async_session() as db:
                done = await correct_batch(db, provider, path, before, after)
                await db.commit()
            out[provider] = out.get(provider, 0) + done
            if not done:
                break
    if any(out.values()):
        logger.info("CTEM #7468: findings stored under the kind their source declares: %s", out)
    return out


__all__ = ["BATCH", "correct_batch", "corrections", "run_repair"]
