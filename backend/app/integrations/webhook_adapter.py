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

"""How each provider's event deliveries read, whichever way they arrive.

The webhook receivers and the dispatcher serve every provider and name none. A
provider whose deliveries need more than the shared rules says so in
``integrations/webhook_adapters/<provider>.py``; one without a module there
gets the shared rules alone. Light on purpose: an adapter imports no model and
no service at module level, a behaviour imports what it needs when it is called.

Facts another registry already holds stay there: the enriched facts of an event
(``event_enrichment``), a pull request event (``pull_request_events``).
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from fastapi import HTTPException

from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.datastructures import Headers
    from starlette.requests import Request

    from app.services.ctem.sources.signal_source_admission import SourceFacts

#: The header any sender may carry the webhook secret in, verbatim.
SHARED_TOKEN_HEADER = "X-Webhook-Token"  # noqa: S105 - a header name, not a secret

#: Longest entity id a run is keyed by; a longer one keys nothing.
_ENTITY_ID_MAX_CHARS = 200


def refuse(detail: str) -> NoReturn:
    """Refuse a delivery that does not prove it comes from its provider (401)."""
    raise HTTPException(status_code=401, detail=detail)


@dataclass(frozen=True)
class SignatureScheme:
    """How a provider signs a delivery with the webhook secret."""

    #: Whether these headers carry the provider's signature.
    claims: Callable[[Headers], bool]
    #: ``(body, secret, request)``: refuses (:func:`refuse`) a signature that does not match.
    verify: Callable[[bytes, str, Request], None]
    #: Whether the URL of one assignment reads it too.
    on_assignment_url: bool = False
    #: The refusal when the stored secret cannot be used, for a provider reading its own
    #: (:attr:`WebhookAdapter.webhook_secret`).
    unusable_refusal: str = "Invalid webhook signature"


@dataclass(frozen=True)
class TokenHeader:
    """The provider's own header carrying the webhook secret verbatim."""

    name: str
    refusal: str


@dataclass(frozen=True)
class ClientSecretSignature:
    """A signature made with the OAuth app's client secret, required on the provider's own URL."""

    header: str
    #: ``(body, client secret, signature)``.
    verify: Callable[[bytes, str, str], bool]
    refusal: str


@dataclass(frozen=True)
class EventKeyReader:
    """How the event key a trigger selects is read from the provider's deliveries."""

    #: Whether the delivery is the provider's, from its headers and its body.
    claims: Callable[[Headers, Any], bool]
    read: Callable[[Headers, Any], Any]
    #: Whether the URLs of an assignment and of an agent read the same key.
    on_direct_url: bool = True


@dataclass(frozen=True)
class BatchEvent:
    """One event of a delivery that carries several."""

    event_key: str
    object_type: str
    object_id: str
    #: What the run's payload gains besides the event itself.
    facts: dict[str, Any]


@dataclass(frozen=True)
class EventBatch:
    """A provider that delivers a JSON array of events: each is matched and run on its own."""

    read: Callable[[dict[str, Any]], BatchEvent]
    #: The key of ``filter.scope`` a trigger narrows the object types under.
    object_scope: str


@dataclass(frozen=True)
class InstallationRules:
    """An app whose deliveries belong to one installation: only an integration that sees it receives them."""

    #: The installations a decrypted configuration records: ``None`` when it records
    #: none, an empty set when it cannot be read (no named installation matches it).
    recorded: Callable[[object], frozenset[str] | None]
    #: The installation a delivery names.
    named: Callable[[Mapping[str, Any]], str | None]
    #: Whether an event can change who sees its installation.
    changes_visibility: Callable[[str], bool]
    note_change: Callable[[str], Awaitable[None]]
    #: ``(rows of webhooks._token_row_columns, installation)``: whether each integration's own token sees it.
    reach: Callable[[list[Any], str], Awaitable[dict[str, bool]]]


@dataclass(frozen=True)
class SelfEcho:
    """How a delivery caused by the agent's own write is told apart."""

    #: The object the delivery is about, ``None`` when it is about none.
    target: Callable[[dict[str, Any]], tuple[str, int] | None]
    #: ``(integration id, target)``.
    written_by_us: Callable[[str, tuple[str, int]], Awaitable[bool]]


@dataclass(frozen=True)
class WebhookDelivery:
    """A delivery to an integration's URL, as its provider's own check or receiver reads it."""

    integration_id: str
    request: Request
    body: bytes
    #: The parsed body; ``None`` for a check that runs before it is parsed.
    payload: object
    #: Names the delivery in a log line.
    context: str
    #: The integration's decrypted configuration; an unreadable one refuses the delivery.
    config: Callable[[], dict[str, Any]]
    #: The reading :attr:`config` is made of, for a configuration read again under a lock.
    #: Raises ``ValueError`` on an unreadable one.
    decrypt_webhook_config: Callable[[str | None], dict[str, Any]]


@dataclass(frozen=True)
class AssignmentDelivery:
    """A normalized delivery to the URL of one assignment."""

    event_key: str
    payload: dict[str, Any]
    integration_id: str
    assignment_id: str
    #: Verified against a configured webhook secret.
    verified: bool


@dataclass(frozen=True)
class OccurrenceRules:
    """An event delivered again for the same occurrence runs once per assignment."""

    #: ``(already delivered, the claim to give back when no run starts)``.
    claim: Callable[[AssignmentDelivery], Awaitable[tuple[bool, str | None]]]
    release: Callable[[str | None], Awaitable[None]]


