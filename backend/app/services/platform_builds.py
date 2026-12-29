# SPDX-License-Identifier: Apache-2.0

"""The builds this platform has run, and which one was deployed when.

``record_running_build`` writes the running build (the version the About dialog
shows and the commit it was built from) at startup, ``refresh_running_build_if_due``
keeps its ``last_seen_at`` current from every web worker's scheduler loop and
``keep_running_build_seen`` from the SAQ worker (#4664). Nothing is ever
backfilled: the history starts at the first boot of a release that records it,
and every reader says so (``history_note``).

A build is the deployed one from its ``first_seen_at`` until the next build's
(``release_windows``). A rollback to an older build is not a new row - the
``(version, git_sha)`` pair already has one - so the windows follow the first
time each build was seen; ``last_seen_at`` tells a build still running from one
that was replaced.

A rollout is read off the same rows (``rollout``): the newest recorded build
booted, and the process answering is an older one - the rollout is in
progress, unless the answering build's commit contains the newest one's
(``read_rollout``: then the newest is an ancestor that booted first,
``superseded``) -, or the previous build was still seen after the newest one's first
boot and recently - it may still be draining, or, still seen
:data:`RELEASE_SETTLE_LIMIT` or more after that boot, ``mixed`` (mixed-version
serving, #4843) -, else the rollout is complete. An older build still answering
that long after the newest one's first boot reads ``mixed`` too (#4986).
Nothing is known of a deploy before its first pod boots and records itself.

A build's rollout complete raises the platform event ``platform.release.deployed``
(:func:`_claim_release`): a conditional update picks one web process, so the
pods of one rollout raise it once, and its event id is stable per build, so a
race between two publishers still starts one run per subscriber. A build
released past :data:`RELEASE_SETTLE_LIMIT` beside older builds still seen
(``rollout_complete: false``) raises one follow-up once none is seen any more
(``rollout_completed_at``, ``follow_up: true``, #4701), under its own stable id.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import case, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.utils import format_exception_message
from app.models.platform_build import PlatformBuild

logger = logging.getLogger(__name__)

#: How often the scheduler tick refreshes ``last_seen_at`` of the running build. Short, so a build whose pods
#: still serve stays seen within a tick or two and the rollout reads ``draining``, not ``complete``, until its
#: last pod is gone (#2064: complete was read four minutes before the old build stopped answering). One row
#: upserted per process at this pace is cheap.
TOUCH_INTERVAL_SECONDS = 45

#: The bucket a time before the first recorded build falls in.
BEFORE_HISTORY_BUCKET = "before_release_history"

#: How many builds a reader takes (newest first), so a ``CASE`` over them stays small.
MAX_BUILDS = 200

_last_touch: float = 0.0


def running_build() -> tuple[str, str]:
    """``(version, git_sha)`` of this process: the About dialog's version and its commit."""
    return (settings.app_version or "0.0.0-dev")[:100], (settings.git_sha or "")[:64]


#: The short commit a development version names (``1.261104.0-dev.f3d4da9``).
_DEV_VERSION_SHA_RE = re.compile(r"-dev\.([0-9a-f]{7,40})$")


def version_git_sha(version: str) -> str:
    """The commit a ``-dev.<sha>`` *version* names, lower case; empty when it names none. Pure."""
    match = _DEV_VERSION_SHA_RE.search((version or "").strip().lower())
    return match.group(1) if match else ""


async def recorded_git_sha(version: str) -> str:
    """The commit ``platform_builds`` holds for *version*, written by a process that had one; empty when none."""
    from app.core.database import async_session

    async with async_session() as db:
        sha = await db.scalar(
            select(PlatformBuild.git_sha)
            .where(PlatformBuild.version == version, PlatformBuild.git_sha != "")
            .order_by(PlatformBuild.first_seen_at.desc())
            .limit(1)
        )
    return str(sha or "")


async def resolve_build_sha(version: str, git_sha: str | None) -> str:
    """The commit of the build *version*, lower case; empty when nothing names it.

    *git_sha* when given (the process's ``GIT_SHA`` or the release event's);
    else the commit recorded for the same version by another process of the
    build (a pod started without ``GIT_SHA`` answers ``running.git_sha: null``
    while the row its sibling recorded carries it); else the short commit a
    ``-dev.<sha>`` version names. Never raises.
    """
    if git_sha:
        return git_sha.strip().lower()
    recorded = ""
    if version:
        try:
            recorded = await recorded_git_sha(version)
        except Exception as exc:
            logger.info("The commit of build %s not read: %s", version, format_exception_message(exc))
    return (recorded or version_git_sha(version)).strip().lower()


#: The platform event the first boot of a build raises.
RELEASE_DEPLOYED_EVENT = "platform.release.deployed"


def _build_commit(version: str, git_sha: str) -> str:
    """The commit a build names, lower case: its ``git_sha``, else the one its ``-dev.<sha>`` version names. Pure."""
    return (git_sha or version_git_sha(version)).strip().lower()


def _same_commit(commit: str, other: str) -> bool:
    """Whether two commits, full or short (7 characters at least), are one. Pure."""
    if len(commit) < 7 or len(other) < 7:
        return False
    return commit.startswith(other) or other.startswith(commit)


def _base_version(version: str) -> str:
    """*version* without its ``-dev.<sha>`` suffix: ``1.2.3-dev.abc1234`` and ``1.2.3`` read ``1.2.3``. Pure."""
    return _DEV_VERSION_SHA_RE.sub("", (version or "").strip().lower())


