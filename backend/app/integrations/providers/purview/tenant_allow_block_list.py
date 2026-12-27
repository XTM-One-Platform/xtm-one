"""Microsoft Defender for Office 365 Tenant Allow/Block List - sender blocks.

Microsoft Graph has no endpoint for the Tenant Allow/Block List, so this module
runs the Exchange Online cmdlets (``Get-``, ``New-`` and
``Remove-TenantAllowBlockListItems`` with ``-ListType Sender``) through the
Exchange Online admin API ``InvokeCommand``. That API takes app-only
credentials: the app registration needs the ``Exchange.ManageAsApp``
application permission (Office 365 Exchange Online) and its service principal
the least-privilege Exchange role Tenant AllowBlockList Manager.

Only sender blocks are written: an allow entry would let mail through the
filters, which is not a remediation step. Every block carries an expiry
(default 30 days); an entry that never expires is written only when asked
explicitly.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import PurviewClient, dt, trunc

SRC = "integration:purview"

DEFAULT_EXPIRY_DAYS = 30
MAX_EXPIRY_DAYS = 90

# An address (local@domain) or a bare domain; no wildcard, no display name.
_SENDER_RE = re.compile(
    r"^(?:[A-Za-z0-9._%+-]+@)?"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)


def _sender_error(sender: str) -> str | None:
    if not sender:
        return "Error: sender is required (an email address or a domain)."
    if not _SENDER_RE.match(sender):
        return (
            f"Error: '{sender}' is not an email address or a domain. Give one "
            "sender such as phisher@example.com or example.com."
        )
    return None


def _fmt_entry(e: dict[str, Any]) -> str:
    expiry = e.get("ExpirationDate")
    return (
        f"- {e.get('Value', '?')} | action: {e.get('Action', '?')} | "
        f"expires: {dt(expiry) if expiry else 'never'}\n"
        f"  id: {e.get('Identity') or e.get('Id', '?')} | "
        f"modified: {dt(e.get('LastModifiedDateTime'))} | "
        f"notes: {trunc(e.get('Notes'), 160) or '-'}"
    )


def register(client: PurviewClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def manage_tenant_allow_block_list(
        action: str,
        sender: str = "",
        expiry_days: int = DEFAULT_EXPIRY_DAYS,
        never_expire: bool = False,
        notes: str = "",
    ) -> str:
        sender = (sender or "").strip().lower()
        if action == "list":
            rows, err = await client.exchange_invoke(
                "Get-TenantAllowBlockListItems",
                {"ListType": "Sender", "Block": True},
                "list blocked senders",
            )
            if err:
                return err
            if sender:
                rows = [r for r in rows if str(r.get("Value", "")).lower() == sender]
            if not rows:
                return "No blocked sender entry found."
            return f"{len(rows)} blocked sender entry(ies):\n" + "\n".join(_fmt_entry(r) for r in rows)
        if action == "block_sender":
            error = _sender_error(sender)
            if error:
                return error
            params: dict[str, Any] = {
                "ListType": "Sender",
                "Block": True,
                "Entries": [sender],
            }
            if never_expire:
                params["NoExpiration"] = True
                expiry_text = "never expires"
            else:
                if not 1 <= expiry_days <= MAX_EXPIRY_DAYS:
                    return (
                        f"Error: expiry_days must be between 1 and "
                        f"{MAX_EXPIRY_DAYS}; set never_expire true for an entry "
                        "that never expires."
                    )
                expiry = datetime.now(UTC) + timedelta(days=expiry_days)
                params["ExpirationDate"] = expiry.strftime("%Y-%m-%dT%H:%M:%SZ")
                expiry_text = f"expires {params['ExpirationDate']}"
            if notes:
                params["Notes"] = notes[:500]
            rows, err = await client.exchange_invoke("New-TenantAllowBlockListItems", params, "block sender")
            if err:
                return err
            entry_id = (rows[0].get("Identity") or rows[0].get("Id")) if rows else None
            return (
                f"Blocked sender {sender} on the Tenant Allow/Block List "
                f"({expiry_text}). Entry id: {entry_id or 'not returned'}."
            )
        if action == "remove":
            error = _sender_error(sender)
            if error:
                return error
            _, err = await client.exchange_invoke(
                "Remove-TenantAllowBlockListItems",
                {"ListType": "Sender", "Entries": [sender]},
                "remove blocked sender",
            )
            return err or f"Removed sender {sender} from the Tenant Allow/Block List."
        return "Error: unknown action. Valid actions: list, block_sender, remove."

    executor.register("manage_tenant_allow_block_list", manage_tenant_allow_block_list)

    return [
        ToolDefinition(
            name="manage_tenant_allow_block_list",
            effects=Effects.CHANGES,
            description=(
                "Block senders on the Microsoft Defender for Office 365 Tenant "
                "Allow/Block List. action is one of: 'list' (blocked senders, "
                "optionally one sender), 'block_sender' (block an email address "
                "or a whole domain, with an expiry: expiry_days, default 30, or "
                "never_expire true), or 'remove' (delete the sender's entry). "
                "Needs an app-only integration with Exchange.ManageAsApp and the "
                "Exchange role Tenant AllowBlockList Manager."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "block_sender", "remove"],
                    },
                    "sender": {
                        "type": "string",
                        "description": "An email address or a domain, e.g. example.com.",
                    },
                    "expiry_days": {
                        "type": "integer",
                        "default": DEFAULT_EXPIRY_DAYS,
                        "description": f"block_sender: days until the entry expires (1 to {MAX_EXPIRY_DAYS}).",
                    },
                    "never_expire": {
                        "type": "boolean",
                        "description": "block_sender: an entry that never expires; explicit only.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "block_sender: why the sender is blocked (case, message).",
                    },
                },
                "required": ["action"],
            },
            source=SRC,
            priority=2,
        ),
    ]
