# SPDX-License-Identifier: Apache-2.0

"""HubSpot marketing email tools: read, copy, edit the draft, publish.

A change goes to the email's draft (``/draft``), never to what is live: a
published email goes on being sent as it is until its draft is published.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.providers.hubspot_definition import (
    DefinitionChangeError,
    StoredObjects,
    body_of,
    given,
    keep_definition,
    refuse,
    refuse_kept,
    tool,
)
from app.integrations.providers.hubspot_email_model import (
    OPERATIONS,
    Email,
    apply_operations,
    describe_email,
    differences,
    pending_changes,
    update_body,
)
from app.llm.base import FileRef
from app.tools.base import ToolDefinition, ToolResult
from app.tools.effects import Effects

_EMAIL_LINK_RE = re.compile(r"/(?:edit|details|content)/(?:\d+/)*(\d{6,})(?![\d-])", re.IGNORECASE)
_NO_ID = "Error: pass email_id: a marketing email id (list_hubspot_campaigns gives it) or its HubSpot link."
#: Types HubSpot sends to their recipients when they are published; the others wait for a trigger.
_SENT_BY_A_TRIGGER = ("AUTOMATED", "SINGLE_SEND", "MARKETING_SINGLE_SEND", "SMTP", "FOLLOWUP", "OPTIN", "MEMBERSHIP")


def email_id_of(value: Any) -> str:
    """The email id *value* is or links to, else ``""``."""
    text = str(value or "").strip()
    if text.isdigit():
        return text
    found = _EMAIL_LINK_RE.findall(text)
    return found[-1] if found else ""


def _publishing(email: Mapping[str, Any]) -> str:
    """What publishing *email* does, in words."""
    if str(email.get("type") or "").startswith(_SENT_BY_A_TRIGGER):
        return "Publishing puts this version live: what sends the email (a workflow, a form) sends it from then on."
    to = email.get("to") or {}
    lists = (to.get("contactIlsLists") or to.get("contactLists") or {}).get("include") or []
    people = (to.get("contactIds") or {}).get("include") or []
    when = (
        f"at {email.get('publishDate')} if that is still ahead, else at once" if email.get("publishDate") else "at once"
    )
    return (
        f"Publishing SENDS this email to its recipients, {when}: lists {', '.join(map(str, lists)) or 'none'}, "
        f"{len(people)} contacts named one by one."
    )


class HubSpotEmails(StoredObjects):
    """The marketing email tools of one toolbox."""

    what = "marketing email"
    path = "/marketing/v3/emails"
    scopes = (
        "content, or in an app with HubSpot's finer scopes marketing.email.read to read and marketing.email.write to "
        "change"
    )

    async def _draft(self, client: httpx.AsyncClient, email_id: str) -> tuple[Email, str]:
        """The draft, or the live email when it has none (HubSpot answers so itself)."""
        return await self._get(client, email_id, "/draft")

    async def get_hubspot_marketing_email(
        self, email_id: str, version: str = "live", definition: bool = False
    ) -> ToolResult:
        """One email in full."""
        found = email_id_of(email_id)
        if not found:
            return refuse(_NO_ID)
        if version not in ("live", "draft"):
            return refuse("Error: version is 'live' or 'draft'.")
        async with egress_client(timeout=60) as client:
            live, err = await self._get(client, found)
            if err:
                return refuse(err)
            draft, unread = await self._draft(client, found)
            if unread and version == "draft":
                return refuse(unread)
            pending = [] if unread else pending_changes(live, draft)
            email = draft if version == "draft" else live
            lines = [describe_email(email)]
            if unread:
                lines.append(f"Note: its draft was not read ({' '.join(unread.split())[:300]}).")
            elif pending:
                lines += ["Its draft differs from what is live (live -> draft):", *pending]
            lines += await self._uses(client, found)
        if definition:
            lines.append(f"Definition ({version}):\n{json.dumps(email, ensure_ascii=False, indent=2)}")
        return ToolResult(tool_call_id="", content="\n".join(lines))

    async def _write(self, client: httpx.AsyncClient, before: Email, changed: Email) -> tuple[list[str], str]:
        """Write *changed* on the draft: what changed as read back, or an error."""
        found = str(before["id"])
        resp, failed = await self._call(
            client,
            "patch",
            f"/{found}/draft",
            f"update the draft of marketing email {found}",
            json=update_body(before, changed),
        )
        if failed:
            end = (
                "Whether the change was applied is unknown: read the draft before trying again."
                if self._unknown(resp)
                else "Nothing was changed."
            )
            return [], f"{self._explain(resp, failed, found)} {end}"
        after, err = await self._draft(client, found)
        if err:
            return [], f"HubSpot accepted the change to the draft of {found}, but it could not be read back: {err}"
        lines = ["What changed, read back from HubSpot:"]
        lines += differences(before, after) or ["- nothing: HubSpot kept the draft as it was"]
        other = differences(changed, after)
        if other:
            lines += ["HubSpot stored this differently from what was asked:", *other]
        return lines, ""

    @staticmethod
    def _plain_text(changed: Mapping[str, Any], operations: list[Any]) -> list[str]:
        """A warning when the email's own plain text version still holds a replaced text."""
        plain = str((changed.get("content") or {}).get("plainTextVersion") or "")
        left = [str(op.get("find")) for op in operations if op.get("op") == "replace" and str(op.get("find")) in plain]
        if not left:
            return []
        return [f"Its plain text version still holds {', '.join(repr(t) for t in left)}: change that one in HubSpot."]

    async def update_hubspot_marketing_email(
        self, email_id: str, operations: Any, updated_at: str = "", preview: bool = False
    ) -> ToolResult:
        """Apply *operations* to the draft of an email and answer with what changed."""
        found = email_id_of(email_id)
        if not found:
            return refuse(_NO_ID)
        async with egress_client(timeout=60) as client:
            before, err = await self._draft(client, found)
            err = err or self._moved(before, updated_at)
            if err:
                return refuse(err)
            try:
                asked = given(operations, list, "operations")
                changed = apply_operations(before, asked)
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was changed.")
            title = f"the draft of marketing email {found} '{changed.get('name') or ''}'"
            if not update_body(before, changed):
                return ToolResult(tool_call_id="", content=f"Nothing to change: {title} is already so.")
            notes = self._plain_text(changed, asked)
            if preview:
                lines = [f"Preview of {title}. Nothing was written.", *differences(before, changed), *notes]
                lines += await self._uses(client, found)
                lines.append(
                    f"To apply it, send the same operations with updated_at {before.get('updatedAt')}. What is live "
                    "stays as it is until the draft is published."
                )
                return ToolResult(tool_call_id="", content="\n".join(lines))
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            lines, err = await self._write(client, before, changed)
        if err:
            return refuse_kept(err, kept, ref)
        lines = [f"Updated {title}. What is live is unchanged until the draft is published.", *lines, *notes, kept]
        return ToolResult(tool_call_id="", content="\n".join(lines), files=[ref])

    async def _keep(self, email: Email) -> tuple[FileRef | None, str, str]:
        stamp = re.sub(r"\D", "", str(email.get("updatedAt") or ""))[:14]
        return await keep_definition(self._persist, email, f"hubspot-email-{email.get('id')}-{stamp}.json")

    async def copy_hubspot_marketing_email(
        self, email_id: str, name: str = "", operations: Any = None, preview: bool = False
    ) -> ToolResult:
        """Copy an email as a new draft, then change the copy."""
        found = email_id_of(email_id)
        if not found:
            return refuse(_NO_ID)
        async with egress_client(timeout=60) as client:
            source, err = await self._get(client, found)
            if err:
                return refuse(err)
            named = str(name or "").strip() or f"Copy of {source.get('name') or found}"
            try:
                asked = given(operations, list, "operations")
                wanted = apply_operations(source, asked) if asked else source
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was created.")
            if preview:
                lines = [f"Preview. Nothing was created. '{named}' would be a copy of marketing email {found}"]
                lines[0] += ", changed so:" if asked else "."
                return ToolResult(
                    tool_call_id="", content="\n".join([*lines, *(differences(source, wanted) if asked else [])])
                )
            resp, failed = await self._call(
                client, "post", "/clone", f"copy marketing email {found}", json={"id": found, "cloneName": named}
            )
            if failed:
                unknown = "Whether it was copied is unknown: list_hubspot_campaigns tells."
                end = unknown if self._unknown(resp) else "Nothing was created."
                return refuse(f"{self._explain(resp, failed, found)} {end}")
            created = str(body_of(resp).get("id") or "")
            if not created:
                return refuse(
                    "Error: HubSpot accepted the copy without giving its id: list_hubspot_campaigns tells it."
                )
            done = f"Created marketing email {created} '{named}', a copy of {found}, not published."
            copied, err = await self._draft(client, created)
            changes: list[str] = []
            if asked and not err:
                try:
                    changes, err = await self._write(client, copied, apply_operations(copied, asked))
                except DefinitionChangeError as exc:
                    err = f"Error: {exc}"
            if err:
                return refuse(f"{done} The copy was not changed or not read back: {err}")
            final, err = await self._draft(client, created) if asked else (copied, "")
        shown = [describe_email(final)] if not err else [f"It could not be read back: {err}"]
        return ToolResult(tool_call_id="", content="\n".join([done, *changes, *shown]))

    async def publish_hubspot_marketing_email(
        self, email_id: str, updated_at: str = "", preview: bool = False
    ) -> ToolResult:
        """Publish the draft of an email."""
        found = email_id_of(email_id)
        if not found:
            return refuse(_NO_ID)
        async with egress_client(timeout=60) as client:
            live, err = await self._get(client, found)
            draft, unread = await self._draft(client, found) if not err else ({}, "")
            err = err or unread or self._moved(draft, updated_at)
            if err:
                return refuse(err)
            title = f"marketing email {found} '{draft.get('name') or ''}'"
            effect = _publishing(draft)
            if preview:
                pending = pending_changes(live, draft)
                lines = [f"Preview: {title} would be published. Nothing was written. {effect}"]
                if pending:
                    lines += ["Changes that go live (live -> draft):", *pending]
                else:
                    lines.append("The draft holds no change from what is live.")
                lines += await self._uses(client, found)
                lines.append(f"To publish it, call again with updated_at {draft.get('updatedAt')}.")
                return ToolResult(tool_call_id="", content="\n".join(lines))
            resp, failed = await self._call(client, "post", f"/{found}/publish", f"publish marketing email {found}")
            if failed and self._unknown(resp):
                return refuse(
                    f"{self._explain(resp, failed, found)} Whether it was published is unknown: read it again."
                )
            if failed:
                return refuse(
                    f"{self._explain(resp, failed, found)} It was not published and its draft is kept. Publishing "
                    "through HubSpot's API needs Marketing Hub Enterprise or the transactional email add-on, and the "
                    "scope marketing-email or transactional-email. Without them, publish it in HubSpot."
                )
            after, err = await self._get(client, found)
        if err:
            return ToolResult(tool_call_id="", content=f"HubSpot accepted publishing {title}. Not read back: {err}")
        state = f"state {after.get('state')}, published {after.get('publishedAt') or 'not yet'}"
        return ToolResult(tool_call_id="", content=f"HubSpot accepted publishing {title}: {state}. {effect}")

    def handlers(self) -> dict[str, Callable[..., Awaitable[Any]]]:
        return {
            "get_hubspot_marketing_email": self.get_hubspot_marketing_email,
            "copy_hubspot_marketing_email": self.copy_hubspot_marketing_email,
            "update_hubspot_marketing_email": self.update_hubspot_marketing_email,
            "publish_hubspot_marketing_email": self.publish_hubspot_marketing_email,
        }


