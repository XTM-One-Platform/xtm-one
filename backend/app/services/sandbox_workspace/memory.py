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

"""Memory of the command containers (#6128): what a check declares, what its pool gives, why a container went.

A check of ``.xtm-one/checks.toml`` may declare ``memory = "8Gi"``. :func:`parse_quantity` reads it, the
command container is created with it (a direct create) or refused up front when the key's ``Pool`` gives
less (:func:`pool_memory_limit`).

When a run is lost with its container, the sandbox server's account of the sandbox often says ``Running``
(the kubelet restarted the container in place after an OOM kill) or ``CrashLoopBackOff``: the pod itself is
read (:func:`last_termination`) for the container's last terminated reason, its restart count and its limit.
Every read here is best effort: no namespace configured, no API server or a refusal answers ``None``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

#: The BatchSandbox name a sandbox id maps to, and the label its controller puts on the pods it creates.
BATCHSANDBOX_NAME_LABEL = "batch-sandbox.sandbox.opensandbox.io/name"
#: The annotation the controller writes on a BatchSandbox with the pods it was given (a Pool's included).
ALLOC_STATUS_ANNOTATION = "sandbox.opensandbox.io/alloc-status"
#: The container of a sandbox pod that runs the command (the others are sidecars).
SANDBOX_CONTAINER = "sandbox"
#: Seconds a termination may precede the run's start and still be its cause (clocks of two machines).
CLOCK_SKEW_SECONDS = 60.0

_UNITS = {
    "": 1,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
}
_QUANTITY = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(Ki|Mi|Gi|Ti|k|M|G|T)?\s*$")


def parse_quantity(value: object) -> int | None:
    """Bytes of a Kubernetes memory quantity (``"8Gi"``, ``"512Mi"``, ``"4294967296"``); ``None`` when not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    match = _QUANTITY.match(str(value or ""))
    if not match:
        return None
    number = float(match.group(1)) * _UNITS[match.group(2) or ""]
    return int(number) if number > 0 else None


