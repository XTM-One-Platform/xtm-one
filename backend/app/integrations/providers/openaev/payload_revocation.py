# SPDX-License-Identifier: Apache-2.0

"""Revoke a threat arsenal action, lift its revocation, and read it (xtm-one #6468).

OpenAEV revokes a payload VERSION in a tenant: the version no longer runs
("Payload revoked: <reason>" at execution), its content and its usages stay.
An action's status stops nothing and no update input carries it, so revocation
is how a faulty action is retired.

* ``POST`` / ``DELETE /api/tenants/{tenant}/payloads/{payload}/revocation``:
  tenant-prefixed only, capability ``REVOKE_THREAT_ARSENALS``.
* ``GET /api/threat_arsenals/{action}/versions``: the revocation of each version.
  The action read itself does not carry it; the arsenal search does.

A revocation made by the Filigran catalogue cannot be lifted by a tenant.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from ._common import _is_payload_based_contract
from .payload_repoint import usages_answer

#: ``_api(base_url, headers, method, path, action, **kw) -> (response, error)``.
Api = Callable[..., Awaitable[tuple[Any, str | None]]]

REVOKE = "revoke"
LIFT = "lift_revocation"

#: OpenAEV has no bulk route: each action is several requests, one after the other.
MAX_ACTIONS = 50

_NATIVE_REFUSAL = (
    "this is a native injector action: it has no payload, and OpenAEV revokes payloads only. Nothing was written."
)


async def _read(api: Api, base_url: str, headers: Any, path: str, label: str) -> tuple[Any, str | None]:
    """``(json, None)`` of a GET, or ``(None, error)``."""
    resp, err = await api(base_url, headers, "get", path, label, retry_transient=True)
    if err or resp is None:
        return None, err or "OpenAEV gave no answer"
    try:
        return resp.json(), None
    except ValueError:
        return None, "OpenAEV's answer is not JSON"


async def action_version(
    api: Api, base_url: str, headers: Any, action_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    """The payload version *action_id* runs, with its revocation, or ``(None, why)``."""
    data, err = await _read(
        api, base_url, headers, f"/api/threat_arsenals/{action_id}/versions", "read payload versions"
    )
    if err:
        return None, err
    rows = data if isinstance(data, list) else []
    row = next((r for r in rows if isinstance(r, dict) and str(r.get("payload_action_id") or "") == action_id), None)
    if row is None or not row.get("payload_id"):
        return None, f"OpenAEV lists no payload version for the action {action_id}"
    return row, None


async def with_revocation(api: Api, base_url: str, headers: Any, action_id: str, action: Any) -> Any:
    """*action* (the arsenal ``get``) with the revocation fields the formatter prints.

    An unreadable revocation is marked unknown, never left out: a missing line
    would read as "not revoked".
    """
    if not isinstance(action, dict) or not _is_payload_based_contract(action):
        return action
    row, _ = await action_version(api, base_url, headers, action_id)
    if row is None:
        return {**action, "action_payload_revoked": None}
    return {
        **action,
        "action_payload_revoked": bool(row.get("payload_revoked")),
        "action_payload_revoked_by_catalogue": bool(row.get("payload_revoked_by_catalogue")),
        "action_payload_revocation_reason": row.get("payload_revocation_reason"),
    }


async def revoked_action_refusal(api: Api, base_url: str, headers: Any, action_id: str) -> str:
    """The refusal of a new inject on a revoked action, else ``""``.

    A read that fails (a native action has no version, an older OpenAEV has no
    route) refuses nothing: OpenAEV still refuses a revoked payload when it runs.
    """
    if not action_id:
        return ""
    row, _ = await action_version(api, base_url, headers, action_id)
    if row is None or not row.get("payload_revoked"):
        return ""
    return (
        f"Refused: the action {action_id} is REVOKED ({_reason(row)}), so OpenAEV would not run it. "
        "Use another action. Nothing was written."
    )


def _reason(row: dict[str, Any]) -> str:
    by = "by the Filigran catalogue, " if row.get("payload_revoked_by_catalogue") else ""
    return f"{by}reason: {row.get('payload_revocation_reason') or 'none given'}"


def _version(row: dict[str, Any]) -> str:
    return f"payload {row['payload_id']}, version {row.get('payload_version') or 'unknown'}"


def _with_capability_hint(err: str) -> str:
    """Name the OpenAEV capability a refused revocation needs."""
    if "access denied" in err or "HTTP 403" in err:
        return (
            f"{err} Revoking and lifting a revocation need the REVOKE_THREAT_ARSENALS capability "
            "on the OpenAEV tenant for the integration's account."
        )
    return err


async def _unresolved(api: Api, base_url: str, headers: Any, action_id: str, err: str) -> str:
    """Why no payload version was found: a native action, or the read error."""
    action, action_err = await _read(
        api, base_url, headers, f"/api/threat_arsenals/{action_id}", "get threat arsenal action"
    )
    if not action_err and isinstance(action, dict) and action and not _is_payload_based_contract(action):
        return f"refused: {_NATIVE_REFUSAL}"
    return f"failed: its payload version could not be read ({err}). Nothing was written."


async def _change_one(
    api: Api, base_url: str, headers: Any, tenant_id: str, action_id: str, reason: str, *, revoke: bool
) -> tuple[bool, str]:
    """Revoke or lift one action and read it back: ``(done, outcome)``."""
    row, err = await action_version(api, base_url, headers, action_id)
    if row is None:
        return False, await _unresolved(api, base_url, headers, action_id, err or "no answer")
    if bool(row.get("payload_revoked")) == revoke:
        if revoke:
            return True, f"already revoked ({_version(row)}; {_reason(row)}). Nothing was written."
        return True, f"not revoked ({_version(row)}): nothing to lift. Nothing was written."

    _, err = await api(
        base_url,
        headers,
        "post" if revoke else "delete",
        f"/api/payloads/{row['payload_id']}/revocation",
        "revoke payload version" if revoke else "lift payload revocation",
        tenant_id=tenant_id,
        **({"json": {"payload_revocation_reason": reason}} if revoke else {}),
    )
    if err:
        if not revoke and row.get("payload_revoked_by_catalogue"):
            return False, (
                f"still revoked: the Filigran catalogue revoked it, and a tenant cannot lift that. OpenAEV answered: {err}"
            )
        return False, f"failed: {_with_capability_hint(err)}"

    stored, err = await action_version(api, base_url, headers, action_id)
    verb = "revoked" if revoke else "revocation lifted"
    if stored is None:
        return False, f"unverified: OpenAEV accepted the change, but the read-back failed ({err})."
    if bool(stored.get("payload_revoked")) != revoke:
        state = "not revoked" if revoke else "still revoked"
        return False, f"failed: OpenAEV accepted the change, but the version reads back {state} ({_version(stored)})."
    if not revoke:
        return True, f"{verb}, read back ({_version(stored)}): OpenAEV can run it again."

    usages, err = await _read(
        api, base_url, headers, f"/api/threat_arsenals/{action_id}/usages", "read threat arsenal action usages"
    )
    left = f"Its usages could not be read ({err})." if err else usages_answer(action_id, usages)
    return True, (
        f"{verb}, read back ({_version(stored)}; {_reason(stored)}). OpenAEV no longer runs it; "
        f"other versions of the payload are unchanged.\n{left}"
    )


async def change_revocation(
    api: Api,
    base_url: str,
    headers: Any,
    tenant_id: str,
    action_ids: Sequence[str],
    reason: str = "",
    *,
    revoke: bool,
) -> str:
    """Revoke, or lift the revocation of, each action; one result per action.

    One at a time, and a failure never stops the next one.
    """
    results = [
        (
            action_id,
            *await _change_one(api, base_url, headers, tenant_id, action_id, reason, revoke=revoke),
        )
        for action_id in action_ids
    ]
    done = sum(1 for _, ok, _ in results if ok)
    name = REVOKE if revoke else LIFT
    lines = [f"{name}: {done} of {len(results)} action(s) done, {len(results) - done} not done."]
    lines += [f"- {action_id}: {outcome}" for action_id, _, outcome in results]
    return "\n".join(lines)