def _same_build(version: str, git_sha: str, other_version: str, other_git_sha: str) -> bool:
    """Whether two builds are one, as :func:`is_build` reads it. Pure.

    A side without its commit matches on the version alone (#10718). One commit
    is one build whatever the form of its version string (#4253): ``1.2.3``
    with ``git_sha=abc1234...`` and ``1.2.3-dev.abc1234`` are the same build,
    the commit read from ``git_sha`` or from the ``-dev.<sha>`` suffix; two
    known commits that differ are never one build.
    """
    if _base_version(version) != _base_version(other_version):
        return False
    commit, other_commit = _build_commit(version, git_sha), _build_commit(other_version, other_git_sha)
    if commit and other_commit:
        return _same_commit(commit, other_commit)
    return version == other_version


#: How many of the newest builds the release claim reads: the running one, the rows of its sibling processes
#: without a commit and the builds whose pods may still be draining.
_CLAIM_ROWS = 20

#: How long the running build may wait for older builds to stop being seen before it is released anyway (#3970).
#: A build that is the newest one and has served for this long is the deployed build even while a lingering older
#: process (a stuck pod, a worker on the old image) keeps refreshing its row: the release names those builds
#: (``still_seen_builds``) instead of staying silent until the next build.
RELEASE_SETTLE_LIMIT = timedelta(minutes=10)

#: How many skipped builds a release event lists in ``covered_builds``.
_COVERED_MAX = 20


def _build_of(row: PlatformBuild) -> dict[str, object]:
    """One recorded build as a release event lists it. Pure."""
    return {
        "version": row.version,
        "git_sha": row.git_sha or None,
        "first_seen_at": _utc(row.first_seen_at).isoformat(),
        "last_seen_at": _utc(row.last_seen_at).isoformat(),
    }


def _merged_builds(rows: list[PlatformBuild]) -> list[dict[str, object]]:
    """*rows* oldest first, the rows of one build (:func:`_same_build`) merged: first and last sighting. Pure."""
    builds: list[dict[str, object]] = []
    kept: list[PlatformBuild] = []
    for row in sorted(rows, key=lambda r: _utc(r.first_seen_at)):
        index = next(
            (i for i, seen in enumerate(kept) if _same_build(seen.version, seen.git_sha, row.version, row.git_sha)),
            None,
        )
        if index is None:
            kept.append(row)
            builds.append(_build_of(row))
            continue
        entry = builds[index]
        if not entry["git_sha"] and row.git_sha:
            entry["git_sha"] = row.git_sha
        entry["last_seen_at"] = max(str(entry["last_seen_at"]), _utc(row.last_seen_at).isoformat())
    return builds


async def _recorded_before(db: AsyncSession, rows: list[PlatformBuild], before: datetime) -> bool:
    """Whether every build of *rows* was already recorded before *before* (another row of the same build, or of
    the same commit under another version string, first seen earlier): an older build that re-recorded itself
    after the running one booted (a row without its commit, a reboot), never a newer one (#3970). Read with
    :func:`_same_build` over the newest :data:`MAX_BUILDS` earlier rows, so the same commit under a version string
    of another form (``1.2.3`` and ``1.2.3-dev.abc1234``) is the same build (#4253)."""
    earlier = (
        (
            await db.execute(
                select(PlatformBuild)
                .where(PlatformBuild.first_seen_at < before)
                .order_by(PlatformBuild.first_seen_at.desc())
                .limit(MAX_BUILDS)
            )
        )
        .scalars()
        .all()
    )
    return all(
        any(
            _same_build(row.version, row.git_sha, old.version, old.git_sha)
            or (row.git_sha and row.git_sha == old.git_sha)
            for old in earlier
        )
        for row in rows
    )


