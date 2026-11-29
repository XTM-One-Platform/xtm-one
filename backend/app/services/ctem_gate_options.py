# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the gate options an organization forbids, and the confirmation of a cleanup (#2976).

An organization may forbid decision gate options outright (a skip of the
validation, a ticket instead of the decided remediation): the prioritization
policy's ``forbidden_gate_options`` lists option keys (``do_not_run``) or
intents (``cleanup``, ``manual``, ``complete``). On every CTEM gate card
(a work item ask keyed ``ctem:...``):

- :func:`refuse_forbidden`: an option the agent wrote that matches a forbidden
  key or intent is refused, the message naming the rule, so the agent files a
  compliant card;
- :func:`drop_forbidden`: a stock option the platform would add (the
  not-playable "Reject and clean up") is left out, the recommendation moved to
  an option that stays;
- :func:`confirm_cleanups`: whatever the setting, an option whose intent is a
  cleanup (it deletes a scenario, drops the validation) carries ``confirm: true``,
  so the card asks for a second click (#2150);
- :func:`forbidden_gate_options`: the list, read live from the organization
  profile, empty when it cannot be read.

The grouped cards (``ctem_decision_groups``) skip a forbidden decline key too.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)

#: The key prefix of the work items whose ask is a CTEM gate card.
CTEM_KEY_PREFIX = "ctem:"
#: Where the rule lives, as the refusal names it.
RULE_PATH = "prioritization_policy.forbidden_gate_options"


def _norm(value: object) -> str:
    return " ".join(str(value or "").replace("_", " ").replace("-", " ").split()).casefold()


def is_gate_key(correlation_key: object) -> bool:
    """Whether *correlation_key* names a CTEM gate item (pure)."""
    return isinstance(correlation_key, str) and correlation_key.strip().startswith(CTEM_KEY_PREFIX)


def option_intent(option: Mapping[str, Any]) -> str | None:
    """``cleanup``, ``manual``, ``complete``, ``launch`` or ``None``: what *option* does (pure)."""
    from app.services.ctem_validation_scenario import option_intent as intent_of

    return intent_of(option)


def forbidden_match(option: object, forbidden: Iterable[str]) -> str | None:
    """The forbidden entry *option* matches, by its key or its intent, else ``None`` (pure)."""
    if not isinstance(option, Mapping):
        return None
    entries = [e for e in (str(f).strip() for f in forbidden or ()) if e]
    if not entries:
        return None
    key = _norm(option.get("key"))
    intent = option_intent(option)
    for entry in entries:
        wanted = _norm(entry)
        if wanted and (wanted == key or (intent is not None and wanted == intent)):
            return entry
    return None


def refuse_forbidden(ask: object, forbidden: Sequence[str]) -> None:
    """``ValueError`` naming the rule when an option of *ask* matches a forbidden key or intent (pure)."""
    if not isinstance(ask, Mapping) or not forbidden:
        return
    for option in ask.get("options") or []:
        entry = forbidden_match(option, forbidden)
        if entry is not None:
            key = option.get("key") if isinstance(option, Mapping) else option
            raise ValueError(
                f"ask option {key!r} is forbidden by the organization ({RULE_PATH} lists {entry!r}): "
                "file the card without it"
            )


def drop_forbidden(ask: Any, forbidden: Sequence[str]) -> Any:
    """*ask* without the options matching a forbidden key or intent, its recommendation kept on one left (pure)."""
    if not isinstance(ask, Mapping) or not forbidden:
        return ask
    options = [o for o in ask.get("options") or [] if isinstance(o, Mapping)]
    kept = [o for o in options if forbidden_match(o, forbidden) is None]
    if len(kept) == len(options):
        return ask
    out = dict(ask)
    out["options"] = [dict(o) for o in kept]
    keys = [str(o.get("key")) for o in kept]
    if str(out.get("recommendation") or "") not in keys:
        if keys:
            out["recommendation"] = keys[0]
        else:
            out.pop("recommendation", None)
    return out


def confirm_cleanups(ask: Any) -> Any:
    """*ask* with ``confirm: true`` on every cleanup option, whatever the setting (pure, #2150)."""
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


def policy_forbidden(profile: object) -> list[str]:
    """The ``forbidden_gate_options`` of *profile*'s prioritization policy, ``[]`` when it names none (pure)."""
    value = getattr(getattr(profile, "prioritization_policy", None), "forbidden_gate_options", None)
    if not isinstance(value, list | tuple):
        return []
    return [str(v).strip() for v in value if str(v or "").strip()]


async def forbidden_gate_options(db: Any) -> list[str]:
    """The forbidden gate options of the primary organization, read live; ``[]`` when unreadable."""
    from app.services import organization_context as org_context

    try:
        _row, profile = await org_context.current_profile(db)
    except Exception:  # a card is written whatever the profile answers
        logger.info("CTEM gate options: the organization profile was not read", exc_info=True)
        return []
    return policy_forbidden(profile)
