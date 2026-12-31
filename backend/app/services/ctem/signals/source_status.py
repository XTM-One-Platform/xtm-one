# SPDX-License-Identifier: Apache-2.0

"""The state of a provisioned source, why it is in error and what fixes it (#2637)."""

from __future__ import annotations

from typing import Any

#: The state of an enabled source whose main objects have nothing to listen to: rechecked at every pass. A path
#: with objects of its own may still be used; the state names those under ``own_paths_used`` (#7504).
IDLE = "idle"
#: Why such a path holds nothing yet: it watches the monitored organizations, and there is none (#7504).
NO_ORGANIZATION_MONITORED = "no tracked organization is monitored yet"


#: What a trigger read again in its source platform answers (#7464), each with its own code below.
TRIGGER_MISSING = "the trigger no longer exists in the source platform"
TRIGGER_NOT_WATCHING = "the trigger does not watch this organization"
NO_ANSWER = "no answer in time"


def is_connected(state: Any) -> bool:
    """Connected: the objects exist in the source platform and the last check passed."""
    return (
        isinstance(state, dict)
        and state.get("status") == "provisioned"
        and bool(
            state.get("trigger_ids") or state.get("trigger_id") or state.get("playbook_id") or state.get("playbook_ids")
        )
    )


def own_paths(state: Any) -> list[str]:
    """The paths used through objects of their own that a source's *state* names (#7504, pure)."""
    return list(state.get("own_paths_used") or []) if isinstance(state, dict) else []


def status_of(row: Any) -> tuple[str, str | None]:
    """``(status, reason)`` of a row: ``connected``, ``waiting``, ``off``, ``not_configured`` or ``error``.

    ``waiting`` is on, with nothing to watch until an organization is monitored: neither off nor broken (#7504).

    A source switched off after a refused enable for a missing setting (``CONFIGURATION_CODES``) reads
    ``not_configured``, never ``error``: nothing failed, a setting is missing (#2637).
    """
    state = row.state if isinstance(getattr(row, "state", None), dict) else {}
    if row.enabled and state.get("status") == IDLE:
        # A path with objects of its own still delivers (#2583 point 5): the source is read through it.
        subs = [s for s in (state.get("paths") or {}).values() if isinstance(s, dict)]
        if any(is_connected(s) for s in subs):
            return "connected", None
        if (failed := next((s for s in subs if s.get("status") == "error"), None)) is not None:
            return "error", failed.get("error") or "not provisioned yet"
        if own_paths(state):
            return "waiting", NO_ORGANIZATION_MONITORED
        # Every path it feeds off: it holds nothing and is never an error (#2583 point 7).
        return "off", state.get("error")
    if not row.enabled:
        if state.get("status") != "error":
            return "off", None
        if reason_code(state.get("error"))[0] in CONFIGURATION_CODES:
            return "not_configured", state.get("error")
        return "error", state.get("error")
    if is_connected(state):
        return "connected", None
    return "error", state.get("error") or "not provisioned yet"


#: How a reason reads as data (code, params), so the UI renders it in the reader's language and
#: never shows the platform's English line as is; first match wins, the rest is the source
#: platform's own answer (``provider_error``, its text a parameter).
_REASON_CODES: tuple[tuple[str, str], ...] = (
    (r"^no run-as user", "no_run_as"),
    (r"^the run-as user is deactivated", "run_as_inactive"),
    (r"^The run-as user has no connected (?P<provider>.+?) integration", "run_as_no_integration"),
    (r"webhook_secret", "no_webhook_secret"),
    (r"^no .+ token could be resolved", "no_token"),
    (r"(integration .+ not found$|^no .+ integration )", "integration_not_found"),
    (r"^organization context: (?P<fields>.+?) not filled", "organization_context_missing"),
    (r"^objects not removed: (?P<detail>.+)$", "objects_not_removed"),
    (r"^not provisioned", "not_provisioned_yet"),
    (rf"^{TRIGGER_MISSING}$", "trigger_missing"),
    (rf"^{TRIGGER_NOT_WATCHING}$", "trigger_not_watching"),
    (rf"^{NO_ANSWER}$", "no_answer"),
    (rf"^{NO_ORGANIZATION_MONITORED}$", "no_organization_monitored"),
)


def reason_code(reason: str | None) -> tuple[str | None, dict[str, str]]:
    """``(code, params)`` of a refusal or error reason; ``(None, {})`` when there is none."""
    import re

    if not reason:
        return None, {}
    for pattern, code in _REASON_CODES:
        found = re.search(pattern, reason)
        if found:
            return code, {k: v for k, v in found.groupdict().items() if v}
    return "provider_error", {"detail": reason[:500]}