async def _claim_release(db: AsyncSession, *, now: datetime) -> dict[str, object] | None:
    """Stamp ``released_at`` on the running build once its rollout is complete; the event payload, else ``None``.

    The release is the build's, not its first boot's (#2214): a build first seen
    minutes before a newer one booted was never the deployed build, and its
    event started retests of a build nobody served. So the event waits until the
    running build is the newest recorded one, was first seen at least
    :data:`DRAIN_GRACE` ago, and no other build was seen within it (the
    previous build's pods are gone: the rollout reads ``complete``). The
    conditional update picks one process.

    The newest build is ranked by each build's FIRST sighting, not by row (#3970):
    a row recorded after the running build's first boot by a build already
    recorded before it (a sibling process without its commit, the same commit
    under another version string, a reboot) is an older build and never blocks
    the claim. A build first recorded after it is ranked by commit order where
    it can be read (#5006, :func:`_newer_builds`): one whose commit the running
    build carries is older (a late pod or worker on the previous image) and
    only counts as still seen; first sighting decides alone when the order is
    unknown. Symmetrically, a build still seen whose commit carries the
    running one is newer and holds the claim (:func:`_superseding_builds`).
    A held claim is logged once per build, rule and rows
    (:func:`_note_held`). And the drain wait is bounded: once the running build has been
    the newest for :data:`RELEASE_SETTLE_LIMIT`, older builds still seen no
    longer hold it back; it is released and they are named in
    ``still_seen_builds`` (and logged), mixed-version serving being a deploy
    signal, not a reason to stay silent.

    The build before it is the last one released; the builds first seen between
    the two and never released are listed in ``covered_builds``, so a consumer
    never infers the builds the range skipped.
    """
    version, git_sha = running_build()
    rows = (
        (await db.execute(select(PlatformBuild).order_by(PlatformBuild.first_seen_at.desc()).limit(_CLAIM_ROWS)))
        .scalars()
        .all()
    )
    own = [row for row in rows if _same_build(row.version, row.git_sha, version, git_sha)]
    if not own or any(row.rollout_completed_at is not None for row in own):
        return None
    released = next((row for row in own if row.released_at is not None), None)
    first_seen = min(_utc(row.first_seen_at) for row in own)
    others = [row for row in rows if not _same_build(row.version, row.git_sha, version, git_sha)]
    later = [row for row in others if _utc(row.first_seen_at) > first_seen]
    if later and not await _recorded_before(db, later, first_seen):
        newer = await _newer_builds(db, own, later, first_seen)
        if newer:
            _note_held(version, git_sha, "a build first recorded after it, not known to be older", newer)
            return None
    if now - first_seen < DRAIN_GRACE:
        return None
    still_seen = [row for row in others if now - _utc(row.last_seen_at) < DRAIN_GRACE]
    superseding = await _superseding_builds(db, own, still_seen)
    if superseding:
        _note_held(version, git_sha, "a build still seen carries it, so it is older", superseding)
        return None
    if released is not None:
        # #4701: released beside older builds still answering; the follow-up waits until none is seen.
        if still_seen:
            return None
        target = released
        claim = update(PlatformBuild).where(
            PlatformBuild.id == target.id,
            PlatformBuild.released_at.is_not(None),
            PlatformBuild.rollout_completed_at.is_(None),
        )
        claim = claim.values(rollout_completed_at=now)
    else:
        if still_seen and now - first_seen < RELEASE_SETTLE_LIMIT:
            _note_held(version, git_sha, "older builds still seen within the settle limit", still_seen)
            return None
        target = next((row for row in own if row.git_sha), own[0])
        claim = update(PlatformBuild).where(PlatformBuild.id == target.id, PlatformBuild.released_at.is_(None))
        claim = claim.values(released_at=now, rollout_completed_at=None if still_seen else now)
    claimed = (await db.execute(claim.returning(PlatformBuild.id))).one_or_none()
    if claimed is None:
        return None
    previous = (
        await db.execute(
            select(PlatformBuild.version, PlatformBuild.git_sha, PlatformBuild.first_seen_at)
            .where(PlatformBuild.released_at.is_not(None), PlatformBuild.id.not_in([row.id for row in own]))
            .order_by(PlatformBuild.released_at.desc())
            .limit(1)
        )
    ).one_or_none()
    skipped = select(PlatformBuild).where(PlatformBuild.released_at.is_(None), PlatformBuild.first_seen_at < first_seen)
    if previous is not None:
        skipped = skipped.where(PlatformBuild.first_seen_at > previous.first_seen_at)
    skipped_rows = [
        row
        for row in (await db.execute(skipped.order_by(PlatformBuild.first_seen_at.asc()).limit(4 * _COVERED_MAX)))
        .scalars()
        .all()
        # A row an older build recorded again (no commit, a reboot) is not a build the range skipped.
        if not await _recorded_before(db, [row], _utc(row.first_seen_at))
    ]
    still_seen_builds = _merged_builds(still_seen)
    if still_seen_builds:
        logger.warning(
            "Build %s released after %s as the newest one while older builds are still seen: %s",
            release_label(target.version, target.git_sha),
            now - first_seen,
            ", ".join(release_label(str(b["version"]), str(b["git_sha"] or "")) for b in still_seen_builds),
        )
    return release_deployed_data(
        version=target.version,
        git_sha=target.git_sha,
        first_seen_at=first_seen,
        previous_version=previous.version if previous else None,
        previous_git_sha=previous.git_sha if previous else None,
        covered_builds=_merged_builds(skipped_rows)[:_COVERED_MAX],
        still_seen_builds=still_seen_builds,
        rollout_complete=not still_seen_builds,
        follow_up=released is not None,
    )


#: ``(commit, build commit)`` -> whether the build commit contains the commit, per process: an ancestry never
#: changes (#5006).
_carried: dict[tuple[str, str], bool] = {}
#: ``(commit, build commit)`` -> when the order was last tried and could not be read, so it is asked again at most
#: every :data:`_UNREAD_RETRY_SECONDS`, never on every 45 s refresh.
_unread: dict[tuple[str, str], float] = {}
_UNREAD_RETRY_SECONDS = 600
_ORDER_CACHE_MAX = 500
#: ``(build, rule, rows)`` whose held claim was logged (#5006): one line per build and reason, not one per refresh.
_held_noted: set[tuple[str, str, str]] = set()
_HELD_NOTED_MAX = 200


async def _commit_carried(db: AsyncSession, user_ids: Sequence[object], commit: str, build_commit: str) -> bool | None:
    """Whether *build_commit* contains *commit* (it is that commit or a descendant), read with the first of
    *user_ids* holding a credential through the commit containment readers on the repositories the platform's
    builds come from; ``None`` when nothing could read it. Never raises."""
    from app.integrations.reference_state import commit_containment_readers
    from app.services.work_item_blocked_refs import observed_deployment_repositories, reference_token

    try:
        for repo in sorted(observed_deployment_repositories()):
            for provider, reader in commit_containment_readers().items():
                for user_id in user_ids:
                    token = await reference_token(db, provider, user_id)
                    if not token:
                        continue
                    answer = await reader(repo, commit, build_commit, token)
                    if answer is not None:
                        return answer
                    break
    except Exception as exc:
        logger.info("Whether %s carries %s not read: %s", build_commit[:7], commit[:7], format_exception_message(exc))
    return None


async def _carried_by_running(db: AsyncSession, running_commit: str, other_commit: str) -> bool | None:
    """Whether the commit *running_commit* contains *other_commit* (it is that commit or a descendant), read with an
    administrator's credential (the release claim acts for no user); cached per process. ``None`` when either
    commit is unknown or unread."""
    if len(running_commit) < 7 or len(other_commit) < 7:
        return None
    key = (other_commit, running_commit)
    if key in _carried:
        return _carried[key]
    tried = _unread.get(key)
    if tried is not None and time.monotonic() - tried < _UNREAD_RETRY_SECONDS:
        return None
    from app.models.user import User

    admins = list(
        (
            await db.execute(
                select(User.id).where(User.role == "admin", User.is_active.is_(True)).order_by(User.created_at).limit(5)
            )
        )
        .scalars()
        .all()
    )
    answer = await _commit_carried(db, admins, other_commit, running_commit) if admins else None
    if answer is None:
        if len(_unread) >= _ORDER_CACHE_MAX:
            _unread.clear()
        _unread[key] = time.monotonic()
        return None
    if len(_carried) >= _ORDER_CACHE_MAX:
        _carried.clear()
    _carried[key] = answer
    return answer


