# SPDX-License-Identifier: Apache-2.0

"""Aikido issue deliveries completed from the issue detail (#5596, slice 2).

A live Aikido webhook names an issue by its id and type alone: no rule, CVE, package, file or
repository. Its finding then read ``aikido issue <id>`` with an empty Software column, and its
asset was the issue's own fallback ref. :func:`complete` reads the issue detail with the
delivering integration's credential (``GET /issues/{issue_id}``, ``get_aikido_issue_detail``) and
fills every field the delivery left empty, so the listener labels the issue by what it is
(:func:`app.services.ctem_signal_listeners.aikido_issue_label`), the finding carries its package
and versions, and the repository resolves by name (:mod:`app.services.ctem_aikido_repo_names`).

A field the delivery carries always wins over the detail. Each answer is cached per integration.
A lookup that fails returns the delivery unchanged. Never raises.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: The detail fields a delivery is completed with (apidocs.aikido.dev ``GET /issues/{issue_id}``).
DETAIL_KEYS: tuple[str, ...] = (
    "type",
    "rule",
    "rule_id",
    "cve_id",
    "affected_package",
    "installed_version",
    "patched_versions",
    "affected_file",
    "start_line",
    "code_repo_id",
    "code_repo_name",
    "container_repo_id",
    "container_repo_name",
    "virtual_machine_name",
    "cloud_name",
    "domain_name",
    "license_type",
    "severity",
    "severity_score",
    "cwe_classes",
    "programming_language",
)
#: How long a read detail, and a failed read, are kept (seconds).
RESOLVED_TTL = 3600.0
FAILED_TTL = 300.0
#: Entries kept at most; the oldest go first.
MAX_ENTRIES = 4096

#: ``(integration id, issue id)`` to ``(detail or None, expiry on the monotonic clock)``.
_CACHE: dict[tuple[str, str], tuple[Mapping[str, Any] | None, float]] = {}

#: Reads one issue detail: ``(integration id, path)`` to the JSON answer, ``None`` when it failed.
DetailReader = Callable[[str, str], Awaitable[Mapping[str, Any] | None]]


def clear_cache() -> None:
    """Forget every cached answer (tests, an integration's credential changed)."""
    _CACHE.clear()


def _empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {})


def needs_detail(bodies: list[dict[str, Any]]) -> bool:
    """Whether a delivery names nothing its finding can be told by (pure): no rule, CVE, package or file."""
    return not any(
        not _empty(b.get(k)) for b in bodies for k in ("rule", "cve_id", "affected_package", "affected_file")
    )


def completed_payload(payload: Mapping[str, Any], detail: Mapping[str, Any]) -> dict[str, Any]:
    """The delivery with the detail's fields where it left them empty (pure); the delivery always wins.

    ``patched_versions`` (a list in the detail) also fills ``patched_version`` with its first entry,
    the key the listener reads the fixed version from.
    """
    inner_key = (
        "payload"
        if isinstance(payload.get("payload"), dict)
        else "data"
        if isinstance(payload.get("data"), dict)
        else ""
    )
    inner: dict[str, Any] = dict(payload[inner_key]) if inner_key else {}
    outer: dict[str, Any] = dict(payload)
    present = inner if inner_key else outer
    for key in DETAIL_KEYS:
        value = detail.get(key)
        if _empty(value) or not (_empty(inner.get(key)) and _empty(outer.get(key))):
            continue
        present[key] = value
    patched = detail.get("patched_versions")
    first = patched[0] if isinstance(patched, list) and patched else patched if isinstance(patched, str) else None
    if (
        isinstance(first, str)
        and first.strip()
        and _empty(inner.get("patched_version"))
        and _empty(outer.get("patched_version"))
    ):
        present["patched_version"] = first.strip()
    if inner_key:
        outer[inner_key] = inner
    return outer


async def _read_detail(integration_id: str, path: str) -> Mapping[str, Any] | None:
    """The detail with the credential of the Aikido integration the delivery came on (``None`` on any failure)."""
    from app.services.ctem_aikido_repo_names import _read_detail as read

    return await read(integration_id, path)


async def detail(
    integration_id: str | None, issue_id: str, *, read: DetailReader | None = None
) -> Mapping[str, Any] | None:
    """The detail of Aikido issue *issue_id* on *integration_id*, cached; ``None`` when unknown."""
    if not integration_id or not issue_id or not issue_id.isdigit():
        return None
    key = (str(integration_id), issue_id)
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit is not None and hit[1] > now:
        return hit[0]
    found: Mapping[str, Any] | None = None
    try:
        answer = await (read or _read_detail)(str(integration_id), f"/issues/{issue_id}")
        found = answer if isinstance(answer, Mapping) and answer else None
    except Exception:
        logger.warning("Aikido issue %s of integration %s not read", issue_id, integration_id, exc_info=True)
    if len(_CACHE) >= MAX_ENTRIES:
        for old in sorted(_CACHE, key=lambda k: _CACHE[k][1])[: MAX_ENTRIES // 4]:
            _CACHE.pop(old, None)
    _CACHE[key] = (found, now + (RESOLVED_TTL if found else FAILED_TTL))
    return found


async def complete(
    payload: Mapping[str, Any],
    integration_id: str | None,
    *,
    read: DetailReader | None = None,
) -> Mapping[str, Any]:
    """The delivery completed from its issue detail when it names nothing else; never raises.

    A delivery that already names a rule, CVE, package or file, or names no issue id, is returned as
    it is, and so is one whose detail could not be read.
    """
    from app.services.ctem_signal_listeners import (_aikido_bodies,
                                                    aikido_issue_id)

    try:
        bodies = _aikido_bodies(payload)
        if not needs_detail(bodies):
            return payload
        found = await detail(integration_id, aikido_issue_id(payload), read=read)
        return completed_payload(payload, found) if found else payload
    except Exception:
        logger.warning("Aikido issue delivery not completed from its detail", exc_info=True)
        return payload
