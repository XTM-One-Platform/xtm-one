# SPDX-License-Identifier: Apache-2.0

"""The open alerts of a GitHub repository as findings: their kinds, their ids and the signal of each (#7208)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.ctem.sources.code_findings import FindingSpec

#: #6860: the kinds of GitHub alert, one per list the findings reader reads.
DEPENDABOT, CODE_SCANNING, SECRET_SCANNING = "dependabot", "code_scanning", "secret_scanning"


def alert_scope(external_id: str) -> str:
    """#6860: ``<repository id>:<kind>``, the list a GitHub alert id comes from; ``""`` for any other id (pure).

    The ids are the listeners' (``dependabot_alert_id``, ``scanning_alert_id``); an advisory the organization
    published (``<repository id>:GHSA-...``) is on no list, so no read speaks of it.
    """
    repository, _, rest = str(external_id or "").partition(":")
    marker, _, number = rest.rpartition(":")
    kind = {"": DEPENDABOT, "code": CODE_SCANNING, "secret": SECRET_SCANNING}.get(marker)
    return f"{repository}:{kind}" if repository and kind and number.isdigit() else ""


def github_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """#5173: one open GitHub alert the asset sync read (``{kind, alert, repository}``), mapped by the webhook
    listener's own builders, so a synced alert and a delivered one are the same finding (pure)."""
    from app.integrations.providers.github import deliveries
    from app.services.ctem.signals import signal_listeners as listeners

    payload = {"action": "open", "alert": finding.get("alert") or {}, "repository": finding.get("repository") or {}}
    kind = finding.get("kind")
    if kind == CODE_SCANNING:
        return deliveries.code_scanning_signal(payload)
    if kind == SECRET_SCANNING:
        return deliveries.secret_scanning_signal(payload)
    if kind == DEPENDABOT:
        row = next(r for r in listeners.LISTENERS if r.provider == "github" and r.trigger_path == "code_flaw")
        return deliveries.dependabot_signal(row, payload)
    raise ValueError(f"unknown GitHub alert kind: {kind!r}")


#: The open Dependabot and code scanning alerts of a GitHub asset sync (#5173): the layer only.
GITHUB = FindingSpec(
    "github",
    "code_flaw",
    "inside",
    "code",
    github_signal_fields,
    source_kind="sync",
    layer_only=True,
    lists=(DEPENDABOT, CODE_SCANNING),
    scope_of=alert_scope,
)
#: #6860: the open secret scanning alerts, recorded as their webhook deliveries are: the same source, path and lens,
#: so its switch stops both, an alert older than the webhook opens its case and a delivered one no second.
GITHUB_SECRETS = FindingSpec(
    "github",
    "credential_leak",
    "world",
    "code",
    github_signal_fields,
    source_kind="listener",
    source_name=SECRET_SCANNING,
    lists=(SECRET_SCANNING,),
    scope_of=alert_scope,
    batch_size=100,
)
