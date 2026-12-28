# SPDX-License-Identifier: Apache-2.0

"""The Dependabot deliveries that close an alert (#4207): what they do to the cases its signal opened."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_signal_listeners as listeners
from app.services.ctem.sources.deliveries import SourceDeliveries

from . import dependabot_close_guard as guard

#: The Dependabot alert deliveries that close the members the alert's signal holds on its case.
DEPENDABOT_CLOSING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.fixed",
    "dependabot_alert.dismissed",
    "dependabot_alert.auto_dismissed",
)


async def close_dependabot(
    event_key: str, payload: Mapping[str, Any], integration_id: str | None, _replay: bool = False
) -> None:
    """A Dependabot closing delivery (#4207): a person's ``dismissed`` closes; ``fixed`` and ``auto_dismissed`` check.

    The version the alert's manifest pins on the default branch is read first
    (``dependabot_close_guard``): patched or gone closes with that evidence in
    the note; still vulnerable records a ``source_contradiction`` event and keeps the
    members open; unreadable closes nothing (the next delivery or sync tries again).
    """
    external_id = listeners.dependabot_alert_id(payload)
    if not external_id:
        return
    if event_key not in guard.GUARDED_EVENTS:
        await listeners.close_at_source("github", external_id)
        return
    verdict = await guard.check(payload, integration_id)
    if verdict.action == guard.CLOSE:
        await listeners.close_at_source("github", external_id, note=verdict.note)
    elif verdict.action == guard.CONTRADICTION:
        await listeners.contradict_at_source("github", external_id, verdict.note, verdict.facts)


DELIVERIES = SourceDeliveries(acts_on=DEPENDABOT_CLOSING_EVENTS, act=close_dependabot)
