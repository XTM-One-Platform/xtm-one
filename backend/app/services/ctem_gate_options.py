# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the confirmation of a cleanup option on a gate card (#2976).

Every option an agent writes on a CTEM gate card (a work item ask keyed
``ctem:...``) is its own call, guided by its instructions: reject and clean
up, skip the validation, a ticket instead, do not run. The platform never
refuses or drops one. It only makes the person's click safe:

- :func:`confirm_cleanups`: an option whose intent is a cleanup (it deletes a
  scenario, drops the validation) carries ``confirm: true``, so the card asks
  for a second click (#2150).

The organization setting ``forbidden_gate_options`` of #2976 was withdrawn
(29 Nov 2026): a stored value is read and ignored (``organization_context``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The key prefix of the work items whose ask is a CTEM gate card.
CTEM_KEY_PREFIX = "ctem:"


def is_gate_key(correlation_key: object) -> bool:
    """Whether *correlation_key* names a CTEM gate item (pure)."""
    return isinstance(correlation_key, str) and correlation_key.strip().startswith(CTEM_KEY_PREFIX)


def option_intent(option: Mapping[str, Any]) -> str | None:
    """``cleanup``, ``manual``, ``complete``, ``launch`` or ``None``: what *option* does (pure)."""
    from app.services.ctem_validation_scenario import \
        option_intent as intent_of

    return intent_of(option)


def confirm_cleanups(ask: Any) -> Any:
    """*ask* with ``confirm: true`` on every cleanup option (pure, #2150)."""
    if not isinstance(ask, Mapping):
        return ask
    options = ask.get("options") or []
    if not any(
        isinstance(o, Mapping) and option_intent(o) == "cleanup" and o.get("confirm") is not True for o in options
    ):
        return ask
    out = dict(ask)
    out["options"] = [
        {**dict(o), "confirm": True} if isinstance(o, Mapping) and option_intent(o) == "cleanup" else o for o in options
    ]
    return out
