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

"""The DocuSign envelope events: their poll (the fallback of DocuSign Connect), credential and filter."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.core.security import decrypt_value
from app.integrations.poll_adapter import CredentialRequest, PollAdapter, PollRequest
from app.integrations.providers import docusign
from app.models.assignment import Assignment
from app.services.event_poll_pages import (
    CURSOR_TTL_SECONDS,
    log_page_cut,
    note_backlog,
    oldest_page,
    seed_from_now,
)
from app.services.integration_event_filters import address_of, addresses_of, matches_sender, strings_of
from app.services.vault import reveal_field, reveal_json_field

logger = logging.getLogger(__name__)

_DOCUSIGN_PAGE = 50


async def _poll_docusign_envelopes(token: str, event_type: str, wf: Assignment, redis: Redis) -> list[dict]:
    """Poll the DocuSign envelopes whose status changed since the last check.

    Reads ``GET /envelopes?from_date=<cursor>`` oldest first with the
    recipients, and turns each envelope into the events of *event_type* it
    carries (``docusign.envelope_events``). DocuSign's ``from_date`` is
    inclusive: the envelope at the cursor comes back and the seen set skips it.
    The first poll starts from now.
    """
    cursor_key = f"event_cursor:{wf.id}"
    since = await redis.get(cursor_key)
    if not since:
        return await seed_from_now(redis, cursor_key)
    since = since.decode() if isinstance(since, bytes) else str(since)
    envelopes, environment, err = await docusign.list_envelope_changes(token, since, _DOCUSIGN_PAGE + 1)
    if err:
        logger.warning("DocuSign envelope poll failed for assignment %s: %s", wf.id, err.splitlines()[0][:300])
        return []

    def changed(envelope: dict) -> datetime:
        return docusign.event_instant(docusign.envelope_changed_at(envelope))

    envelopes.sort(key=lambda e: (changed(e), str(e.get("envelopeId", ""))))
    page = oldest_page(envelopes, changed, _DOCUSIGN_PAGE)
    log_page_cut(wf, "DocuSign", page)
    await note_backlog(redis, wf, "DocuSign", page.more)
    if page.cursor is not None and docusign.envelope_changed_at(page.cursor):
        await redis.set(cursor_key, docusign.envelope_changed_at(page.cursor), ex=CURSOR_TTL_SECONDS)
    events: list[dict] = []
    for envelope in page.items:
        events.extend(docusign.envelope_events(envelope, event_type, since=since, environment=environment))
    return events


async def _poll(request: PollRequest) -> list[dict[str, Any]]:
    return await _poll_docusign_envelopes(request.credential, request.event, request.assignment, request.redis)


async def _credential(request: CredentialRequest) -> str | None:
    """The compound credential the tools run on (``docusign.compound_credential``).

    The environment and the account ride with the OAuth token, and the JWT
    Grant mode stores no access token at all, only the RSA key it mints one with.
    """
    integration = request.integration
    try:
        extra = await reveal_json_field(integration, "extra_config_enc") if integration.extra_config_enc else {}
    except Exception as exc:
        logger.warning("Cannot read the DocuSign configuration of integration %s: %r", integration.id, exc)
        return None
    extra = extra if isinstance(extra, dict) else {}
    if integration.auth_type == "oauth":
        access_token = request.access_token()
        return docusign.compound_credential(access_token, extra, jwt_grant=False) if access_token is not None else None
    return (
        docusign.compound_credential(
            (await reveal_field(integration, "api_key_enc")) or "",
            extra,
            jwt_grant=True,
            integration_key=decrypt_value(integration.client_id_enc) if integration.client_id_enc else "",
        )
        or None
    )


def _filter_reason(event: str, payload: Mapping[str, Any], filter_config: Mapping[str, Any]) -> str | None:
    envelopes = {e.casefold() for e in strings_of(filter_config.get("envelope_ids"))}
    if envelopes and str(payload.get("envelope_id") or "").casefold() not in envelopes:
        return "envelope is not in envelope_ids"
    wanted_signers = strings_of(filter_config.get("signer_emails"))
    if wanted_signers:
        if event == "recipient_completed":
            signers = addresses_of([payload.get("signer_email") or ""])
        else:
            signers = addresses_of(payload.get("signer_emails") or [])
        if not any(matches_sender(s, entry) for s in signers for entry in wanted_signers):
            return "no signer is in signer_emails"
    senders = strings_of(filter_config.get("sender_emails"))
    if senders:
        sender = address_of(payload.get("sender_email"))
        if not any(matches_sender(sender, entry) for entry in senders):
            return "sender is not in sender_emails"
    subjects = strings_of(filter_config.get("subject_contains"))
    if subjects:
        subject = str(payload.get("subject") or "").casefold()
        if not any(needle.casefold() in subject for needle in subjects):
            return "subject does not contain a subject_contains value"
    return None


ADAPTER = PollAdapter(
    # DocuSign asks integrations not to poll envelope changes more often than every 15 minutes.
    intervals=dict.fromkeys(docusign.ENVELOPE_EVENTS, 900),
    polls=dict.fromkeys(docusign.ENVELOPE_EVENTS, _poll),
    credential=_credential,
    event_filters=dict.fromkeys(docusign.ENVELOPE_EVENTS, _filter_reason),
    exclusive_events=frozenset(docusign.ENVELOPE_EVENTS),
)
