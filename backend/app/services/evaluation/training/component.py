# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The trainer each runner installs: expected version, reports, installs, updates.

The platform states one expected release (``trainer_image``, the version, an
optional digest) and a minimum. A runner reports what it has (the ``inspect``
action, and after every install) into ``training_components``; the platform
sends it ``install`` when it is behind, on a click or, with auto-update on,
from the scheduler between jobs. The runner refuses an install while a job
runs and keeps the replaced version for ``rollback``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import settings
from app.models.runner import Runner
from app.models.training import TrainingComponent
from app.services.runners import (authorize_command, is_runner_online,
                                  runner_version_below)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

TRAINING_KIND = "training"
#: An install still unreported after this long is taken as lost: another may go.
INSTALL_LEASE = timedelta(minutes=30)
#: After a failed install, the scheduler waits this long before trying the same version.
FAILED_INSTALL_BACKOFF = timedelta(hours=6)


@dataclass(frozen=True)
class TrainerRelease:
    image: str
    version: str
    digest: str | None
    min_version: str

    def as_dict(self) -> dict[str, Any]:
        return {"image": self.image, "version": self.version, "digest": self.digest, "min_version": self.min_version}


def expected_release() -> TrainerRelease:
    # An empty TRAINER_VERSION (a deployment forwarding the unset variable)
    # falls through to the release's trainer, never erases it.
    version = (
        (settings.trainer_version or "").strip()
        or (settings.trainer_release_version or "").strip()
        or (settings.app_version or "").strip()
    )
    return TrainerRelease(
        image=settings.trainer_image.strip(),
        version=version,
        digest=(settings.trainer_image_digest or "").strip() or None,
        min_version=(settings.trainer_min_version or "").strip() or version,
    )


def component_state(component: TrainingComponent | None, release: TrainerRelease | None = None) -> str:
    """``unknown``, ``no_docker``, ``not_installed``, ``installing``, ``failed``,
    ``update_available``, ``below_minimum`` or ``up_to_date``."""
    release = release or expected_release()
    if component is None or component.reported_at is None:
        return "unknown"
    if component.installing_version:
        return "installing"
    if not component.docker_version:
        return "no_docker"
    if not component.installed_version:
        return "failed" if component.last_install_error else "not_installed"
    if component.installed_version == release.version:
        return "up_to_date"
    if runner_version_below(component.installed_version, release.min_version):
        return "below_minimum"
    return "update_available"


def can_start_jobs(component: TrainingComponent | None) -> str | None:
    """Why a job cannot start on this component, or ``None``."""
    state = component_state(component)
    if state in ("up_to_date", "update_available"):
        return None
    return {
        "unknown": "This runner has not reported its trainer yet: check it from the Training page.",
        "no_docker": "Docker is not available on this runner.",
        "not_installed": "The trainer is not installed on this runner: install it first.",
        "failed": "The last trainer install failed on this runner: see its error, then install again.",
        "installing": "The trainer is being installed on this runner: start the job once it is ready.",
        "below_minimum": "The trainer on this runner is below the minimum version: update it first.",
    }[state]


def serialize_component(component: TrainingComponent | None, runner: Runner) -> dict[str, Any]:
    release = expected_release()
    return {
        "runner_id": str(runner.id),
        "runner_name": runner.name,
        "runner_online": is_runner_online(runner),
        "runner_platform": runner.platform,
        "state": component_state(component, release),
        "expected": release.as_dict(),
        "docker_version": component.docker_version if component else None,
        "gpus": (component.gpus if component else None) or [],
        "installed_version": component.installed_version if component else None,
        "installed_digests": (component.installed_digests if component else None) or [],
        "previous_version": component.previous_version if component else None,
        "installing_version": component.installing_version if component else None,
        "last_install_error": component.last_install_error if component else None,
        "running_job_id": str(component.running_job_id) if component and component.running_job_id else None,
        "auto_update": component.auto_update if component else True,
        "reported_at": component.reported_at.isoformat() if component and component.reported_at else None,
    }


async def _component(db: AsyncSession, runner_id: uuid.UUID, *, lock: bool = False) -> TrainingComponent | None:
    query = select(TrainingComponent).where(TrainingComponent.runner_id == runner_id)
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def get_or_create_component(db: AsyncSession, runner_id: uuid.UUID) -> TrainingComponent:
    component = await _component(db, runner_id, lock=True)
    if component is None:
        component = TrainingComponent(runner_id=runner_id)
        db.add(component)
        await db.flush()
    return component


