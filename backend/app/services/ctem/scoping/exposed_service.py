# SPDX-License-Identifier: Apache-2.0

"""The service a signal says is exposed."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

#: The evidence keys a drift signal records an exposure under.
CVE_KEYS = ("cves", "cve_ids", "vulns", "vulnerabilities")


def listed(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def _service_key(service: Any) -> str:
    if isinstance(service, dict):
        port = service.get("port") or service.get("key") or ""
        transport = service.get("transport") or service.get("protocol") or ""
        name = service.get("product") or service.get("name") or service.get("service") or ""
        key = f"{port}/{transport}" if port and transport else str(port or "")
        return " ".join(p for p in (key, str(name)) if p).strip()
    return str(service or "").strip()


def exposure_of(evidence: Any) -> list[str]:
    """The open ports, services and CVEs a drift signal's *evidence* records, each once, in order (#4235).

    Empty when it records none: only then may a declaration close the drift.
    """
    if not isinstance(evidence, dict):
        return []
    found: list[str] = [str(p).strip() for p in listed(evidence.get("ports"))]
    found.extend(_service_key(s) for s in listed(evidence.get("services")))
    for key in CVE_KEYS:
        found.extend(str(c).strip() for c in listed(evidence.get(key)))
    return [v for v in dict.fromkeys(found) if v]


def aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)
