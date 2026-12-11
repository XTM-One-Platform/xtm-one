# SPDX-License-Identifier: Apache-2.0
"""Give the scheduled CTEM pass slots back once per build, when its rollout completes (#4996).

The attack surface, evidence health and inventory staleness passes each hold a
time-based cadence slot in Redis (``SET NX EX``): a build that changes a pass's
logic would otherwise wait for the rest of the window (24 h for the inventory
pass and its blind_spot re-scope) before that logic reaches the open cases.

:func:`schedule_ctem_pass_release` runs from ``platform_builds.record_running_build``
on the ``platform.release.deployed`` that says ``rollout_complete: true`` (the
release itself, else the follow-up of a mixed rollout, #4701). It:

- claims the build once (``SET NX`` on ``ctem:pass-release:<version>:<git_sha>``),
  so a second boot or refresh of the same build releases nothing more;
- does nothing while a purge runs (its resync runs the passes itself);
- waits for a pass that is running to end before giving its slot back, so two
  builds serving at once never start a duplicate pass (the next tick's
  ``SET NX`` on the slot still serialises the run);
- only deletes the slot: the inventory cursor a run cut by its deadline kept
  (#3578) stays, and the next tick resumes from it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The build claim: one release of the slots per build.
CLAIM_KEY = "ctem:pass-release:{version}:{git_sha}"
#: How long a build claim is kept (a build older than this is long replaced).
CLAIM_SECONDS = 30 * 24 * 3600
#: The passes whose slot is given back, as ``ctem_pass_runs.PASS_NAMES`` names them.
PASSES: tuple[str, ...] = ("attack_surface", "evidence_health", "inventory_staleness")
#: How often a running pass is read again, and how long the release waits for it at most.
POLL_SECONDS = 30.0
MAX_WAIT_SECONDS = 30 * 60.0


def _modules() -> dict[str, Any]:
    from app.services import ctem_attack_surface, ctem_evidence_health, ctem_inventory_staleness

    return {
        "attack_surface": ctem_attack_surface,
        "evidence_health": ctem_evidence_health,
        "inventory_staleness": ctem_inventory_staleness,
    }


async def _purge_running() -> bool:
    """Whether a purge job runs now (its status reads ``running`` or signal intake is paused)."""
    from app.services import ctem_signal_purge as purge

    try:
        status = await purge.read_status()
        return bool((status or {}).get("state") == "running" or await purge.intake_paused())
    except Exception:  # unreadable: release nothing rather than race a purge
        logger.info("CTEM pass release: the purge state could not be read", exc_info=True)
        return True


async def _claim_build(version: str, git_sha: str) -> bool:
    """Take the build's claim; False when already taken or Redis is unavailable (no slot to give back)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        key = CLAIM_KEY.format(version=version, git_sha=git_sha)
        return bool(await client.set(key, "1", nx=True, ex=CLAIM_SECONDS))
    except Exception:
        logger.debug("CTEM pass release: build claim not taken, Redis unavailable")
        return False


async def _running(name: str) -> bool:
    from app.services import ctem_pass_runs

    record = await ctem_pass_runs.read(name)
    return bool(record and record.get("state") == ctem_pass_runs.RUNNING)


async def release_pass_slots_for_build(
    release: dict[str, Any], *, poll_seconds: float = POLL_SECONDS, max_wait_seconds: float = MAX_WAIT_SECONDS
) -> list[str]:
    """Give the CTEM pass slots back once for the build of *release*; the passes released. Never raises."""
    try:
        if not release.get("rollout_complete"):
            return []
        version = str(release.get("version") or "")
        git_sha = str(release.get("git_sha") or "")
        if not version:
            return []
        if await _purge_running():
            logger.info("CTEM pass release skipped for %s: a purge runs (its resync runs the passes)", version)
            return []
        if not await _claim_build(version, git_sha):
            return []
        modules = _modules()
        released: list[str] = []
        waited = 0.0
        for name in PASSES:
            while await _running(name) and waited < max_wait_seconds:
                await asyncio.sleep(poll_seconds)
                waited += poll_seconds
            if await _running(name):
                logger.info("CTEM pass release: %s still runs, its slot is kept for its cadence", name)
                continue
            await modules[name].release_pass_slot()
            released.append(name)
        logger.info("CTEM pass slots released for build %s (%s): %s", version, git_sha, ", ".join(released))
        return released
    except Exception:
        logger.warning("CTEM pass release failed", exc_info=True)
        return []


_tasks: set[asyncio.Task[list[str]]] = set()


def schedule_ctem_pass_release(release: dict[str, Any]) -> None:
    """Run :func:`release_pass_slots_for_build` in the background (a startup step must not wait on a pass)."""
    if not release.get("rollout_complete"):
        return
    coro = release_pass_slots_for_build(dict(release))
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:  # no loop: nothing to schedule on
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
