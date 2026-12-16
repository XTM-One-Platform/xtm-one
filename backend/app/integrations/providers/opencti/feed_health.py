"""The ingestion health of an OpenCTI pull feed, read and worded (xtm-one #5920).

OpenCTI's ingestion health manager (``ingestionHealthManager.ts``) rates every
running RSS, CSV, JSON and TAXII feed ``critical``, ``degraded``, ``healthy`` or
``unknown`` and keeps the checks that failed. It is exposed on ``IngestionRss``,
``IngestionCsv``, ``IngestionJson`` and ``IngestionTaxii`` beside
``last_execution_status`` and ``ingestionLogs`` (OpenCTI 7.261210.0,
``modules/ingestion/ingestion-*.graphql`` and
``modules/ingestionHealth/ingestionHealth.graphql``). Without them a feed failing
on every run read ``[running]`` like a healthy one.

A stopped feed has no health by design: the manager clears it. An OpenCTI older
than these fields answers a GraphQL field error; the readers then retry without
them and say the health is not reported.
"""

from __future__ import annotations

import re
from typing import Any, Final

#: The health fields every reader of a pull feed selects.
HEALTH_FIELDS: Final = (
    " last_execution_status ingestionHealth { status status_since healthChecks {"
    " health_check_code health_check_message health_check_metadata health_check_severity } }"
)
#: The execution log, selected by the single-feed read only.
LOG_FIELDS: Final = " ingestionLogs { timestamp level message }"

#: The feed types OpenCTI rates; a TAXII collection is pushed to, never pulled.
RATED_FEED_TYPES: Final = frozenset({"rss", "csv", "json", "taxii"})

#: Field names whose absence from an older OpenCTI makes the read retry without them.
_HEALTH_FIELD_NAMES: Final = ("ingestionHealth", "last_execution_status", "ingestionLogs", "IngestionHealth")
#: The newest error or warning log lines one read prints.
LOG_LINES: Final = 3
#: The statuses a health checker reads first, in order.
ALERT_STATUSES: Final = ("critical", "degraded")

_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")


def is_health_field_error(err: str | None) -> bool:
    """Whether *err* is an OpenCTI refusing one of the health fields (an older version)."""
    return bool(err) and any(name in str(err) for name in _HEALTH_FIELD_NAMES)


def status_of(node: dict[str, Any]) -> str | None:
    """The health status of a feed, or None when OpenCTI holds none."""
    health = node.get("ingestionHealth")
    if not isinstance(health, dict):
        return None
    status = health.get("status")
    return str(status) if status else None


def _check_message(check: dict[str, Any]) -> str:
    """The check's message with its ``{key}`` placeholders filled from its metadata."""
    message = str(check.get("health_check_message") or check.get("health_check_code") or "unnamed check")
    metadata = check.get("health_check_metadata")
    if isinstance(metadata, dict):
        message = _PLACEHOLDER.sub(lambda m: str(metadata.get(m.group(1), m.group(0))), message)
    return message


def check_messages(node: dict[str, Any]) -> list[str]:
    """The failing checks of a feed, blocking ones first."""
    health = node.get("ingestionHealth")
    checks = health.get("healthChecks") if isinstance(health, dict) else None
    if not isinstance(checks, list):
        return []
    rows = [c for c in checks if isinstance(c, dict)]
    rows.sort(key=lambda c: 0 if c.get("health_check_severity") == "blocking" else 1)
    return [f"{_check_message(c)} ({c.get('health_check_severity') or 'unrated'})" for c in rows]


def health_text(node: dict[str, Any], *, reported: bool = True) -> str:
    """The feed's health in one phrase: status, since when and the failing checks."""
    if not reported:
        return "health: not reported by this OpenCTI"
    status = status_of(node)
    if status is None:
        if not node.get("ingestion_running"):
            return "health: none (stopped)"
        return "health: not computed yet"
    since = (node.get("ingestionHealth") or {}).get("status_since") or "unknown date"
    text = f"health {status} since {since}"
    messages = check_messages(node)
    if messages:
        text += ": " + "; ".join(messages)
    return text


def error_log_lines(node: dict[str, Any], limit: int = LOG_LINES) -> list[str]:
    """The newest error and warning entries of the feed's execution log."""
    logs = node.get("ingestionLogs")
    if not isinstance(logs, list):
        return []
    rows = [
        e for e in logs if isinstance(e, dict) and str(e.get("level") or "").lower() in ("error", "warn", "warning")
    ]
    rows.sort(key=lambda e: str(e.get("timestamp") or ""), reverse=True)
    return [f"{e.get('timestamp') or '?'} {e.get('level')}: {e.get('message') or ''}".rstrip() for e in rows[:limit]]


def alert_header(nodes: list[dict[str, Any]]) -> str:
    """The count of feeds critical and degraded, for the head of a listing."""
    counts = {s: sum(1 for n in nodes if status_of(n) == s) for s in ALERT_STATUSES}
    return f"Feeds critical: {counts['critical']}, degraded: {counts['degraded']}."
