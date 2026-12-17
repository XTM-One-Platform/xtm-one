# SPDX-License-Identifier: Apache-2.0

"""The injects left on the old action of a new payload version (xtm-one #4965).

With its catalogue preview on, OpenAEV saves a content change of a payload
(a cleanup command, a command line) as a new payload version with its OWN
injector contract: the threat arsenal update answers a new action id, and every
inject keeps running the old contract, hence the old content. A caller that
fixed a destructive cleanup would otherwise believe the fix applies.

:func:`old_action_report` reads the usages of the old action
(``GET /api/threat_arsenals/{id}/usages``: scenario injects, atomic testings
and chained scenario steps; OpenAEV keeps a simulation on the version it was
launched with, so a simulation inject is never listed) and, when asked,
repoints each scenario inject to the new action (another version of the same
payload, which OpenAEV accepts: ``PayloadVersionService.refuseUnlessOtherVersion``),
reads it back and reports moved, refused or unverified (the PUT was accepted
but the read-back failed) per inject. An atomic testing and a
step are listed, never moved.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: ``_api(base_url, headers, method, path, action, **kw) -> (response, error)``.
Api = Callable[..., Awaitable[tuple[Any, str | None]]]

#: Outcome of a move whose PUT succeeded but whose read-back failed.
UNVERIFIED = "unverified"

#: The verdict line of a repoint (xtm-one #5945): every scenario inject of the old
#: action was read back on the new one. A caller that must not act on a payload the
#: injects do not run (the Detection desk's repair_payload) completes only on it.
REPOINT_VERIFIED = "Repoint verified:"
#: The verdict line when a scenario inject was refused, left unverified or unreadable.
REPOINT_NOT_VERIFIED = "Repoint NOT verified:"

_KINDS = {"inject": "scenario inject", "atomic_testing": "atomic testing", "step": "scenario step"}


def _usages(data: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(data, dict):
        return [], 0
    rows = [u for u in data.get("payload_usages") or [] if isinstance(u, dict) and u.get("usage_id")]
    hidden = data.get("payload_usages_hidden_count")
    return rows, hidden if isinstance(hidden, int) else 0


def _label(usage: dict[str, Any]) -> str:
    kind = _KINDS.get(str(usage.get("usage_type") or ""), str(usage.get("usage_type") or "usage"))
    title = usage.get("usage_name") or "untitled"
    where = ""
    if usage.get("usage_scenario_id"):
        where = f", scenario {usage.get('usage_scenario_name') or 'untitled'} ({usage['usage_scenario_id']})"
    return f"{kind} {usage['usage_id']} '{title}'{where}"


def usages_answer(action_id: str, data: Any) -> str:
    """The ``usages`` read of the threat arsenal tool (xtm-one #5728): one line per usage.

    A simulation is never listed: it keeps its own inject copies made at launch,
    so the answer names the follow-up read.
    """
    rows, hidden = _usages(data)
    if not rows and not hidden:
        return f"No scenario inject, atomic testing or scenario step uses the action {action_id}."
    lines = [f"{len(rows) + hidden} usage(s) of the action {action_id}:"]
    lines += [f"- {_label(usage)}" for usage in rows]
    if hidden:
        lines.append(f"- payload_usages_hidden_count={hidden}: usages the credential cannot read")
    lines.append(
        "Simulations are not listed (each keeps its own inject copies made at launch): "
        "run manage_openaev_inject list with scope=simulation and injector_contract_id on each "
        "running simulation of these scenarios."
    )
    return "\n".join(lines)


async def _repoint(api: Api, base_url: str, headers: Any, usage: dict[str, Any], new_action: str) -> str:
    """Move one scenario inject to *new_action* and read it back; the outcome line."""
    # Imported here: injects -> testing -> threat_arsenal -> this module.
    from .injects import stored_inject_input
    from .testing import _contract_id

    if usage.get("usage_type") != "inject" or not usage.get("usage_scenario_id"):
        return "refused (only a scenario inject is moved; update this one with its own tool)"
    path = f"/api/scenarios/{usage['usage_scenario_id']}/injects/{usage['usage_id']}"
    resp, err = await api(base_url, headers, "get", path, "read inject to repoint")
    if err or resp is None:
        return f"refused (the inject could not be read: {err or 'no answer'})"
    body, refusal = stored_inject_input(resp.json(), {"inject_injector_contract": new_action})
    if refusal:
        return f"refused ({refusal})"
    _, err = await api(base_url, headers, "put", path, "repoint inject", json=body)
    if err:
        return f"refused ({err})"
    resp, err = await api(base_url, headers, "get", path, "read repointed inject")
    if err or resp is None:
        # The PUT was accepted: the inject is most likely on the new action, so it
        # is neither counted moved nor refused (review of xtm-one #4976).
        return f"{UNVERIFIED} (the move was accepted; read back failed: {err or 'no answer'})"
    stored = _contract_id(resp.json().get("inject_injector_contract"))
    if stored != new_action:
        return f"refused (read back on {stored or 'an unreadable contract'}, not {new_action})"
    return "moved"


def _verdict(rows: list[dict[str, Any]], moved: int, hidden: int, new_action: str) -> str:
    """The repoint verdict line (xtm-one #5945), over the readable scenario injects.

    An atomic testing or a scenario step is never moved (listed above), so it
    never fails the verdict. A usage the credential cannot read is named on the
    line: a caller checks that its own injects are listed moved.
    """
    injects = sum(1 for u in rows if u.get("usage_type") == "inject" and u.get("usage_scenario_id"))
    unread = f"; {hidden} usage(s) the credential cannot read were not moved" if hidden else ""
    if moved == injects:
        return (
            f"{REPOINT_VERIFIED} all {injects} readable scenario inject(s) read back on the new action "
            f"{new_action}{unread}."
        )
    return (
        f"{REPOINT_NOT_VERIFIED} {injects - moved} of {injects} scenario inject(s) not read back on "
        f"{new_action}{unread}; they still run the old version."
    )


async def old_action_report(
    api: Api, base_url: str, headers: Any, old_action: str, new_action: str, repoint: bool
) -> tuple[str, str]:
    """``(lead, inventory)`` of an update that answered *new_action* for *old_action*.

    *lead* opens the answer; *inventory* lists each usage (and its move outcome
    when *repoint*). Both empty when the action id did not change.
    """
    if not old_action or not new_action or old_action == new_action:
        return "", ""
    resp, err = await api(
        base_url, headers, "get", f"/api/threat_arsenals/{old_action}/usages", "read old action usages"
    )
    if err or resp is None:
        return (
            f"Updated as a NEW action {new_action}: the injects still on the old action {old_action} "
            f"could not be listed ({err or 'no answer'}); read them before relying on the change.",
            "",
        )
    rows, hidden = _usages(resp.json())
    lines: list[str] = []
    moved = 0
    unverified = 0
    for usage in rows:
        line = f"- {_label(usage)}"
        if repoint:
            outcome = await _repoint(api, base_url, headers, usage, new_action)
            moved += outcome == "moved"
            unverified += outcome.startswith(UNVERIFIED)
            line += f": {outcome}"
        lines.append(line)
    if hidden:
        lines.append(f"- {hidden} more the credential cannot read (not moved)")
    if repoint:
        lines.append(_verdict(rows, moved, hidden, new_action))
    left = len(rows) - moved - unverified + hidden
    if not rows and not hidden:
        lead = f"Updated as a NEW action {new_action}; no inject or step runs the old action {old_action}."
    elif repoint:
        lead = (
            f"Updated as a NEW action {new_action}; {moved} of {len(rows) + hidden} usages moved off the "
            f"old action {old_action}, "
            + (f"{unverified} unverified (move accepted, read back failed), " if unverified else "")
            + f"{left} still run it:"
        )
    else:
        lead = (
            f"Updated as a NEW action {new_action}; {len(rows) + hidden} usages still run the old action "
            f"{old_action} and its previous content (pass repoint_injects=true to move the scenario injects):"
        )
    return lead, "\n".join(lines)
