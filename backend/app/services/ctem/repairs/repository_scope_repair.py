# SPDX-License-Identifier: Apache-2.0

"""One-off repair of the GitHub signals of repositories the asset sync never imports (#4205).

Before #4205 the GitHub repository listeners (Dependabot, repository advisory, secret
scanning, code scanning) did not carry whether the repository is a fork or archived, so the
signals of the forks the GitHub assets sync leaves out (``keep_repository``) waited in
``to_validate`` / ``subject_unresolved`` forever. This repair reads, once per repository, the
``fork`` and ``archived`` flags of the repositories those waiting signals name (with the
administrator's own GitHub credential, as the purge's resync does), writes the flags into the
evidence of each signal and decides it again: the gate then discards it
``repository_not_imported`` when every enabled GitHub assets sync leaves that kind out.

*dry_run* (the default) reads GitHub and counts, and writes nothing. The caller commits.
Design: ``dev-docs/ctem-scope-gate.md`` (repository not imported).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services.ctem.scoping import scope_gate as gate

logger = logging.getLogger(__name__)

#: Waiting signals one call reads at most, and distinct repositories it asks GitHub about.
MAX_SIGNALS = 20_000
MAX_REPOSITORIES = 1_000
#: Signals decided again per batch on a real run.
DECIDE_BATCH = 200

#: Reads ``owner/name`` and answers ``{"fork": bool, "archived": bool}``, or ``None`` when GitHub did not answer.
RepositoryReader = Callable[[str], Awaitable[dict[str, Any] | None]]


def repository_of(row: CtemSignal) -> str:
    """The ``owner/name`` a GitHub signal names in its evidence, ``""`` when none."""
    return str((row.evidence or {}).get("repository") or "").strip().strip("/")


def flags_of(repository: dict[str, Any]) -> dict[str, bool]:
    """The evidence flags of a GitHub repository answer (``providers/github/deliveries.py``, ``repository_scope``)."""
    from app.integrations.providers.github.deliveries import repository_scope

    return repository_scope(repository)


async def waiting_signals(db: AsyncSession, organization_id: uuid.UUID) -> list[CtemSignal]:
    """The GitHub signals waiting ``to_validate`` / ``subject_unresolved``, oldest first."""
    return list(
        (
            await db.execute(
                select(CtemSignal)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.source_provider == "github",
                    CtemSignal.state == "to_validate",
                    CtemSignal.decision["reason_code"].as_string() == "subject_unresolved",
                )
                .order_by(CtemSignal.updated_at)
                .limit(MAX_SIGNALS)
            )
        ).scalars()
    )


async def repair_repository_scope(
    db: AsyncSession,
    organization_id: uuid.UUID,
    read_repository: RepositoryReader,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Flag the waiting GitHub signals of fork and archived repositories, then decide them again (#4205).

    Answers ``waiting`` (signals read), ``repositories`` (distinct names), ``read`` and ``unread``
    (GitHub answers), ``flagged`` (signals whose repository is a fork or archived, by kind),
    ``left_out`` (the kinds every enabled GitHub assets sync leaves out), ``would_discard`` (flagged
    signals of a kind left out) and, on a real run, ``decided`` (the states after the gate).
    """
    from app.services.ctem.scoping import scope_gate_store as store
    from app.services.inventory.connectors.code import GITHUB

    at = now or datetime.now(UTC)
    rows = await waiting_signals(db, organization_id)
    names = sorted({name for name in (repository_of(r) for r in rows) if name})
    asked = names[:MAX_REPOSITORIES]
    answers: dict[str, dict[str, bool]] = {}
    unread: list[str] = []
    for name in asked:
        try:
            answer = await read_repository(name)
        except Exception:
            logger.info("CTEM repository scope repair: %s not read", name, exc_info=True)
            answer = None
        if answer is None:
            unread.append(name)
            continue
        answers[name] = flags_of(answer)
    left_out = set(await store.repositories_left_out(db, GITHUB))
    flagged: dict[str, int] = {}
    chosen: list[CtemSignal] = []
    would_discard = 0
    for row in rows:
        flags = answers.get(repository_of(row)) or {}
        if not flags:
            continue
        kinds = [gate.REPOSITORY_LEFT_OUT[flag] for flag in flags]
        for kind in kinds:
            flagged[kind] = flagged.get(kind, 0) + 1
        if left_out.intersection(kinds):
            would_discard += 1
        chosen.append(row)
        if not dry_run:
            row.evidence = {**(row.evidence or {}), **flags}
    result: dict[str, Any] = {
        "dry_run": dry_run,
        "waiting": len(rows),
        "repositories": len(names),
        "read": len(answers),
        "unread": unread[:50],
        "unread_count": len(unread),
        "repositories_not_asked": max(0, len(names) - len(asked)),
        "flagged": flagged,
        "left_out": sorted(left_out),
        "would_discard": would_discard,
        "examples": sorted({repository_of(r) for r in chosen})[:50],
    }
    if dry_run or not chosen:
        return result
    await db.flush()
    decided: dict[str, int] = {}
    for start in range(0, len(chosen), DECIDE_BATCH):
        counts = await store._decide_again(db, chosen[start : start + DECIDE_BATCH], now=at, isolate=True)
        for state, count in counts.items():
            decided[state] = decided.get(state, 0) + count
    result["decided"] = decided
    return result


#: Why the repair read nothing: the administrator holds no GitHub credential.
NO_CREDENTIAL = "no GitHub integration with a credential of this administrator"


async def github_token(sessions: Any, actor_id: Any) -> str | None:
    """The administrator's token on the first GitHub integration they reach (the purge resync's rule, #3157)."""
    from app.services.ctem.scheduling.signal_resync import starter_credential, visible_integrations

    for integration in await visible_integrations(sessions, "github", actor_id):
        _holder, token = await starter_credential(sessions, integration, "github", actor_id)
        if token:
            return token
    return None


async def run_repair(
    db: AsyncSession, sessions: Any, organization_id: uuid.UUID, actor_id: Any, *, dry_run: bool = True
) -> dict[str, Any]:
    """:func:`repair_repository_scope` reading ``GET /repos/{owner/name}`` with the administrator's credential."""
    from app.core.egress import egress_client
    from app.integrations.providers.github._common import _BASE_URL, _PROVIDER, _headers, safe_request

    token = await github_token(sessions, actor_id)
    if not token:
        return {"dry_run": dry_run, "error": NO_CREDENTIAL}
    async with egress_client(timeout=30) as client:

        async def read(name: str) -> dict[str, Any] | None:
            resp, err = await safe_request(
                client,
                "get",
                f"{_BASE_URL}/repos/{name}",
                _PROVIDER,
                f"read the repository {name}",
                headers=_headers(token),
            )
            if err or resp is None:
                return None
            body = resp.json()
            return body if isinstance(body, dict) else None

        return await repair_repository_scope(db, organization_id, read, dry_run=dry_run)