@dataclass(frozen=True)
class WebhookAdapter:
    """What the generic layers read of one provider's deliveries. Every default is the shared rule."""

    #: Which provider answers first when a delivery carries the marks of several
    #: (lowest first; ``tests/test_webhook_provider_rules.py`` pins the order).
    precedence: int = 1000

    # Authentication
    signature: SignatureScheme | None = None
    token: TokenHeader | None = None
    client_secret_signature: ClientSecretSignature | None = None
    #: The secret its signature is made with, read from the integration's
    #: configuration, in place of ``webhook_secret``. Raises ``UnusableSecretError``.
    webhook_secret: Callable[[Mapping[str, Any]], str | None] | None = None
    #: The key of the configuration that secret is stored under.
    webhook_secret_key: str = "webhook_secret"  # noqa: S105 - a key name, not a secret
    #: A check of its own a delivery passes first, on the integration's URL and on
    #: the URL of one assignment. It refuses when nothing is configured.
    gate: Callable[[WebhookDelivery], None] | None = None
    assignment_gate: Callable[[WebhookDelivery], None] | None = None
    #: Headers, lower case, carrying a secret or a signature: never stored with a run.
    secret_headers: tuple[str, ...] = ()
    #: The authentication headers, lower case, a refused delivery to an
    #: assignment's URL is recorded with (their names, never a value).
    refusal_headers: tuple[str, ...] = ()

    # Reading
    #: Receives a delivery to the integration's URL whole: verified, deduplicated and dispatched.
    receive: Callable[[WebhookDelivery], Awaitable[dict[str, Any]]] | None = None
    event_key: EventKeyReader | None = None
    #: The key on the URLs of an assignment and of an agent when it is not the same, read last.
    direct_event_key: EventKeyReader | None = None
    batch: EventBatch | None = None
    #: The header naming a delivery, the same on each retry of it.
    delivery_header: str = ""
    #: The same, read from the body.
    delivery_id: Callable[[Mapping[str, Any]], str | None] | None = None
    #: Writes the event's facts into the payload; answers its event key when the delivery names one.
    normalize: Callable[[dict[str, Any]], str | None] | None = None
    #: The event type :attr:`normalize` wrote, ``None`` when the payload carries none.
    normalized_event_type: Callable[[object], object] | None = None
    #: Whether these headers name the event, so that a trigger's selection holds on
    #: the URL of one assignment too.
    names_event: Callable[[Headers], bool] | None = None
    #: ``(event, entity id)`` of the one entity a normalized delivery is about,
    #: ``None`` when it names none or several.
    pushed_entity: Callable[[Mapping[str, Any]], tuple[str, str] | None] | None = None

    # Routing
    #: Whether the provider has one app, set by the administrator, whose events arrive on
    #: ``/api/hooks/providers/<provider>``. That URL answers 404 for every other name.
    shared_address: bool = False
    installations: InstallationRules | None = None
    self_echo: SelfEcho | None = None
    #: Why a rule of the platform drops the event before the trigger's own filter.
    trigger_rule: Callable[..., Awaitable[str | None]] | None = None
    #: ``(session, assignment id, payload)``: why the delivery is held instead of run.
    held: Callable[[AsyncSession, str, dict[str, Any]], Awaitable[str | None]] | None = None
    #: Event -> the payload field whose value orders its runs: two events of one
    #: value never run side by side.
    ordering_keys: Mapping[str, str] = field(default_factory=dict)
    #: Event -> what it reports, when one agent can receive it several times for
    #: one occurrence (``services/event_run_dedup.py`` holds each kind's key).
    dedup_kinds: Mapping[str, Literal["mail", "calendar"]] = field(default_factory=dict)

    # Exposure signals
    #: Whether its signals are recorded on the request, its own recorders running after them.
    signals_on_request: bool = False
    #: Completes a normalized delivery to a signal source.
    stamp_signal: Callable[[SourceFacts, dict[str, Any]], None] | None = None
    occurrences: OccurrenceRules | None = None
    #: Around the recording of an assignment delivery's signal.
    before_signal: Callable[[AssignmentDelivery], Awaitable[None]] | None = None
    after_signal: Callable[[AssignmentDelivery], Awaitable[None]] | None = None
    #: Once the assignment is known, with its trigger configuration.
    on_assignment: Callable[[AssignmentDelivery, dict[str, Any]], Awaitable[None]] | None = None


_ADAPTERS = AdapterPackage("app.integrations.webhook_adapters", WebhookAdapter)

#: The adapter of a provider that declares none: the shared rules alone.
_SHARED_RULES = WebhookAdapter()


def webhook_adapter(provider: str | None) -> WebhookAdapter:
    """The adapter of *provider*, the shared rules when it declares none."""
    return _ADAPTERS.get(provider) or _SHARED_RULES


@functools.cache
def webhook_adapters() -> tuple[tuple[str, WebhookAdapter], ...]:
    """Every provider that declares an adapter, with it, by precedence."""
    return tuple(sorted(_ADAPTERS.items(), key=lambda item: item[1].precedence))


def entity_id(value: Any) -> str | None:
    """*value* as an entity id a run may be keyed by, else ``None``."""
    return value if isinstance(value, str) and 0 < len(value) <= _ENTITY_ID_MAX_CHARS else None