def format_bytes(value: int) -> str:
    """*value* bytes in the largest binary unit that keeps one decimal at most (``4 GiB``, ``1.5 GiB``)."""
    for unit, size in (("TiB", 1024**4), ("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if value >= size:
            amount = value / size
            return f"{amount:.0f} {unit}" if amount == int(amount) else f"{amount:.1f} {unit}"
    return f"{value} B"


#: The reason code the kubelet gives a container killed for its memory.
OOM_KILLED = "OOMKilled"


def names_oom_kill(text: str) -> bool:
    """Whether *text* carries the kubelet's :data:`OOM_KILLED` code as a word of its own.

    A pod's ``terminated.reason`` is that code; the sandbox server has no field for it and passes the
    controller's message on, the code in it (``exited with code 137 (OOMKilled)``).
    """
    return OOM_KILLED in re.findall(r"\w+", text)


@dataclass(frozen=True)
class Termination:
    """The last end of a sandbox pod's command container, as the pod reports it."""

    reason: str
    restarts: int
    limit_bytes: int | None = None
    exit_code: int | None = None
    pod: str = ""

    @property
    def oom(self) -> bool:
        return names_oom_kill(self.reason)

    def words(self) -> str:
        """The cause in words: ``out of memory (limit 4 GiB)`` for an OOM kill, the reason otherwise."""
        limit = f"limit {format_bytes(self.limit_bytes)}" if self.limit_bytes else "limit unknown"
        restarted = f"restarted {self.restarts} time(s) in place" if self.restarts else "not restarted"
        where = f", pod {self.pod}" if self.pod else ""
        if self.oom:
            return (
                f"out of memory ({limit}): the command used more than the container's memory limit "
                f"(last terminated: {self.reason}, {restarted}{where})"
            )
        code = f", exit code {self.exit_code}" if self.exit_code is not None else ""
        return f"the container ended (last terminated: {self.reason}{code}, {restarted}{where})"


def _client() -> Any | None:
    from app.core.config import settings
    from app.services.sandbox_workspace.kube import KubeClient, KubeConfig

    namespace = (settings.opensandbox_k8s_namespace or "").strip()
    if not namespace:
        return None
    return KubeClient(KubeConfig.from_settings(namespace=namespace))


def _when(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def termination_of(pod: dict[str, Any], *, since: datetime | None = None) -> Termination | None:
    """The command container's last termination in *pod* (a pod object of the API), ``None`` when it has none.

    The ``sandbox`` container is read first, then any container whose last end was an OOM kill. A termination
    that finished before *since* (less :data:`CLOCK_SKEW_SECONDS`) belongs to an earlier run and is not this one.
    """
    statuses = list((pod.get("status") or {}).get("containerStatuses") or [])
    statuses.sort(key=lambda s: 0 if s.get("name") == SANDBOX_CONTAINER else 1)
    limits = {
        str(c.get("name")): ((c.get("resources") or {}).get("limits") or {}).get("memory")
        for c in (pod.get("spec") or {}).get("containers") or []
    }
    name = str((pod.get("metadata") or {}).get("name") or "")
    for status in statuses:
        ended = (status.get("lastState") or {}).get("terminated") or (status.get("state") or {}).get("terminated")
        if not isinstance(ended, dict) or not ended.get("reason"):
            continue
        finished = _when(ended.get("finishedAt")) if ended.get("finishedAt") else None
        if since is not None and finished is not None and (since - finished).total_seconds() > CLOCK_SKEW_SECONDS:
            continue
        found = Termination(
            reason=str(ended.get("reason")),
            restarts=int(status.get("restartCount") or 0),
            limit_bytes=parse_quantity(limits.get(str(status.get("name")))),
            exit_code=ended.get("exitCode") if isinstance(ended.get("exitCode"), int) else None,
            pod=name,
        )
        if status.get("name") == SANDBOX_CONTAINER or found.oom:
            return found
    return None


async def last_termination(sandbox_id: str, *, since: datetime | None = None, client: Any = None) -> Termination | None:
    """The last termination of the command container of sandbox *sandbox_id* (its BatchSandbox's pods).

    The pods are the ones the BatchSandbox's allocation names (a Pool's pod), else the ones its controller
    labelled. ``None`` when nothing ended, nothing is readable, or the namespace is not configured.
    """
    from app.services.sandbox_pool_reaper import BATCH_SANDBOXES, GROUP, VERSION

    if not sandbox_id:
        return None
    try:
        client = client or _client()
        if client is None:
            return None
        names: list[str] = []
        batch = await client.get_custom(GROUP, VERSION, BATCH_SANDBOXES, sandbox_id)
        raw = ((batch or {}).get("metadata") or {}).get("annotations", {}).get(ALLOC_STATUS_ANNOTATION)
        if raw:
            names = [str(p) for p in (json.loads(raw).get("pods") or []) if p]
        pods = [pod for pod in [await client.get_pod(n) for n in names] if pod]
        if not pods:
            pods = await client.list_pods(f"{BATCHSANDBOX_NAME_LABEL}={sandbox_id}")
    except Exception as exc:  # best effort: the server's own account still answers
        logger.info("Last termination of sandbox %s not read: %s", sandbox_id, exc)
        return None
    found = [t for t in (termination_of(pod, since=since) for pod in pods) if t is not None]
    found.sort(key=lambda t: 0 if t.oom else 1)
    return found[0] if found else None


async def pool_memory_limit(image_key: str, *, client: Any = None) -> int | None:
    """Bytes of memory a pod of the ``Pool`` bound to *image_key* gives its command container; ``None`` unknown."""
    from app.core.config import settings
    from app.services.sandbox_pool_reaper import GROUP, POOLS, VERSION

    pool = settings.opensandbox_k8s_pool_names.get(image_key)
    if not pool:
        return None
    try:
        client = client or _client()
        if client is None:
            return None
        found = await client.get_custom(GROUP, VERSION, POOLS, pool)
    except Exception as exc:
        logger.info("Memory of Pool %s not read: %s", pool, exc)
        return None
    containers = (((found or {}).get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []
    containers = sorted(containers, key=lambda c: 0 if c.get("name") == SANDBOX_CONTAINER else 1)
    for container in containers:
        resources = container.get("resources") or {}
        limit = parse_quantity((resources.get("limits") or {}).get("memory"))
        if limit:
            return limit
    return None


async def memory_allowed(image_key: str) -> tuple[int | None, str]:
    """The most memory a command container of *image_key* may get, and where that number comes from.

    A key bound to a ``Pool`` gets what the Pool's pods give (its manifest, not ``SANDBOX_RAM``, sizes them),
    the declared need never reaching a pooled pod. A key created directly takes the declared need as its
    ``resource`` and is not capped here (the server's quota or the node refuses it). ``(None, "")`` when
    nothing caps it or the cap is unknown (fail-open: the run starts as before).
    """
    from app.core.config import settings

    pool = settings.opensandbox_k8s_pool_names.get(image_key)
    if not pool:
        return None, ""
    limit = await pool_memory_limit(image_key)
    return limit, (f"the Pool {pool} of image key {image_key!r}" if limit else "")
