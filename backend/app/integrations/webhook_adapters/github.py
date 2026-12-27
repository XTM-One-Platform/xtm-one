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

"""The deliveries of GitHub, a GitHub App's included."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.security import verify_github_signature
from app.integrations.webhook_adapter import (
    EventKeyReader,
    InstallationRules,
    SelfEcho,
    SignatureScheme,
    WebhookAdapter,
    refuse,
)

if TYPE_CHECKING:
    from starlette.datastructures import Headers
    from starlette.requests import Request

_SIGNATURE_HEADER = "X-Hub-Signature-256"
_EVENT_HEADER = "X-GitHub-Event"


def _verify(body: bytes, secret: str, request: Request) -> None:
    if not verify_github_signature(body, secret, request.headers.get(_SIGNATURE_HEADER, "")):
        refuse("Invalid GitHub signature")


def _names_event(headers: Headers) -> bool:
    return bool(headers.get(_EVENT_HEADER))


def _event_key(headers: Headers, payload: dict[str, Any]) -> str:
    """The event and its action (``issues.closed``), the event alone when it has none (``push``)."""
    event, action = headers.get(_EVENT_HEADER, ""), payload.get("action", "")
    return f"{event}.{action}" if action else event


def _direct_event_key(headers: Headers, payload: Any) -> str:
    action = payload.get("action", "") if isinstance(payload, dict) else ""
    return f"{headers.get(_EVENT_HEADER, '')}.{action}"


def _recorded_installations(config: object) -> frozenset[str] | None:
    if config is None:
        return None
    if not isinstance(config, dict):
        return frozenset()
    entries = config.get("installations")
    if entries is not None and not isinstance(entries, list):
        return frozenset()
    ids = {str(entry.get("id")) for entry in entries or [] if isinstance(entry, dict) and entry.get("id")}
    if config.get("installation_id"):
        ids.add(str(config["installation_id"]))
    return frozenset(ids) or None


def _named_installation(payload: Mapping[str, Any]) -> str | None:
    installation = payload.get("installation")
    if isinstance(installation, dict) and installation.get("id") is not None:
        return str(installation["id"])
    return None


def _changes_visibility(event_key: str) -> bool:
    from app.services.github_token_installations import changes_installation_visibility

    return changes_installation_visibility(event_key)


async def _note_change(installation_id: str) -> None:
    from app.services.github_token_installations import note_installation_change

    await note_installation_change(installation_id)


async def _reach(rows: list[Any], installation_id: str) -> dict[str, bool]:
    """From the cached answers alone: GitHub is never asked here, what is missing is learnt in the background."""
    from app.services import github_token_installations

    candidates = [github_token_installations.token_candidate(*row) for row in rows]
    return await github_token_installations.installation_reach(candidates, installation_id)


def _echo_target(payload: dict[str, Any]) -> tuple[str, int] | None:
    from app.services.github_echo import extract_github_target

    return extract_github_target(payload)


async def _written_by_us(integration_id: str, target: tuple[str, int]) -> bool:
    from app.services.github_echo import was_self_action

    return await was_self_action(integration_id, target[0], target[1])


ADAPTER = WebhookAdapter(
    precedence=20,
    signature=SignatureScheme(
        claims=lambda headers: bool(headers.get(_SIGNATURE_HEADER)), verify=_verify, on_assignment_url=True
    ),
    event_key=EventKeyReader(
        claims=lambda headers, _payload: _names_event(headers), read=_event_key, on_direct_url=False
    ),
    direct_event_key=EventKeyReader(claims=lambda headers, _payload: _names_event(headers), read=_direct_event_key),
    names_event=_names_event,
    # GitHub's own redelivery of a payload carries a fresh id: it is meant to run again.
    delivery_header="X-GitHub-Delivery",
    installations=InstallationRules(
        recorded=_recorded_installations,
        named=_named_installation,
        changes_visibility=_changes_visibility,
        note_change=_note_change,
        reach=_reach,
    ),
    self_echo=SelfEcho(target=_echo_target, written_by_us=_written_by_us),
)
