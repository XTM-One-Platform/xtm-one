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

"""The A2A mechanisms: how each kind of partner proves who it is, one entry per provider key.

The generic A2A layers (:mod:`app.a2a.providers`, the outbound client) read a
mechanism's facts here and name none. A mechanism joins by being added to
:data:`MECHANISMS` and nowhere else.

* :data:`OAUTH_A2A_PROVIDER` - the platform mints a client id / secret; the
  partner drives the OAuth client-credentials flow itself. Works for any
  partner that can re-run a token exchange (Google ADK / Vertex).
* :data:`ENTRA_A2A_PROVIDER` - the partner presents its own Microsoft Entra
  token and this platform verifies it against pinned facts
  (:mod:`app.a2a.federation`). For Azure-side partners that cannot refresh a
  client-credentials token (Foundry).
* :data:`GOOGLE_A2A_PROVIDER` - the Google-side analogue of the Entra one: the
  partner presents its own Google-issued token, verified against pinned facts
  (:mod:`app.a2a.google_federation`). Outbound, it presents a service-account
  assertion to Vertex (a JWT signed with the service account's own key,
  exchanged at ``cloud-platform`` scope), a credential neither sibling has.

The inbound half of the Google one exists ALONGSIDE ``oauth_a2a`` inbound
because the two are not one state: ``oauth_a2a`` requires this platform to mint
and the partner to hold a shared secret, while this one holds no secret on
either side and lets Google refresh the caller's own credential forever - the
same reason ``entra_a2a`` exists beside ``oauth_a2a``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

#: Provider keys of the integrations-catalog entries, as stored and sent by the
#: API. Mirrored in the frontend (``hooks/api/useA2AApi.ts``) and in
#: ``integration_catalog``.
OAUTH_A2A_PROVIDER = "oauth_a2a"
ENTRA_A2A_PROVIDER = "entra_a2a"
GOOGLE_A2A_PROVIDER = "google_a2a"


@dataclass(frozen=True)
class A2AMechanism:
    """What the generic A2A layers need of one mechanism."""

    #: The prefix of a partner's derived registration identity, for a mechanism
    #: that admits a token the partner minted itself (``""``: the platform mints
    #: the registration). Distinct per mechanism, because the prefix is also how
    #: ``providers.federated_provider`` answers WHICH one admitted a call.
    federated_client_prefix: str = ""
    #: Why an inbound configuration does not validate, or ``None``: the SAME
    #: parser the A2A auth path applies per request.
    inbound_config_problem: Callable[[dict[str, object]], str | None] | None = None
    #: The target serves its card only to an authenticated caller.
    card_needs_credentials: bool = False
    #: The target's card is anonymous, but an operator's Verify must still test
    #: the credential (#105): without the mint, Verify answered usable on a
    #: secret the partner refuses, and the first real send turned it red.
    verify_mints_credentials: bool = False


def _entra_config_problem(extra_config: dict[str, object]) -> str | None:
    from app.a2a.federation import EntraPinsError, parse_entra_pins

    try:
        parse_entra_pins(extra_config)
    except EntraPinsError as exc:
        return str(exc)
    return None


def _google_config_problem(extra_config: dict[str, object]) -> str | None:
    from app.a2a.google_federation import GooglePinsError, parse_google_pins

    try:
        parse_google_pins(extra_config)
    except GooglePinsError as exc:
        return str(exc)
    return None


MECHANISMS: Mapping[str, A2AMechanism] = MappingProxyType(
    {
        OAUTH_A2A_PROVIDER: A2AMechanism(verify_mints_credentials=True),
        ENTRA_A2A_PROVIDER: A2AMechanism(
            federated_client_prefix="a2a-entra-",
            inbound_config_problem=_entra_config_problem,
            card_needs_credentials=True,
        ),
        GOOGLE_A2A_PROVIDER: A2AMechanism(
            federated_client_prefix="a2a-google-",
            inbound_config_problem=_google_config_problem,
            card_needs_credentials=True,
        ),
    }
)
