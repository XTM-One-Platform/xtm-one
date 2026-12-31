# SPDX-License-Identifier: Apache-2.0

"""Give the findings stored before #7485 the address their source had sent with their signal.

Only the sources that send the page of a finding are read (``SENT_PAGE``), and only the findings with no address. The
address comes from the evidence of the signal of the same record, the last seen first. Nothing else is written: no
state, no date, no signal, no case, and nothing is pushed because of it. A finding that has its address matches no
more, so a second run writes nothing, and a run that was cut goes on at the next start.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, cast

from sqlalchemy import Table, bindparam, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.signal_sources import SENT_PAGE, signal_sources
from app.services.exposure_finding_page import ADDRESS_KEYS, sent_address

logger = logging.getLogger(__name__)

#: The findings read per transaction.
BATCH = 500


async def fill_batch(db: AsyncSession, provider: str, after: uuid.UUID | None) -> tuple[int, uuid.UUID | None]:
    """The next findings of *provider* with no address, after the id *after*: how many got theirs, and the last id
    read (``None`` past the end). The caller commits."""
    from app.models.ctem_signal import CtemSignal as S
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import provider_keys

    names = provider_keys([provider])
    page = select(F.id, F.organization_id, F.external_id).where(
        F.source_provider.in_(names), F.source_link.is_(None), F.external_id.is_not(None), F.external_id != ""
    )
    if after is not None:
        page = page.where(F.id > after)
    # A finding a read is writing is left to that read, or to the next start.
    rows = (await db.execute(page.order_by(F.id).limit(BATCH).with_for_update(skip_locked=True))).all()
    if not rows:
        return 0, None
    sent = [S.evidence[key].as_string().label(key) for key in ADDRESS_KEYS]
    signals = await db.execute(
        select(S.organization_id, S.source_external_id, *sent)
        .where(
            S.organization_id.in_({r.organization_id for r in rows}),
            func.lower(S.source_provider).in_(names),
            S.source_external_id.in_({r.external_id for r in rows}),
        )
        .order_by(S.last_seen_at.desc(), S.id)
    )
    address: dict[tuple[Any, str], str] = {}
    for signal in signals.all():
        if sent_url := sent_address(dict(signal._mapping)):
            address.setdefault((signal.organization_id, signal.source_external_id), sent_url)
    found = [
        {"finding": r.id, "address": url} for r in rows if (url := address.get((r.organization_id, r.external_id)))
    ]
    if found:
        table = cast(Table, F.__table__)
        # The date of the last change is kept: the finding itself did not change.
        await db.execute(
            table.update()
            .where(table.c.id == bindparam("finding"))
            .values(source_link=bindparam("address"), updated_at=table.c.updated_at),
            found,
        )
    return len(found), rows[-1].id


async def run_repair() -> dict[str, int]:
    """Fill every stored finding whose signal holds its address, a batch per transaction; how many per provider."""
    from app.core.database import async_session

    out: dict[str, int] = {}
    for provider in sorted(p for p, declared in signal_sources().items() if declared.finding_page == SENT_PAGE):
        after: uuid.UUID | None = None
        while True:
            async with async_session() as db:
                filled, after = await fill_batch(db, provider, after)
                await db.commit()
            out[provider] = out.get(provider, 0) + filled
            if after is None:
                break
    if any(out.values()):
        logger.info("CTEM #7485: findings given the address their source had sent: %s", out)
    return out


__all__ = ["BATCH", "fill_batch", "run_repair"]
