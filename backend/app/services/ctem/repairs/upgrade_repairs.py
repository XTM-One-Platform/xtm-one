# SPDX-License-Identifier: Apache-2.0

"""The CTEM upgrade steps: run by the worker at its start (#4671).

A step keeps its own marker and its own lock, so it does its work once, on one replica.

* the worker runs them at its start, one after the other (:func:`run_in_worker`, from
  ``background_role.run_worker_loops``), so one step holds at most its own two connections;
* a web process runs them only when no worker holds the background work once
  :data:`WEB_GRACE_SECONDS` have passed after its boot (:func:`run_in_web`): a deployment without a
  worker keeps them, a rollout leaves them to the new worker.

Never raises: a step that raises is logged and the next one runs. The repairs that release 1.261228.1
already runs are removed (#7232): an older installation upgrades to it first (``UPGRADING.md``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.utils import format_exception_message
from app.services.ctem.repairs import (
    finding_address_backfill,
    finding_kind_correction,
    merged_gate_backfill,
    reopened_issue_backfill,
    reopened_proof_backfill,
    signal_routes_upgrade,
    silent_reopening_undo,
)

logger = logging.getLogger(__name__)

#: Seconds a web process waits after its boot before it asks whether a worker holds the work.
#: A worker starting in the same rollout writes its heartbeat within this time.
WEB_GRACE_SECONDS = 90.0


def _repairs() -> list[tuple[str, Callable[[], Awaitable[Any]]]]:
    """The steps, in the order they run: (task name, coroutine function)."""
    return [
        # #4686: the first signal sources and routes of an organization that has none (the rows are the marker).
        ("ctem-signal-routes-upgrade", signal_routes_upgrade.run_upgrade_repair),
        # #7343: the passes of the cases reopened before the upgrade (the mark on the pass is the marker).
        ("ctem-reopened-proof-backfill", reopened_proof_backfill.run_repair),
        # #7441: the waits a merge left open on a decision it had cancelled (a wait it ended is the marker).
        ("ctem-merged-gate-backfill", merged_gate_backfill.run_repair),
        # #7453: the issues reopened on a silence that came after their fix (the close it writes is the marker).
        ("ctem-silent-reopening-undo", silent_reopening_undo.run_repair),
        # #7484: the issues of the cases reopened without them over a proven exposure (an open issue is the marker).
        ("ctem-reopened-issue-backfill", reopened_issue_backfill.run_repair),
        # #7485: the page of a finding its source had sent with its signal (a finding that has it matches no more).
        ("ctem-finding-address-backfill", finding_address_backfill.run_repair),
        # #7468: the cloud configuration findings stored as code flaws (a corrected finding matches no more).
        ("ctem-finding-kind-correction", finding_kind_correction.run_repair),
    ]


async def run_all(role: str) -> int:
    """Run every repair once, one after the other, with a per-repair timing line; how many ran."""
    ran = 0
    for name, repair in _repairs():
        started = time.monotonic()
        try:
            await repair()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("CTEM upgrade repair %s failed in the %s: %s", name, role, format_exception_message(exc))
        else:
            ran += 1
        logger.info("CTEM upgrade repair %s ended in the %s in %.1fs", name, role, time.monotonic() - started)
    return ran


async def run_in_worker() -> int:
    """The worker's start: every repair, one after the other."""
    return await run_all("worker")


async def run_in_web(grace_seconds: float | None = None) -> int:
    """A web process's boot: the repairs only when no worker holds the background work after the grace."""
    from app.services.background_role import web_runs_background_work

    await asyncio.sleep(WEB_GRACE_SECONDS if grace_seconds is None else grace_seconds)
    if not await web_runs_background_work():
        logger.info("CTEM upgrade repairs left to the worker that holds the background work")
        return 0
    return await run_all("web process")