async def _newer_builds(
    db: AsyncSession, own: list[PlatformBuild], later: list[PlatformBuild], first_seen: datetime
) -> list[PlatformBuild]:
    """The rows of *later* (first seen after the running build's first boot) that may be a newer build (#5006).

    A row of a build recorded before *first_seen* is older (#3970). A row whose
    commit the running build carries is older too, whatever its first sighting:
    a late pod or worker on the previous image recorded it after the new build
    booted. Only a row whose order is unknown or newer is kept, so first
    sighting decides alone when the commit order cannot be read.
    """
    running_commit = next((commit for commit in (_build_commit(row.version, row.git_sha) for row in own) if commit), "")
    newer: list[PlatformBuild] = []
    for row in later:
        if await _recorded_before(db, [row], first_seen):
            continue
        if await _carried_by_running(db, running_commit, _build_commit(row.version, row.git_sha)) is True:
            continue
        newer.append(row)
    return newer


async def _superseding_builds(
    db: AsyncSession, own: list[PlatformBuild], still_seen: list[PlatformBuild]
) -> list[PlatformBuild]:
    """The rows of *still_seen* whose commit contains the running build's (#5006): a newer build first seen
    before it (an older pod re-recording late puts the older build after the newer one by first sighting), so the
    running build is the older one and is never released. Unknown order keeps nothing."""
    running_commit = next((commit for commit in (_build_commit(row.version, row.git_sha) for row in own) if commit), "")
    superseding: list[PlatformBuild] = []
    for row in still_seen:
        other_commit = _build_commit(row.version, row.git_sha)
        if not other_commit or _same_commit(other_commit, running_commit):
            continue
        if await _carried_by_running(db, other_commit, running_commit) is True:
            superseding.append(row)
    return superseding


def _note_held(version: str, git_sha: str, rule: str, rows: list[PlatformBuild]) -> None:
    """Log once per build, *rule* and *rows* why the release claim of the running build is held (#5006), so a
    newest build that never raises its event can be diagnosed from the log."""
    names = ", ".join(sorted({release_label(row.version, row.git_sha) for row in rows}))
    key = (release_label(version, git_sha), rule, names)
    if key in _held_noted:
        return
    if len(_held_noted) >= _HELD_NOTED_MAX:
        _held_noted.clear()
    _held_noted.add(key)
    logger.info("Release of build %s held: %s: %s", key[0], rule, names)


async def _upsert_running_build(db: AsyncSession, *, now: datetime, claim: bool = True) -> dict[str, object] | None:
    """Upsert the running build; the ``platform.release.deployed`` payload when this call released it
    (:func:`_claim_release`). ``claim=False`` (the SAQ worker, #4664) only keeps the build seen: the release is
    claimed and published by a web process."""
    version, git_sha = running_build()
    statement = (
        pg_insert(PlatformBuild)
        .values(version=version, git_sha=git_sha, first_seen_at=now, last_seen_at=now)
        .on_conflict_do_update(
            constraint="uq_platform_builds_version_sha",
            set_={"last_seen_at": now},
        )
    )
    await db.execute(statement)
    deployed = await _claim_release(db, now=now) if claim else None
    await db.commit()
    return deployed


def release_deployed_data(
    *,
    version: str,
    git_sha: str,
    first_seen_at: datetime,
    previous_version: str | None,
    previous_git_sha: str | None,
    covered_builds: list[dict[str, object]] | None = None,
    still_seen_builds: list[dict[str, object]] | None = None,
    rollout_complete: bool = True,
    follow_up: bool = False,
) -> dict:
    """The payload of ``platform.release.deployed``.

    A build belongs to no one and its version is shown to every user (the About
    dialog): the event is platform-wide (``platform_events.PLATFORM_WIDE_EVENTS``),
    heard by every subscriber whatever its scope, and touches no workspace.

    Three "previous" builds are read off one history, each with its own meaning
    (#5006):

    - ``previous_version`` / ``previous_git_sha``: the last build RELEASED
      before this one (by ``released_at``), the start of the range this event
      covers;
    - ``covered_builds``: the builds first seen between the previous release and
      this build and never released themselves (oldest first: version, git_sha,
      first and last sighting), so a consumer of the range never infers them;
    - ``Rollout.payload()['previous_release']`` (the overview and the release
      history, not this event): the build first SEEN just before the newest one,
      released or not.

    A range check ("did this release carry my change?") reads
    ``previous_version`` plus ``covered_builds``, never ``previous_release``.
    ``still_seen_builds``: the older builds still seen when this one was
    released past :data:`RELEASE_SETTLE_LIMIT` (mixed-version serving).
    ``rollout_complete``: ``False`` exactly when ``still_seen_builds`` is not
    empty (#4664): an older build still answers, so a subscriber that retests
    the release can filter on ``rollout_complete: true`` or wait.
    ``follow_up``: ``True`` on the second event of a build released with
    ``rollout_complete: false``, raised once no older build is seen any more
    (#4701, ``rollout_complete`` then true): a ``rollout_complete: true``
    filter matches exactly one event per build.
    """
    return {
        "version": version,
        "git_sha": git_sha or None,
        "previous_version": previous_version,
        "previous_git_sha": previous_git_sha or None,
        "covered_builds": list(covered_builds or []),
        "still_seen_builds": list(still_seen_builds or []),
        "rollout_complete": bool(rollout_complete),
        "follow_up": bool(follow_up),
        "first_seen_at": first_seen_at.isoformat(),
        "release": release_label(version, git_sha),
        "object_type": "platform_release",
        "object_id": release_label(version, git_sha),
        "participant_agent_ids": [],
    }


