# SPDX-License-Identifier: Apache-2.0
"""Give the scheduled CTEM pass slots back once per build, when its rollout completes (#4996, #5102).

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
  (#3578) stays, and the next tick resumes from it;
- gives a pass's slot back only when the build changes that pass (#5102): the
  source of the modules each pass declares (:data:`PASS_MODULES`) is hashed and
  compared with the fingerprint the last release stored, so a deploy that does
  not touch a pass keeps its cadence (the provider-billed attack surface pass
  no longer runs once per deploy). With no stored fingerprint or an unreadable
  source, the two free passes are released as before and the attack surface
  slot is kept (:data:`KEEP_WHEN_UNKNOWN`); an administrator still forces a
  pass with ``run_ctem_pass``.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
from pathlib import Path
from typing import Any

from app.services.ctem.cases import intake_pause
from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.sources import evidence_health as ctem_evidence_health
from app.services.ctem.surface import attack_surface as ctem_attack_surface

logger = logging.getLogger(__name__)

#: The build claim: one release of the slots per build.
CLAIM_KEY = "ctem:pass-release:{version}:{git_sha}"
#: How long a build claim is kept (a build older than this is long replaced).
CLAIM_SECONDS = 30 * 24 * 3600
#: The passes whose slot is given back, as ``pass_runs.PASS_NAMES`` names them.
PASSES: tuple[str, ...] = ("attack_surface", "evidence_health", "inventory_staleness")
#: How often a running pass is read again, and how long the release waits for it at most.
POLL_SECONDS = 30.0
MAX_WAIT_SECONDS = 30 * 60.0
#: The modules whose source makes each pass's logic: a build that changes one of them releases the pass (#5102).
PASS_MODULES: dict[str, tuple[str, ...]] = {
    "attack_surface": (
        "app.services.ctem.surface.attack_surface",
        "app.services.ctem.scheduling.attack_surface_pass",
        "app.services.ctem.cases.observed_hosts",
    ),
    "evidence_health": (
        "app.services.ctem.sources.evidence_health",
        "app.services.ctem.scheduling.evidence_health_pass",
        "app.services.ctem.signals.evidence_pass",
    ),
    "inventory_staleness": (
        "app.services.ctem.cases.inventory_staleness",
        "app.services.ctem.scheduling.inventory_staleness_pass",
        "app.services.ctem.assets.live_devices",
        "app.services.ctem.assets.source_looks",
        "app.services.ctem.cases.case_rescope",
        "app.services.ctem.cases.stale_signal_rescope",
    ),
}
#: The passes whose slot is kept when the change cannot be told (it spends provider query credits).
KEEP_WHEN_UNKNOWN: frozenset[str] = frozenset({"attack_surface"})
#: The fingerprint of the pass's modules at the last release of its slot.
FINGERPRINT_KEY = "ctem:pass-release:fingerprint:{name}"


def _modules() -> dict[str, Any]:
    return {
        "attack_surface": ctem_attack_surface,
        "evidence_health": ctem_evidence_health,
        "inventory_staleness": ctem_inventory_staleness,
    }


async def _purge_running() -> bool:
    """Whether a purge job runs now (its status reads ``running`` or signal intake is paused)."""
    try:
        status = await purge.read_status()
        return bool((status or {}).get("state") == "running" or await intake_pause.intake_paused())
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


def pass_fingerprint(name: str) -> str | None:
    """The sha256 of the source of the modules *name* declares; None when one cannot be read."""
    digest = hashlib.sha256()
    try:
        for module in PASS_MODULES[name]:
            spec = importlib.util.find_spec(module)
            if spec is None or not spec.origin:
                return None
            digest.update(module.encode())
            digest.update(Path(spec.origin).read_bytes())
    except Exception:
        logger.info("CTEM pass release: the source of the %s pass could not be read", name, exc_info=True)
        return None
    return digest.hexdigest()


async def _stored_fingerprint(name: str) -> str | None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        value = await client.get(FINGERPRINT_KEY.format(name=name))
    except Exception:
        logger.debug("CTEM pass release: the stored fingerprint of %s could not be read", name)
        return None
    if isinstance(value, bytes):
        value = value.decode()
    return str(value) if value else None


async def _store_fingerprint(name: str, fingerprint: str) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(FINGERPRINT_KEY.format(name=name), fingerprint)
    except Exception:
        logger.debug("CTEM pass release: the fingerprint of %s could not be stored", name)


async def _changed(name: str) -> tuple[bool, str | None]:
    """Whether this build changes *name*'s logic, and the fingerprint to store when its slot is settled.

    Unknown (no stored fingerprint, unreadable source): released, except the passes of
    :data:`KEEP_WHEN_UNKNOWN`, which keep their cadence.
    """
    current = await asyncio.to_thread(pass_fingerprint, name)
    previous = await _stored_fingerprint(name) if current else None
    if current is None or previous is None:
        return name not in KEEP_WHEN_UNKNOWN, current
    return current != previous, current


async def _running(name: str) -> bool:
    record = await pass_records.read(name)
    return bool(record and record.get("state") == pass_records.RUNNING)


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
        unchanged: list[str] = []
        for name in PASSES:
            changed, fingerprint = await _changed(name)
            if not changed:
                # #5102: the build does not touch this pass; its cadence slot is kept.
                if fingerprint:
                    await _store_fingerprint(name, fingerprint)
                unchanged.append(name)
                continue
            while await _running(name) and waited < max_wait_seconds:
                await asyncio.sleep(poll_seconds)
                waited += poll_seconds
            if await _running(name):
                logger.info("CTEM pass release: %s still runs, its slot is kept for its cadence", name)
                continue
            await modules[name].release_pass_slot()
            if fingerprint:
                await _store_fingerprint(name, fingerprint)
            released.append(name)
        logger.info(
            "CTEM pass slots released for build %s (%s): %s; kept, unchanged by the build: %s",
            version,
            git_sha,
            ", ".join(released) or "none",
            ", ".join(unchanged) or "none",
        )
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