def _text(value: Any, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


async def record_report(db: AsyncSession, runner: Runner, report: dict[str, Any]) -> TrainingComponent:
    """Store what the runner's ``inspect`` found (``training/component``)."""
    component = await get_or_create_component(db, runner.id)
    installed = report.get("installed") if isinstance(report.get("installed"), dict) else None
    previous = report.get("previous") if isinstance(report.get("previous"), dict) else None
    running = report.get("running_job") if isinstance(report.get("running_job"), dict) else None
    component.docker_version = _text(report.get("docker_version"), 64)
    component.gpus = [g for g in report.get("gpus") or [] if isinstance(g, dict)][:64]
    component.installed_version = _text(installed.get("version"), 128) if installed else None
    component.installed_image_id = _text(installed.get("image_id"), 100) if installed else None
    component.installed_digests = (
        [d for d in installed.get("repo_digests") or [] if isinstance(d, str)][:16] if installed else None
    )
    component.previous_version = _text(previous.get("version"), 128) if previous else None
    component.installing_version = _text(report.get("installing"), 128)
    component.last_install_error = _text(report.get("last_install_error"), 4000)
    job_id = running.get("job_id") if running else None
    try:
        component.running_job_id = uuid.UUID(job_id) if isinstance(job_id, str) else None
    except ValueError:
        component.running_job_id = None
    component.reported_at = datetime.now(UTC)
    return component


async def dispatch(runner: Runner, payload: dict[str, Any], user_id: Any | None) -> str:
    """Send one ``training`` command; the command id. Raises ``PermissionError``
    when the runner refuses the capability, ``RuntimeError`` when it cannot take it."""
    from app.services import runner_transport

    refusal = authorize_command(runner, TRAINING_KIND, payload)
    if refusal:
        raise PermissionError(refusal)
    command_id, status = await runner_transport.dispatch_command(
        runner_id=runner.id, kind=TRAINING_KIND, payload=payload, user_id=user_id
    )
    if status == "revoked":
        raise RuntimeError("This runner has been revoked.")
    if status == "busy":
        raise RuntimeError("This runner has too many commands in flight; try again in a moment.")
    return command_id


async def request_inspect(runner: Runner, user_id: Any | None) -> str:
    return await dispatch(runner, {"action": "inspect"}, user_id)


async def request_install(db: AsyncSession, runner: Runner, user_id: Any | None) -> str:
    """Send the expected release to the runner; marks the install as requested."""
    release = expected_release()
    if not release.image or not release.version:
        raise RuntimeError("No trainer release is configured (TRAINER_IMAGE / TRAINER_VERSION).")
    component = await get_or_create_component(db, runner.id)
    if component.running_job_id is not None:
        raise RuntimeError("A training job is running on this runner; the update waits for it to end.")
    payload = {"action": "install", "image": release.image, "version": release.version}
    if release.digest:
        payload["digest"] = release.digest
    command_id = await dispatch(runner, payload, user_id)
    component.installing_version = release.version
    component.last_install_requested_at = datetime.now(UTC)
    return command_id


async def request_rollback(db: AsyncSession, runner: Runner, user_id: Any | None) -> str:
    """Swap the previous trainer back. Auto-update is turned off for the runner:
    the next sweep would otherwise reinstall the version just rolled back from.
    The caller commits."""
    command_id = await dispatch(runner, {"action": "rollback"}, user_id)
    component = await get_or_create_component(db, runner.id)
    component.auto_update = False
    return command_id


def _due_for_auto_update(component: TrainingComponent, release: TrainerRelease, now: datetime) -> bool:
    if not component.auto_update or component.running_job_id is not None:
        return False
    if not component.docker_version or component.installed_version == release.version:
        return False
    requested = component.last_install_requested_at
    if component.installing_version and requested and now - requested < INSTALL_LEASE:
        return False
    return not (component.last_install_error and requested and now - requested < FAILED_INSTALL_BACKOFF)


async def auto_update_sweep(now: datetime | None = None) -> int:
    """Install the expected trainer on every online runner that is behind and idle."""
    from app.core.database import async_session

    if not settings.trainer_auto_update:
        return 0
    release = expected_release()
    if not release.image or not release.version:
        return 0
    now = now or datetime.now(UTC)
    sent = 0
    async with async_session() as db:
        rows = (
            await db.execute(select(TrainingComponent, Runner).join(Runner, Runner.id == TrainingComponent.runner_id))
        ).all()
        for component, runner in rows:
            if not is_runner_online(runner, now) or not _due_for_auto_update(component, release, now):
                continue
            try:
                await request_install(db, runner, None)
                sent += 1
            except (PermissionError, RuntimeError) as exc:
                logger.info("Trainer auto-update skipped on runner %s: %s", runner.id, exc)
        await db.commit()
    return sent