def release_event_id(version: str, git_sha: str) -> str:
    """The stable event id of one build's ``platform.release.deployed`` (one run per subscriber).

    A digest of the build, 40 characters: a watch keeps at most 64 of an event id.
    """
    digest = hashlib.sha256(f"{version}\n{git_sha}".encode()).hexdigest()[:32]
    return f"release-{digest}"


def release_complete_event_id(version: str, git_sha: str) -> str:
    """The stable event id of the follow-up ``platform.release.deployed`` of a build released beside older builds
    (#4701): 49 characters, distinct from :func:`release_event_id`, so each subscriber runs at most once more."""
    return f"{release_event_id(version, git_sha)}-complete"


async def record_running_build(db: AsyncSession, *, claim: bool = True) -> None:
    """Record the build this process booted with; never raises (a startup step).

    Called at boot and on every refresh (:func:`touch_running_build_if_due`): the
    call that finds the build's rollout complete publishes
    ``platform.release.deployed`` after the commit, once per build.
    ``claim=False`` keeps the build seen and never releases (:func:`keep_running_build_seen`).
    """
    try:
        deployed = await _upsert_running_build(db, now=datetime.now(UTC), claim=claim)
    except Exception as exc:
        await db.rollback()
        logger.warning("Could not record the running build in platform_builds: %s", format_exception_message(exc))
        return
    if deployed is None:
        return
    from app.services.ctem.scheduling.pass_release import schedule_ctem_pass_release
    from app.services.platform_events import publish

    if deployed.get("follow_up"):
        # #4701: the release already ran its steps; the follow-up only tells subscribers the rollout completed.
        await publish(
            RELEASE_DEPLOYED_EVENT,
            deployed,
            event_id=release_complete_event_id(str(deployed["version"]), str(deployed["git_sha"] or "")),
        )
        # #4996: a mixed rollout gives the CTEM pass slots back once it completes, never before.
        schedule_ctem_pass_release(deployed)
        return
    await publish(
        RELEASE_DEPLOYED_EVENT,
        deployed,
        event_id=release_event_id(deployed["version"], deployed["git_sha"] or ""),
    )
    # The work items blocked on the deployment of a change this build carries.
    from app.services.work_item_blocked_refs import schedule_release_check

    schedule_release_check(deployed)
    # The owners of agents whose allowlist leaves out a built-in tool this build adds (#12192).
    from app.services.builtin_tool_release_notice import schedule_release_notice

    schedule_release_notice(deployed)
    # The decision cards parked before readable asks, rewritten for their reader once (#776).
    from app.services.work_item_ask_backfill import schedule_readable_ask_backfill

    schedule_readable_ask_backfill(deployed)
    # #4996: the scheduled CTEM passes run once at the next tick with this build's logic (complete rollouts only).
    schedule_ctem_pass_release(deployed)


async def refresh_running_build_if_due(*, claim: bool = True) -> bool:
    """Refresh ``last_seen_at`` of the running build, at most every ``TOUCH_INTERVAL_SECONDS``; whether it ran.

    Every process calls it on its own cadence (the scheduler loop of each
    web worker, once per minute whether or not it runs the tick, #4253; the SAQ
    worker's own loop, :func:`keep_running_build_seen`, #4664): a process that
    rarely runs the tick, or never does, still refreshes its build, so a build whose
    processes still serve is never read as gone and the release event waits for it.
    """
    global _last_touch
    now = time.monotonic()
    if _last_touch and now - _last_touch < TOUCH_INTERVAL_SECONDS:
        return False
    _last_touch = now
    from app.core.database import async_session

    async with async_session() as db:
        await record_running_build(db, claim=claim)
    return True


