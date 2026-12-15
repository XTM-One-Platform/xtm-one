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

"""What a render keeps for the next renders of the same video, keyed by what it was made from.

A second render of an unchanged revision at another quality redoes nothing
that does not depend on the quality. Some of it was kept already: the
narrations and their transcript checks by the digest of what is said
(``voice``, ``voice_check``), the figures by what they draw - a sharper one
serving a lower quality (``figure_cache``). This module keeps the rest, each
under ``<kind>/<digest>`` of everything it is made from:

* ``beds`` - the built-in score composed and prepared for the video's length
  and scenes (``music.make_bed``), a file;
* ``tracks`` - the screen inserts followed through their footage
  (``render._track_inserts``), their quads frame by frame, a JSON document.

Kept in the object store, so any worker finds them, and on this worker's disk
for the next render here. Best effort both ways: what is not kept is made
again. A stored object goes with the hourly retention of
``VIDEO_STUDIO_RENDER_CACHE_RETENTION_HOURS`` (``cache_retention.render_cache``),
a file on the disk after :data:`KEPT_ON_DISK_SECONDS`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

PREFIX = "video-studio/render-cache"
#: What this worker keeps on its disk, beside the renders' working directories.
ROOT = Path(tempfile.gettempdir()) / "xtm-render-cache"
#: A file on this worker's disk nothing used for this long goes with the working directories' sweep.
KEPT_ON_DISK_SECONDS = 24 * 3600
#: What is being made for this cache in this process, by ``<kind>/<digest>``: a waiter that gives up leaves it
#: running to its end, so what it makes is kept once instead of made again by every check that asks.
_MAKING: dict[str, asyncio.Task[Any]] = {}
#: At most this many made at once in a process; past it a waiter gets nothing and the next check asks again.
MAX_MAKING = 4


def object_name(kind: str, digest: str, suffix: str = "") -> str:
    return f"{PREFIX}/{kind}/{digest}{suffix}"


def _local(kind: str, digest: str, suffix: str) -> Path:
    return ROOT / kind / f"{digest}{suffix}"


def _link(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        shutil.copyfile(source, part)
        part.replace(target)
    finally:
        with contextlib.suppress(OSError):
            part.unlink()


async def get_file(kind: str, digest: str, path: str, *, suffix: str = "") -> bool:
    """Whether a file kept under *kind* / *digest* was written to *path*: from this worker's disk, else the store."""
    from app.services.file_storage import (FileNotFoundInStorageError,
                                           file_storage)

    local = _local(kind, digest, suffix)
    try:
        if local.is_file() and local.stat().st_size > 0:
            local.touch()
            _link(local, Path(path))
            return True
        part = Path(f"{path}.{uuid.uuid4().hex[:8]}.part")
        try:
            await file_storage.download_to_path(object_name(kind, digest, suffix), str(part), missing_ok=True)
            if part.stat().st_size <= 0:
                return False
            part.replace(path)
        finally:
            with contextlib.suppress(OSError):
                part.unlink()
        _link(Path(path), local)
        return True
    except FileNotFoundInStorageError:
        return False
    except Exception as exc:  # a cache that cannot be read is a miss
        logger.info("Render cache %s/%s not read: %s", kind, digest[:12], format_exception_message(exc))
        return False


async def put_file(kind: str, digest: str, path: str, *, suffix: str = "") -> None:
    """Keep the file at *path* under *kind* / *digest*, on this worker's disk and in the store."""
    from app.services.file_storage import file_storage

    try:
        _link(Path(path), _local(kind, digest, suffix))
        await file_storage.upload_path(path, object_name(kind, digest, suffix))
    except Exception as exc:  # unkept: made again by the next render that needs it
        logger.info("Render cache %s/%s not kept: %s", kind, digest[:12], format_exception_message(exc))


async def get_json(kind: str, digest: str) -> object | None:
    """The JSON value kept under *kind* / *digest*, or ``None``."""
    from app.services.file_storage import (FileNotFoundInStorageError,
                                           file_storage)

    local = _local(kind, digest, ".json")
    try:
        if local.is_file():
            local.touch()
            return json.loads(local.read_text(encoding="utf-8"))
        data = await file_storage.download(object_name(kind, digest, ".json"), missing_ok=True)
        value = json.loads(data.decode("utf-8"))
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        return value
    except FileNotFoundInStorageError:
        return None
    except Exception as exc:
        logger.info("Render cache %s/%s not read: %s", kind, digest[:12], format_exception_message(exc))
        return None


async def put_json(kind: str, digest: str, value: object) -> None:
    """Keep *value* under *kind* / *digest*, on this worker's disk and in the store."""
    from app.services.file_storage import file_storage

    body = json.dumps(value, default=str).encode("utf-8")
    try:
        local = _local(kind, digest, ".json")
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(body)
        await file_storage.upload_to(body, object_name(kind, digest, ".json"), "application/json")
    except Exception as exc:
        logger.info("Render cache %s/%s not kept: %s", kind, digest[:12], format_exception_message(exc))


def _made(key: str, task: asyncio.Task[Any]) -> None:
    if _MAKING.get(key) is task:
        del _MAKING[key]
    if not task.cancelled():
        task.exception()  # retrieved here: a waiter that gave up never reads it


async def made_once[T](
    kind: str, digest: str, make: Callable[[], Coroutine[Any, Any, T]], *, timeout: float
) -> T | None:
    """What *make* answers for *kind* / *digest*, waited for *timeout* seconds; ``None`` past it.

    *make* runs once per key in this process, whoever asks, and runs to its end when the waiter gives up, so it keeps
    what it made (``put_json``, ``put_file``) for the next check instead of being cancelled before it does. Past
    :data:`MAX_MAKING` keys being made, nothing starts and ``None`` is answered. An error of *make* is raised.
    """
    key = f"{kind}/{digest}"
    loop = asyncio.get_running_loop()
    for stale in [k for k, t in _MAKING.items() if t.get_loop() is not loop]:  # left by a loop that ended
        del _MAKING[stale]
    task = _MAKING.get(key)
    if task is None:
        if len(_MAKING) >= MAX_MAKING:
            logger.info("Render cache %s/%s not made: %d already being made", kind, digest[:12], len(_MAKING))
            return None
        task = loop.create_task(make(), name=f"render-cache:{key}")
        _MAKING[key] = task
        task.add_done_callback(lambda done: _made(key, done))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except TimeoutError:
        return None


def sweep_disk(*, now: float | None = None) -> int:
    """Remove the files of this worker's cache nothing used for :data:`KEPT_ON_DISK_SECONDS`; how many."""
    now = time.time() if now is None else now
    removed = 0
    if not ROOT.is_dir():
        return 0
    for path in ROOT.rglob("*"):
        try:
            if path.is_file() and now - path.stat().st_mtime > KEPT_ON_DISK_SECONDS:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