# ── Definitions ─────────────────────────────────────────────────────────────

_ID = {"type": "string", "description": "Marketing email id or HubSpot link"}
_UPDATED = {
    "type": "string",
    "description": "The draft's updated time when read (refused if it changed since)",
    "default": "",
}
_OPERATIONS: dict[str, Any] = {
    "type": "array",
    "description": (
        "Changes, applied in order. replace {find, replace, in, all}: exact text of the subject, preview text or body "
        "HTML, links and tokens included; it must be there once unless all. set_text {in, value}: the whole subject or "
        "preview_text. change_settings {set, unset}, e.g. set {'name': 'Trial', 'from/fromName': 'Team'}."
    ),
    "items": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(OPERATIONS)},
            "find": {"type": "string"},
            "replace": {"type": "string"},
            "in": {"type": "string", "enum": ["", "subject", "preview_text", "body"]},
            "all": {"type": "boolean", "description": "Replace every occurrence"},
            "value": {"type": "string"},
            "set": {"type": "object", "description": "Path (keys joined by /) to value"},
            "unset": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["op"],
    },
}


def email_definitions(source: str) -> list[ToolDefinition]:
    """The marketing email tools' definitions (``hubspot.build_tools`` adds their scopes)."""
    preview = {"type": "boolean", "description": "Show the result, write nothing", "default": False}
    return [
        tool(
            source,
            "get_hubspot_marketing_email",
            Effects.READ,
            "Read a HubSpot marketing email in full: subject, preview text, sender, body as text, personalisation "
            "tokens, state, workflows that send it, and what its draft changes. definition=true adds the exact JSON.",
            {
                "email_id": _ID,
                "version": {"type": "string", "enum": ["live", "draft"], "default": "live"},
                "definition": {"type": "boolean", "default": False},
            },
            ["email_id"],
        ),
        tool(
            source,
            "copy_hubspot_marketing_email",
            Effects.ADDS,
            "Copy a HubSpot marketing email as a new, unpublished one. operations (see update_hubspot_marketing_email) "
            "then change the copy.",
            {
                "email_id": _ID,
                "name": {"type": "string", "default": ""},
                "operations": {"type": "array", "items": {"type": "object"}},
                "preview": preview,
            },
            ["email_id"],
        ),
        tool(
            source,
            "update_hubspot_marketing_email",
            Effects.CHANGES,
            "Change the draft of a HubSpot marketing email by exact replacements; the rest stays as it is, and what is "
            "live is unchanged until publish_hubspot_marketing_email. The previous draft is kept as a file and the "
            "difference is returned. The preview names the workflows that send it.",
            {"email_id": _ID, "operations": _OPERATIONS, "updated_at": _UPDATED, "preview": preview},
            ["email_id", "operations"],
        ),
        tool(
            source,
            "publish_hubspot_marketing_email",
            Effects.SENDS,
            "Publish the draft of a HubSpot marketing email. An automated email goes live; a regular one is SENT to "
            "its recipients. Preview first. HubSpot allows it with Marketing Hub Enterprise or the transactional email "
            "add-on only.",
            {"email_id": _ID, "updated_at": _UPDATED, "preview": preview},
            ["email_id"],
        ),
    ]