#: The reasons that say a setting is missing, never that the source platform failed (#2637): a source
#: switched off after a refused enable for one of them reads Not configured, never Error.
CONFIGURATION_CODES: frozenset[str] = frozenset(
    {"no_run_as", "run_as_no_integration", "no_webhook_secret", "organization_context_missing"}
)
#: What fixes each reason, in one line, and where (#2637): the UI's action and an agent's next step.
FIX_ACTIONS: dict[str, dict[str, str]] = {
    "no_run_as": {"action": "Turn the source on again and pick the user it provisions as.", "route": "/ctem/signals"},
    "run_as_inactive": {"action": "Pick another run-as user.", "route": "/ctem/signals"},
    "run_as_no_integration": {
        "action": "Connect the integration for the run-as user, or pick a user who has it.",
        "route": "/integrations",
    },
    "no_webhook_secret": {"action": "Set a webhook secret on the integration.", "route": "/integrations"},
    "no_token": {"action": "Authorize the integration again as the run-as user.", "route": "/integrations"},
    "integration_not_found": {
        "action": "Turn the source on again on an existing integration.",
        "route": "/ctem/signals",
    },
    "organization_context_missing": {
        "action": "Fill the missing fields: the PIRs in CTEM > Cases > Configuration, the others in Settings > Organization.",
        "route": "/settings/organization?card=identity",
    },
    "objects_not_removed": {
        "action": "The next check removes them again; remove them by hand in the source platform if it keeps failing.",
        "route": "/ctem/signals",
    },
    "not_provisioned_yet": {
        "action": "Wait for the next check, or turn the source off and on again.",
        "route": "/ctem/signals",
    },
    "trigger_missing": {
        "action": "Turn monitoring off and save, then turn it on again to create the trigger.",
        "route": "/ctem/inventory/business",
    },
    "trigger_not_watching": {
        "action": "Turn monitoring off and save, then turn it on again to add the organization to the trigger.",
        "route": "/ctem/inventory/business",
    },
    "no_answer": {
        "action": "Check that the source platform is reachable, then try again.",
        "route": "/integrations",
    },
    "no_organization_monitored": {
        "action": "Turn on the monitoring of a tracked organization.",
        "route": "/ctem/inventory/business?card=tracked_organizations",
    },
    #: #7331: the findings reader's last read ended on an error.
    "read_failed": {
        "action": "Check the integration's connection and permissions. The next successful read clears this error.",
        "route": "/integrations",
    },
    #: The same, for a reader who opens the integration and cannot change it: no link to a page they cannot use.
    "read_failed_ask": {
        "action": "Ask an administrator to check the integration's connection and permissions.",
        "route": "/ctem/signals",
    },
    #: The same, for a reader who cannot open the integration: its error is not told.
    "read_failed_untold": {
        "action": "Ask an administrator to check the integration's connection and permissions.",
        "route": "/ctem/signals",
    },
    #: #7523: its calls are refused, none accepted since. For who manages the integration, then for any other reader.
    "calls_refused": {
        "action": "Set the same webhook secret here and at the sender. The next accepted call clears this error.",
        "route": "/integrations",
    },
    "calls_refused_ask": {
        "action": "Ask an administrator to set the same webhook secret here and at the sender.",
        "route": "/ctem/signals",
    },
    "provider_error": {
        "action": "Check the integration's connection and the run-as user's rights in the source platform.",
        "route": "/integrations",
    },
}
#: The page that chooses the PIRs the platform follows (frontend ``profileFieldHref("pir_ids")``).
_PIRS_ROUTE = "/ctem/cases/configuration?card=intelligence_policy"


def fix_of(code: str | None, params: dict[str, str]) -> dict[str, str]:
    """What fixes a reason and where: a missing context field opens the page that edits it (#6843)."""
    fix = FIX_ACTIONS.get(code or "provider_error", FIX_ACTIONS["provider_error"])
    if code == "organization_context_missing" and "pir_ids" in params.get("fields", ""):
        return {**fix, "route": _PIRS_ROUTE}
    return fix


def read_error_detail(integration_id: str, run: dict[str, Any], *, told: bool, manages: bool = True) -> dict[str, Any]:
    """#7331: a findings read that failed on one integration, as :func:`error_detail` answers.

    Its text when *told*; the page of its fix for a reader who *manages* the integration.
    """
    reason = str(run.get("error") or "") if told else ""
    code = "read_failed_untold"
    if reason:
        code = "read_failed" if manages else "read_failed_ask"
    return {
        "integration_id": integration_id,
        "enabled": True,
        "reason": reason or "the last read failed",
        "reason_code": code,
        "reason_params": {"error": reason} if reason else {},
        "last_attempt_at": run.get("finished_at"),
        "fix": FIX_ACTIONS[code]["action"],
        "fix_route": FIX_ACTIONS[code]["route"],
    }


def refused_calls_detail(integration_id: str, refused: dict[str, str], *, route: str | None) -> dict[str, Any]:
    """#7523: a source whose signed calls are refused, as :func:`error_detail` answers.

    *refused*: since when, and the last one. *route*: the page of the fix, ``None`` for a reader who cannot do it.
    """
    code = "calls_refused" if route else "calls_refused_ask"
    return {
        "integration_id": integration_id,
        "enabled": True,
        "reason": f"calls refused since {refused['since']}: their signature does not match the webhook secret",
        "reason_code": code,
        "reason_params": {"since": refused["since"]},
        "last_attempt_at": refused["last_at"],
        "fix": FIX_ACTIONS[code]["action"],
        "fix_route": route or FIX_ACTIONS[code]["route"],
    }


def error_detail(integration_id: str, reason: str | None, state: Any, *, enabled: bool) -> dict[str, Any]:
    """One source in error on one integration, as data (#2637): its reason, code, last attempt and fix."""
    code, params = reason_code(reason)
    fix = fix_of(code, params)
    return {
        "integration_id": integration_id,
        "enabled": enabled,
        "reason": reason,
        "reason_code": code,
        "reason_params": params,
        "last_attempt_at": (state or {}).get("checked_at") if isinstance(state, dict) else None,
        "fix": fix["action"],
        "fix_route": fix["route"],
    }