async def keep_running_build_seen() -> None:
    """The SAQ worker's loop (``app.worker``): record its build at start, then refresh it every
    ``TOUCH_INTERVAL_SECONDS`` until cancelled (#4664).

    A worker serves tool calls and runs as much as a web process does, but runs
    no scheduler loop: without its own cadence a worker on an older image was
    read as gone and ``platform.release.deployed`` fired while it still answered.
    It never claims the release (``claim=False``): a web process does, once no
    older build, worker included, is seen within :data:`DRAIN_GRACE`.
    """
    import asyncio

    while True:
        try:
            await refresh_running_build_if_due(claim=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Running build refresh error in the worker: %s", format_exception_message(exc))
        await asyncio.sleep(TOUCH_INTERVAL_SECONDS)


async def touch_running_build_if_due() -> None:
    """The scheduler tick's step: :func:`refresh_running_build_if_due`, then the ask backfill asked again."""
    await refresh_running_build_if_due()
    # A pass the boot call could not run (agentic AI not yet allowed, no
    # routing model) is asked again here until one process runs it.
    from app.services.work_item_ask_backfill import schedule_if_due

    version, git_sha = running_build()
    schedule_if_due({"version": version, "git_sha": git_sha or None})


@dataclass(frozen=True)
class ReleaseWindow:
    """One deployed build and the span it was the deployed one."""

    label: str
    version: str
    git_sha: str
    first_seen_at: datetime
    last_seen_at: datetime
    #: The next build's first boot, ``None`` for the newest one.
    until: datetime | None

    def payload(self) -> dict:
        return {
            "release": self.label,
            "version": self.version,
            "git_sha": self.git_sha or None,
            "first_seen_at": self.first_seen_at.isoformat(),
            "last_seen_at": self.last_seen_at.isoformat(),
            "deployed_until": self.until.isoformat() if self.until else None,
        }


def is_build(window: ReleaseWindow, version: str, git_sha: str) -> bool:
    """Whether *window* is the build ``(version, git_sha)``. Pure.

    A side that carries no commit (an image built without ``GIT_SHA``, a worker
    before #10718) matches on the version alone: it is the same build as the
    row its sibling process recorded with the commit, never an older one. One
    commit is one build whatever the version string (#4253, :func:`_same_build`).
    """
    return _same_build(window.version, window.git_sha, version, git_sha)


def answering_build(windows: list[ReleaseWindow], version: str, git_sha: str) -> dict[str, object]:
    """Where the build ``(version, git_sha)`` answering this call stands, read off its own rows (#4664). Pure.

    ``release`` and ``first_seen_at`` are those of its earliest row, ``last_seen_at`` of its latest, matched with
    :func:`is_build` (a process without its commit, or the same commit under another version string, is the same
    build), whether the build is the newest window or an older one still serving, released or not; all ``None``
    only when no row names it.
    """
    own = [window for window in windows if is_build(window, version, git_sha)]
    if not own:
        return {"release": None, "first_seen_at": None, "last_seen_at": None}
    first = min(own, key=lambda window: window.first_seen_at)
    named = next((window for window in own if window.git_sha), first)
    return {
        "release": named.label,
        "first_seen_at": first.first_seen_at.isoformat(),
        "last_seen_at": max(window.last_seen_at for window in own).isoformat(),
    }


def release_label(version: str, git_sha: str) -> str:
    """What a release is called in a result: its version and short commit."""
    return f"{version} ({git_sha[:7]})" if git_sha else version


async def release_windows(db: AsyncSession) -> list[ReleaseWindow]:
    """Every recorded build, oldest first, each with the span it was deployed."""
    rows = (
        (await db.execute(select(PlatformBuild).order_by(PlatformBuild.first_seen_at.desc()).limit(MAX_BUILDS)))
        .scalars()
        .all()
    )
    builds = sorted(rows, key=lambda row: row.first_seen_at)
    windows: list[ReleaseWindow] = []
    for index, build in enumerate(builds):
        following = builds[index + 1].first_seen_at if index + 1 < len(builds) else None
        windows.append(
            ReleaseWindow(
                label=release_label(build.version, build.git_sha),
                version=build.version,
                git_sha=build.git_sha,
                first_seen_at=_utc(build.first_seen_at),
                last_seen_at=_utc(build.last_seen_at),
                until=_utc(following) if following else None,
            )
        )
    return windows


def release_window_slice(
    windows: list[ReleaseWindow], *, last_n: int | None = None, since: datetime | None = None
) -> list[ReleaseWindow]:
    """The releases a windowed read serves, NEWEST first: *windows* oldest first (:func:`release_windows`), kept
    when first seen at or after *since*, then the newest *last_n* of them. Neither given: every window, oldest
    first, unchanged."""
    if last_n is None and since is None:
        return list(windows)
    kept = [window for window in reversed(windows) if since is None or window.first_seen_at >= since]
    return kept[:last_n] if last_n is not None else kept


def history_note(windows: list[ReleaseWindow], window_start: datetime | None = None) -> str:
    """The sentence every release-cut result carries about where the history starts."""
    if not windows:
        return (
            "No build is recorded yet: the release history starts at the first boot of a release "
            "that records it, and nothing before it is backfilled."
        )
    start = windows[0].first_seen_at
    note = (
        f"The release history starts at {start.isoformat()} (the first recorded boot); nothing before it is backfilled."
    )
    if window_start is not None and window_start < start:
        note += (
            f" This window starts before it: what falls before that boot is counted under "
            f"'{BEFORE_HISTORY_BUCKET}', not under a release."
        )
    return note


# ── The rollout, read off the recorded builds ───────────────────────────────

ROLLOUT_UNKNOWN = "unknown"
ROLLOUT_IN_PROGRESS = "in_progress"
ROLLOUT_DRAINING = "draining"
#: Two builds serving :data:`RELEASE_SETTLE_LIMIT` or more after the newest one's first boot: the newest answers
#: and the previous one is still seen within :data:`DRAIN_GRACE`, last seen that long after the boot (#3970,
#: decided here since #4843), or an older recorded build answers while the newest is still seen within the grace
#: (#4986). A lingering pod or worker on the old image, mixed-version serving rather than a drain about to end;
#: the same rollout reads the same from a pod of either build.
ROLLOUT_MIXED = "mixed"
ROLLOUT_COMPLETE = "complete"
ROLLOUT_ROLLED_BACK = "rolled_back"
#: The newest build by first boot is an ancestor of the one answering: the answering build is the deployed one,
#: it only recorded itself later (its boot or its refresh comes after the older build's).
ROLLOUT_SUPERSEDED = "superseded"
#: No row names the answering build. It is called newer than every recorded build only when the commit order says
#: so (it carries the newest one); an answering build the newest one does not descend from is an older build still
#: serving (``in_progress``), and with the order unread the words say it is not known (#4253).
ROLLOUT_UNRECORDED = "unrecorded"

#: How long after its last sighting a build still seen after a newer one's first boot counts as draining: two
#: ``last_seen_at`` refreshes (``TOUCH_INTERVAL_SECONDS``, paced by the 60-second scheduler tick) and slack, so
#: one slow tick never reads a serving build as gone.
DRAIN_GRACE = timedelta(seconds=2 * TOUCH_INTERVAL_SECONDS + 90)


async def runs_alone(db: AsyncSession, *, now: datetime | None = None) -> bool:
    """Whether every process of the platform, worker included, runs the build of this one (#6871).

    Read off ``last_seen_at``, which each process refreshes: no other build seen within :data:`DRAIN_GRACE`, newer or
    older, and this one recorded for that long. For a write an older release would read wrongly: what it cannot rule
    out, a build no row names yet, answers no.
    """
    moment = now or datetime.now(UTC)
    rows = (
        await db.scalars(select(PlatformBuild).order_by(PlatformBuild.last_seen_at.desc()).limit(_CLAIM_ROWS))
    ).all()
    own = [row for row in rows if _same_build(row.version, row.git_sha, *running_build())]
    if not own or moment - min(_utc(row.first_seen_at) for row in own) < DRAIN_GRACE:
        return False
    return all(row in own or moment - _utc(row.last_seen_at) >= DRAIN_GRACE for row in rows)


@dataclass(frozen=True)
class Rollout:
    """Where the deployment of the newest recorded build stands, as the recorded builds and the process answering
    tell it (:func:`rollout`)."""

    state: str
    #: The newest recorded build; ``None`` when none is recorded.
    newest: ReleaseWindow | None
    #: The build of the process answering (:func:`release_label` of :func:`running_build`).
    answered_by: str
    #: The build deployed before the newest, when one is recorded.
    previous: ReleaseWindow | None = None
    #: ``unrecorded`` only: whether the answering build carries the newest recorded one, ``None`` when not read.
    carries_newest: bool | None = None
    #: ``mixed`` only: an older build answers, not the newest (#4986).
    older_answers: bool = False

    def words(self) -> str:
        """The sentence a result carries: ``rollout in progress: 1.1.0 (bbbbbbb), started 2026-10-01T09:00:00+00:00;
        this answer comes from 1.0.0 (aaaaaaa)``."""
        if self.state == ROLLOUT_UNKNOWN or self.newest is None:
            return "No build is recorded yet: whether a rollout is in progress is not known."
        started = self.newest.first_seen_at.isoformat()
        if self.state == ROLLOUT_IN_PROGRESS:
            return (
                f"rollout in progress: {self.newest.label}, started {started} (its first pod booted); this answer "
                f"comes from {self.answered_by}, still serving"
            )
        if self.state == ROLLOUT_MIXED and self.older_answers:
            # #4986: the mirror of #4843, read from a pod on the older build; the same rollout reads mixed there too.
            return (
                f"mixed versions: {self.newest.label} serves since {started}; this answer comes from "
                f"{self.answered_by}, an older build still serving more than "
                f"{int(RELEASE_SETTLE_LIMIT.total_seconds() // 60)} minutes later"
            )
        if self.state == ROLLOUT_MIXED and self.previous is not None:
            # #3970: an older build still answering long after the newest one booted is mixed-version serving
            # (a lingering pod or worker on the old image), not a drain about to end. The state carries it (#4843).
            return (
                f"mixed versions: {self.newest.label} serves since {started} and the previous build "
                f"{self.previous.label} was still seen at {self.previous.last_seen_at.isoformat()}, more than "
                f"{int(RELEASE_SETTLE_LIMIT.total_seconds() // 60)} minutes later; a process on the older build "
                "still runs"
            )
        if self.state == ROLLOUT_DRAINING and self.previous is not None:
            return (
                f"rollout of {self.newest.label} started {started}; the previous build {self.previous.label} was "
                f"still seen at {self.previous.last_seen_at.isoformat()} and may still be draining"
            )
        if self.state == ROLLOUT_UNRECORDED:
            if self.carries_newest:
                return (
                    f"rollout in progress: {self.answered_by} answers and is newer than every recorded build (its "
                    f"row is not written yet); the newest recorded build is {self.newest.label}, first seen {started}"
                )
            return (
                f"rollout state not known: {self.answered_by} answers and no recorded build names it; whether it is "
                f"newer or older than the newest recorded build {self.newest.label}, first seen {started}, could not "
                "be read from the commit order"
            )
        if self.state == ROLLOUT_SUPERSEDED:
            return (
                f"rollout complete: {self.answered_by} answers and carries {self.newest.label}, the newest build by "
                f"first boot ({started}); that build is an ancestor, not a rollout in progress"
            )
        if self.state == ROLLOUT_ROLLED_BACK:
            return (
                f"rolled back: {self.newest.label}, first seen {started}, was last seen "
                f"{self.newest.last_seen_at.isoformat()}; this answer comes from {self.answered_by}, the deployed build"
            )
        return f"rollout complete: {self.newest.label} is the deployed build since {started}"

    def payload(self) -> dict:
        """The rollout as a result carries it. ``previous_release`` is the build first SEEN just before the newest
        one, released or not (:func:`release_windows` order); the ``platform.release.deployed`` event's
        ``previous_version`` is the last RELEASED build instead (:func:`release_deployed_data`, #5006)."""
        return {
            "state": self.state,
            "release": self.newest.label if self.newest else None,
            "version": self.newest.version if self.newest else None,
            "git_sha": (self.newest.git_sha or None) if self.newest else None,
            "started_at": self.newest.first_seen_at.isoformat() if self.newest else None,
            "answered_by": self.answered_by,
            "previous_release": self.previous.label if self.previous else None,
            "previous_last_seen_at": self.previous.last_seen_at.isoformat() if self.previous else None,
            "words": self.words(),
        }


def rollout(
    windows: list[ReleaseWindow],
    running: tuple[str, str] | None = None,
    *,
    now: datetime | None = None,
    running_carries_newest: bool | None = None,
) -> Rollout:
    """Where the rollout of the newest recorded build stands: *windows* oldest first (:func:`release_windows`),
    *running* the ``(version, git_sha)`` of the process answering (:func:`running_build` by default).

    ``in_progress`` when the newest recorded build is not the one answering and
    was seen within :data:`DRAIN_GRACE` of *now*: a newer pod booted and
    recorded itself while this one still serves; ``mixed`` in that same case
    once *now* is :data:`RELEASE_SETTLE_LIMIT` or more after the newest one's
    first boot (the answering older build is alive by definition, so *now* is
    its last sighting; #4986, the mirror of #4843, so a pod of either build
    reads the same state). ``rolled_back`` when it is not
    the one answering and has not been seen for longer: its pods are gone and an
    older build serves (a rollback is not a new row). ``draining`` when it is
    the one answering, but the previous build was still seen after its first
    boot and within :data:`DRAIN_GRACE` of *now*: its pods may still be serving.
    ``mixed`` in that same case when the previous build was last seen
    :data:`RELEASE_SETTLE_LIMIT` or more after the newest one's first boot: a
    process on the older build still runs, mixed-version serving and not a
    drain about to end (#4843; the state and the words are decided once here).
    ``complete`` otherwise; ``unknown`` with nothing recorded.

    The windows rank builds by first boot, not by commit: *running_carries_newest*
    true (the answering build's commit contains the newest one's,
    :func:`running_carries`) makes a newest build that is not the one answering
    ``superseded``, never a rollout in progress or a rollback.

    ``unrecorded`` when no window is the answering build, ordered by commit
    (#4253): *running_carries_newest* false (the answering build does not carry
    the newest one, an ancestor answering) reads as an older build still
    serving, ``in_progress`` (or ``rolled_back``); true keeps ``unrecorded``,
    newer than every recorded build; ``None`` keeps ``unrecorded`` with the
    order said to be unknown. A missing row is never read as "newer" alone.
    """
    version, git_sha = running if running is not None else running_build()
    answered_by = release_label(version, git_sha)
    if not windows:
        return Rollout(ROLLOUT_UNKNOWN, None, answered_by)
    newest = windows[-1]
    previous = windows[-2] if len(windows) > 1 else None
    moment = now or datetime.now(UTC)
    if not is_build(newest, version, git_sha):
        if not any(is_build(window, version, git_sha) for window in windows) and running_carries_newest is not False:
            return Rollout(ROLLOUT_UNRECORDED, newest, answered_by, previous, carries_newest=running_carries_newest)
        if running_carries_newest:
            return Rollout(ROLLOUT_SUPERSEDED, newest, answered_by, previous)
        if moment - newest.last_seen_at >= DRAIN_GRACE:
            return Rollout(ROLLOUT_ROLLED_BACK, newest, answered_by, previous)
        if moment - newest.first_seen_at >= RELEASE_SETTLE_LIMIT:
            return Rollout(ROLLOUT_MIXED, newest, answered_by, previous, older_answers=True)
        return Rollout(ROLLOUT_IN_PROGRESS, newest, answered_by, previous)
    if (
        previous is not None
        and previous.last_seen_at > newest.first_seen_at
        and moment - previous.last_seen_at < DRAIN_GRACE
    ):
        if previous.last_seen_at - newest.first_seen_at >= RELEASE_SETTLE_LIMIT:
            return Rollout(ROLLOUT_MIXED, newest, answered_by, previous)
        return Rollout(ROLLOUT_DRAINING, newest, answered_by, previous)
    return Rollout(ROLLOUT_COMPLETE, newest, answered_by, previous)


async def running_carries(db: AsyncSession, user_id: object, newest: ReleaseWindow, running_sha: str) -> bool | None:
    """Whether the answering build's commit *running_sha* contains *newest*'s (it is that commit or a descendant),
    read with *user_id*'s credential through the commit containment readers on the repositories the platform's
    builds come from; ``None`` when either commit is unknown or nothing could read it. Never raises."""
    newest_sha = (newest.git_sha or version_git_sha(newest.version)).strip().lower()
    running_sha = (running_sha or "").strip().lower()
    if len(newest_sha) < 7 or len(running_sha) < 7:
        return None
    return await _commit_carried(db, [user_id], newest_sha, running_sha)


async def read_rollout(
    db: AsyncSession,
    windows: list[ReleaseWindow],
    running: tuple[str, str],
    *,
    user_id: object,
    now: datetime | None = None,
) -> Rollout:
    """:func:`rollout`, the commit order read when the newest build by first boot is not the one answering (an
    answering build no row names included: it is ordered by commit, never assumed newer, #4253)."""
    found = rollout(windows, running, now=now)
    older_answers = found.state == ROLLOUT_MIXED and found.older_answers  # #4986: still an order to read
    if found.newest is None or (
        found.state not in (ROLLOUT_IN_PROGRESS, ROLLOUT_ROLLED_BACK, ROLLOUT_UNRECORDED) and not older_answers
    ):
        return found
    version, git_sha = running
    carries = await running_carries(db, user_id, found.newest, git_sha or version_git_sha(version))
    if found.state == ROLLOUT_UNRECORDED:
        return rollout(windows, running, now=now, running_carries_newest=carries)
    if not carries:
        return found
    return rollout(windows, running, now=now, running_carries_newest=True)


def release_order(label: object, windows: list[ReleaseWindow]) -> int:
    """Where a release bucket stands in the history: ``BEFORE_HISTORY_BUCKET`` first, then oldest first."""
    for index, window in enumerate(windows):
        if window.label == label:
            return index
    return -1


def release_case(column, windows: list[ReleaseWindow]):
    """SQL: the release label *column* (a timestamp) falls in, ``BEFORE_HISTORY_BUCKET`` before the first."""
    if not windows:
        return literal(BEFORE_HISTORY_BUCKET)
    whens = [(column >= window.first_seen_at, literal(window.label)) for window in reversed(windows)]
    return case(*whens, else_=literal(BEFORE_HISTORY_BUCKET))


def release_of_day(day: date, windows: list[ReleaseWindow]) -> str:
    """The release a UTC day of analytics counts for: the newest build first seen by the end of that day.

    Analytics are day-grained (the rollup has no finer row), so a day on which a
    new build was first seen counts for that build.
    """
    end_of_day = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(days=1)
    label = BEFORE_HISTORY_BUCKET
    for window in windows:
        if window.first_seen_at < end_of_day:
            label = window.label
        else:
            break
    return label


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
