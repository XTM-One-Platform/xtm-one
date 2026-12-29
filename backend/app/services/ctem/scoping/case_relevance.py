# SPDX-License-Identifier: Apache-2.0

"""The scores and the relevance a case records."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)


async def case_scores(db: AsyncSession, case: CtemCase) -> dict[str, Any]:
    """The highest CVSS and EPSS the signals of *case* hold, with their sources (#5760).

    Read from each member signal's own facts (``signal_facts.signal_own_facts``); a score no
    member holds is left out (#2225: unknown, never 0). ``{}`` when the store cannot be read.
    """
    from app.services.ctem.risks.signal_facts import signal_own_facts

    try:
        async with db.begin_nested():
            rows = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    except Exception:  # a score read never refuses a join
        logger.info("CTEM case scores unreadable for case %s", getattr(case, "id", None), exc_info=True)
        return {}
    out: dict[str, Any] = {}
    for row in rows:
        facts = signal_own_facts(getattr(row, "evidence", None), getattr(row, "decision", None))
        for name in ("cvss", "epss"):
            value = facts.get(name)
            if value is not None and (out.get(name) is None or value > out[name]):
                out[name] = value
                out[f"{name}_source"] = facts.get(f"{name}_source") or "case"
    return out


#: The analyst's relevance figures of a scoping verdict (#5329): one ``relevance`` event written in the
#: same write as its ``Verdict scoping:`` note, at the same instant, ``evidence`` the record as JSON.
RELEVANCE_KIND = "relevance"


def relevance_of(evidence: str | None) -> dict[str, Any] | None:
    """The stored relevance record of a ``relevance`` event (#5329), ``None`` when unreadable."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


#: The event a re-keyed survivor records its CVEs in (#5606): ``evidence`` ``{cve_ids, kev_cve_ids}`` as JSON.
CVE_RECORD_KIND = "cve_record"


def recorded_cves(events: list[Any]) -> dict[str, list[str]]:
    """``{cve_ids, kev_cve_ids}`` the ``cve_record`` events of a case hold, each CVE once (#5606, pure)."""
    cves: list[str] = []
    kev: list[str] = []
    for row in events or []:
        if getattr(row, "kind", None) != CVE_RECORD_KIND:
            continue
        try:
            record = json.loads(getattr(row, "evidence", None) or "")
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict):
            cves += [str(c) for c in record.get("cve_ids") or [] if isinstance(c, str)]
            kev += [str(c) for c in record.get("kev_cve_ids") or [] if isinstance(c, str)]
    return {"cve_ids": list(dict.fromkeys(cves)), "kev_cve_ids": list(dict.fromkeys(kev))}
